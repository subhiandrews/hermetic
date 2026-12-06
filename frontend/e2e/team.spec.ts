import { execFileSync } from "node:child_process";
import { randomBytes } from "node:crypto";
import { expect, test } from "@playwright/test";

// The accounts flow, as people take it: the Owner registers and verifies, signs in, invites a
// Developer, and the invitee accepts and lands in the workspace, makes an API token and the Owner
// finds the acceptance in the audit log. Then the invitee leaves, and the Owner sees them gone.
//
// Needs the stack of docker/docker-compose.dashboard.yml started with
//   HERMETIC_LOG_MAIL_LINKS=true  and  HERMETIC_PUBLIC_URL=<the address the browser uses>
// because the emailed links (and the one-time setup code) are read from the backend's log, where
// the dev mailer writes them. Set E2E_COMPOSE_FILE to the compose file to read that log (CI does).
// Not for a real install: anyone who can read that log can use the links.
//
// This test changes the install for good (the first registration closes setup mode, after which
// reads need a sign-in), so it runs once and last: the config uses one worker, files run in name
// order, and the dashboard smoke test (smoke.spec.ts, which reads without signing in) comes before it.

const COMPOSE_FILE = process.env.E2E_COMPOSE_FILE;
test.skip(!COMPOSE_FILE, "set E2E_COMPOSE_FILE to the compose file of the stack, started with HERMETIC_LOG_MAIL_LINKS=true");
test.describe.configure({ retries: 0 }); // a second attempt would meet a registration that is already closed

function backendLog(): string {
  return execFileSync("docker", ["compose", "-f", COMPOSE_FILE ?? "", "logs", "--no-color", "backend"], {
    encoding: "utf8",
    maxBuffer: 16 * 1024 * 1024,
  });
}

/** Wait for something the backend logged and return what `pattern`'s first group caught (the last
 * time it matched: the log keeps every earlier start and mail). */
async function fromLog(pattern: RegExp): Promise<string> {
  let found = "";
  await expect
    .poll(
      () => {
        const matches = [...backendLog().matchAll(new RegExp(pattern, "g"))];
        found = matches.at(-1)?.[1] ?? "";
        return found;
      },
      { timeout: 20_000, message: `the backend log never showed ${pattern}` },
    )
    .not.toBe("");
  return found;
}

/** The path and hash of an emailed link, for the browser to open on the stack's own address. */
function localLink(link: string): string {
  const url = new URL(link);
  return `${url.pathname}${url.search}${url.hash}`;
}

test("register, verify, sign in, invite, accept, make a token, see it in the audit log, and leave", async ({ page, browser }) => {
  const stamp = `${Date.now()}`;
  const ownerEmail = `owner-${stamp}@e2e.example`;
  const inviteeEmail = `dev-${stamp}@e2e.example`;
  // Fresh for every run and never written anywhere but the forms.
  const ownerPassword = randomBytes(12).toString("hex");
  const inviteePassword = randomBytes(12).toString("hex");

  // The setup code is printed once, at the server's start.
  const setupCode = await fromLog(/one-time setup code to do it \(printed here only\): (\S+)/);

  // Register.
  await page.goto("/register");
  await page.getByLabel("Work email").fill(ownerEmail);
  await page.getByLabel("Password").fill(ownerPassword);
  await page.getByLabel("Workspace name").fill("E2E Workspace");
  await page.getByLabel("Setup code").fill(setupCode);
  await page.getByRole("button", { name: "Create account" }).click();
  await expect(page.getByRole("heading", { name: "Check your email" })).toBeVisible();

  // Verify: the dev mailer wrote the link to the log. Opening it confirms the address and creates the workspace.
  const verifyLink = await fromLog(new RegExp(`mail to ${ownerEmail}[^]*?(https?://\\S+/verify-email#token=\\S+)`));
  await page.goto(localLink(verifyLink));
  await expect(page.getByRole("heading", { name: "You are all set" })).toBeVisible();
  await page.getByRole("link", { name: "Continue to sign in" }).click();

  // Sign in as the Owner.
  await page.getByLabel("Email").fill(ownerEmail);
  await page.getByLabel("Password").fill(ownerPassword);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("heading", { name: "Services" })).toBeVisible();
  await expect(page.getByRole("button", { name: /Account menu/ })).toContainText("Owner");

  // Invite a Developer.
  await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Members" }).click();
  await expect(page.getByRole("heading", { level: 1, name: "Members" })).toBeVisible();
  await page.getByRole("button", { name: "Invite people" }).click();
  const invite = page.getByRole("dialog", { name: "Invite people" });
  await invite.getByLabel("Email addresses").fill(inviteeEmail);
  await invite.getByLabel("Role").selectOption("developer");
  await invite.getByRole("button", { name: "Send invitation" }).click();
  await expect(page.getByRole("status").filter({ hasText: `Invitation sent to ${inviteeEmail}.` })).toBeVisible();
  await expect(page.getByRole("row", { name: new RegExp(inviteeEmail) })).toContainText("Invited");

  // Accept it, as a different person in a browser of their own.
  const acceptLink = await fromLog(new RegExp(`mail to ${inviteeEmail}[^]*?(https?://\\S+/accept-invitation#token=\\S+)`));
  const context = await browser.newContext({ baseURL: test.info().project.use.baseURL });
  try {
    const guest = await context.newPage();
    await guest.goto(localLink(acceptLink));
    await expect(guest.getByLabel("Email")).toHaveValue(inviteeEmail);
    await expect(guest.getByText("Developer", { exact: true })).toBeVisible();
    await guest.getByLabel("Your name").fill("Dev Eloper");
    await guest.getByLabel("Create a password").fill(inviteePassword);
    await guest.getByRole("button", { name: "Accept invitation and sign in" }).click();
    await expect(guest.getByRole("heading", { name: "Services" })).toBeVisible();
    await expect(guest.getByRole("button", { name: /Account menu/ })).toContainText("Developer");

    // A Developer has no Members or Audit log, but has Account, with API tokens.
    const nav = guest.getByRole("navigation", { name: "Main" });
    await expect(nav.getByRole("link", { name: "Members" })).toHaveCount(0);
    await expect(nav.getByRole("link", { name: "Audit log" })).toHaveCount(0);
    await guest.getByRole("button", { name: /Account menu/ }).click();
    await guest.getByRole("link", { name: "Account" }).click();
    await expect(guest.getByRole("heading", { level: 1, name: "Account" })).toBeVisible();
    await guest.getByRole("button", { name: "Create token" }).click();
    await guest.getByLabel("Name").fill("e2e");
    await guest.getByRole("dialog").getByRole("button", { name: "Create token" }).click();
    const secret = guest.getByRole("dialog", { name: "Copy your new token now" });
    await expect(secret).toContainText("You will not see this again.");
    await secret.getByRole("button", { name: "I have saved the token" }).click();
    await expect(guest.getByRole("row", { name: /e2e/ })).toBeVisible();

    // The Owner sees the person as a member, and the acceptance in the audit log.
    await page.reload();
    await expect(page.getByRole("table", { name: "Members" }).getByRole("row", { name: /Dev Eloper/ })).toContainText("Developer");
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Audit log" }).click();
    const events = page.getByRole("table", { name: "Audit events" });
    await expect(events.getByRole("row", { name: /invite\.accepted/ })).toBeVisible();
    await expect(events.getByRole("row", { name: /token\.created/ })).toBeVisible();

    // The Developer leaves, confirming with their own password, and lands on sign-in with a notice.
    await guest.getByRole("button", { name: "Leave workspace…" }).click();
    const leave = guest.getByRole("alertdialog", { name: "Leave this workspace?" });
    await leave.getByLabel("Your password").fill(inviteePassword);
    await leave.getByRole("button", { name: "Leave workspace" }).click();
    await expect(guest).toHaveURL(/\/sign-in/);
    await expect(guest.getByText("You left the workspace. Your sessions and tokens there have ended.")).toBeVisible();

    // The Owner no longer sees them as a member, and the audit log records that they left.
    await page.reload();
    await expect(events.getByRole("row", { name: /member\.left/ })).toBeVisible();
    await page.getByRole("navigation", { name: "Main" }).getByRole("link", { name: "Members" }).click();
    await expect(page.getByRole("heading", { level: 1, name: "Members" })).toBeVisible();
    // Wait for the table to hold someone (the Owner) first, or "no such row" passes while it still loads.
    const members = page.getByRole("table", { name: "Members" });
    await expect(members.getByRole("row", { name: new RegExp(ownerEmail) })).toBeVisible();
    await expect(members.getByRole("row", { name: /Dev Eloper/ })).toHaveCount(0);
  } finally {
    await context.close();
  }
});
