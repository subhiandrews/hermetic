import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { LegacyToken, Member, Token } from "../api/types";
import type { Role } from "../lib/roles";
import { authRoutes, me, refused, renderApp, setCsrfCookie, stubApi, type Sent } from "../test/helpers";

const NOW = Date.now();
const iso = (offsetMs: number) => new Date(NOW + offsetMs).toISOString();
const SECRET = "hmt_SECRETSECRETSECRETSECRET0123456789";

function token(id: number, name: string, lastUsed: number | null = null): Token {
  return {
    id,
    name,
    prefix: `hmt_${id}abc`,
    created_at: iso(-5 * 86_400_000),
    last_used_at: lastUsed === null ? null : iso(lastUsed),
    user_id: 7,
    owner_email: "dana@acme.example",
  };
}

function othersToken(id: number, name: string, userId: number, email: string, lastUsed: number | null = null): Token {
  return { ...token(id, name, lastUsed), user_id: userId, owner_email: email };
}

function admin(userId: number, name: string): Member {
  return { user_id: userId, email: `${name.toLowerCase()}@acme.example`, name, role: "admin", status: "active", joined_at: iso(-86_400_000), last_active_at: null };
}

interface World {
  role: Role;
  tokens: Token[];
  everyone: Token[];
  legacy: LegacyToken;
  people: Member[];
  /** The person left: the server has ended their session. */
  gone: boolean;
}

type Handler = (init: RequestInit | undefined, url: URL) => unknown;

function stubAccount(role: Role, handlers: Record<string, Handler> = {}) {
  setCsrfCookie("tok");
  const world: World = {
    role,
    tokens: [token(1, "laptop", -3_600_000), token(2, "ci")],
    // What `everyone=true` answers: the caller's own tokens (user 7) and other people's.
    everyone: [token(1, "laptop", -3_600_000), token(2, "ci"), othersToken(11, "deploy", 3, "marco@acme.example", -7_200_000), othersToken(12, "nightly", 4, "ana@acme.example")],
    legacy: { configured: true, enabled: true, accepted: true, deprecated: true },
    people: [admin(2, "Priya")],
    gone: false,
  };
  const calls = stubApi({
    ...authRoutes(role),
    // Once the server has ended the session (the person left), it says nobody is signed in.
    "/api/auth/status$": () => ({ accounts: true, setup: false, registration_open: false, email: true, signed_in: !world.gone }),
    "/api/auth/session$": () => me(world.role),
    "/api/account/password": (url, init) => (handlers["POST /api/account/password"]?.(init, url) ?? { detail: "password changed" }),
    "/api/tokens": (url, init) => {
      const key = `${init?.method ?? "GET"} ${url.pathname.replace(/\d+$/, "{id}")}`;
      const handler = handlers[key];
      if (handler) return handler(init, url);
      if ((init?.method ?? "GET") === "GET" && url.searchParams.get("everyone") === "true") {
        return handlers["GET /api/tokens?everyone"]?.(init, url) ?? { tokens: world.everyone };
      }
      if ((init?.method ?? "GET") === "GET") return { tokens: world.tokens };
      return { detail: "ok" };
    },
    "/api/settings/legacy-token": (url, init) => {
      const handler = handlers[`${init?.method ?? "GET"} /api/settings/legacy-token`];
      return handler ? handler(init, url) : world.legacy;
    },
    "/api/members": (url, init) => {
      const handler = handlers[`${init?.method ?? "GET"} ${url.pathname}`];
      if (handler) return handler(init, url);
      return { members: world.people, invitations: [] };
    },
  });
  return { world, calls };
}

const sentTo = (calls: { sent: Sent[] }, method: string, path: string) => calls.sent.filter((request) => request.method === method && request.path === path);
const touched = (calls: string[], prefix: string) => calls.some((path) => path.startsWith(prefix));

afterEach(() => setCsrfCookie(null));

describe("Account: who sees what", () => {
  it("shows a Viewer the profile and the password form only, with no token controls at all", async () => {
    const { calls } = stubAccount("viewer");
    renderApp("/account");
    expect(await screen.findByRole("heading", { level: 1, name: "Account" })).toBeInTheDocument();
    const profile = screen.getByRole("region", { name: "Profile" });
    expect(profile).toHaveTextContent("Dana Reyes");
    expect(profile).toHaveTextContent("dana@acme.example");
    expect(profile).toHaveTextContent("Acme Payments");
    expect(profile).toHaveTextContent("Viewer");
    expect(screen.getByRole("region", { name: "Change password" })).toBeInTheDocument();
    for (const absent of ["Personal API tokens", "Shared API token", "Ownership"]) {
      expect(screen.queryByRole("region", { name: absent })).not.toBeInTheDocument();
    }
    expect(screen.queryByRole("button", { name: "Create token" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Transfer ownership" })).not.toBeInTheDocument();
    expect(touched(calls, "/api/tokens") || touched(calls, "/api/settings") || touched(calls, "/api/members")).toBe(false);
  });

  it.each(["developer", "admin"] as const)("shows a %s tokens, but not the shared token or ownership", async (role) => {
    const { calls } = stubAccount(role);
    renderApp("/account");
    expect(await screen.findByRole("region", { name: "Personal API tokens" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create token" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Shared API token" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Ownership" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Transfer ownership" })).not.toBeInTheDocument();
    expect(touched(calls, "/api/members")).toBe(false);
    // An Admin reads the shared token setting (for the notice) but never changes it; a Developer never asks.
    if (role === "admin") await waitFor(() => expect(touched(calls, "/api/settings/legacy-token")).toBe(true));
    else expect(touched(calls, "/api/settings")).toBe(false);
    expect(sentTo(calls, "PUT", "/api/settings/legacy-token")).toHaveLength(0);
  });

  it("shows the Owner everything, with billing marked as not available", async () => {
    stubAccount("owner");
    renderApp("/account");
    expect(await screen.findByRole("region", { name: "Personal API tokens" })).toBeInTheDocument();
    expect(await screen.findByRole("region", { name: "Shared API token" })).toBeInTheDocument();
    const ownership = screen.getByRole("region", { name: "Ownership" });
    expect(ownership).toHaveTextContent("Billing and account information: Not available yet.");
    expect(within(ownership).getByRole("button", { name: "Transfer ownership" })).toBeInTheDocument();
  });

  it("gives nobody a session in setup mode, so the 403 page answers", async () => {
    stubApi(authRoutes("setup"));
    renderApp("/account");
    expect(await screen.findByRole("alert")).toHaveTextContent("403");
  });

  it("sends a signed-out visitor to sign in", async () => {
    stubApi(authRoutes("signed-out"));
    renderApp("/account");
    expect(await screen.findByRole("heading", { name: "Welcome back" })).toBeInTheDocument();
  });

  it("is reached from the account menu, which closes", async () => {
    stubAccount("viewer");
    renderApp("/");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /Account menu/ }));
    await user.click(screen.getByRole("link", { name: "Account" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Account" })).toBeInTheDocument();
    expect(document.getElementById("account-panel")).toBeNull();
  });
});

describe("Account: change password", () => {
  async function fill(current: string, next: string) {
    const user = userEvent.setup();
    const form = await screen.findByRole("region", { name: "Change password" });
    if (current) await user.type(within(form).getByLabelText("Current password"), current);
    if (next) await user.type(within(form).getByLabelText("New password"), next);
    return { user, form };
  }

  it("checks both fields before asking the server, and focuses the first problem", async () => {
    const { calls } = stubAccount("viewer");
    renderApp("/account");
    const { user, form } = await fill("", "short");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    expect(within(form).getByLabelText("Current password")).toHaveFocus();
    expect(within(form).getByLabelText("Current password")).toHaveAccessibleDescription("Enter your current password.");
    expect(within(form).getByLabelText("New password")).toHaveAccessibleDescription(/Use at least 12 characters/);
    expect(sentTo(calls, "POST", "/api/account/password")).toHaveLength(0);
  });

  it("sends both passwords in the body, then says the other sessions ended and empties the fields", async () => {
    const { calls } = stubAccount("viewer");
    renderApp("/account");
    const { user, form } = await fill("old password 123", "a brand new passphrase");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    expect(await within(form).findByText("Password changed. Your other sessions were signed out.")).toBeInTheDocument();
    expect(sentTo(calls, "POST", "/api/account/password")[0]).toMatchObject({
      headers: { "x-csrf-token": "tok" },
      body: { current_password: "old password 123", new_password: "a brand new passphrase" },
    });
    expect(within(form).getByLabelText("Current password")).toHaveValue("");
    expect(within(form).getByLabelText("New password")).toHaveValue("");
    expect(calls.every((path) => !path.includes("passphrase") && !path.includes("old+password"))).toBe(true);
  });

  it("says the current password is wrong, in our words, and clears both fields", async () => {
    stubAccount("viewer", { "POST /api/account/password": () => refused(403, "the current password is wrong", "wrong_password") });
    renderApp("/account");
    const { user, form } = await fill("not my password", "a brand new passphrase");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    const current = within(form).getByLabelText("Current password");
    await waitFor(() => expect(current).toHaveAccessibleDescription("That is not your current password."));
    expect(current).toHaveFocus();
    expect(current).toHaveValue("");
    expect(within(form).getByLabelText("New password")).toHaveValue("");
    expect(document.body).not.toHaveTextContent("the current password is wrong");
    expect(within(form).queryByText(/Password changed/)).not.toBeInTheDocument();
  });

  it("puts a 422 on the new password", async () => {
    stubAccount("viewer", { "POST /api/account/password": () => refused(422, [{ loc: ["body", "new_password"], msg: "bad" }]) });
    renderApp("/account");
    const { user, form } = await fill("old password 123", "a brand new passphrase");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    await waitFor(() => expect(within(form).getByLabelText("New password")).toHaveAccessibleDescription(/Use 12 to 1024 characters/));
  });

  it.each([
    ["a throttle with a wait", () => refused(429, "slow down", { "Retry-After": "90" }), "Too many requests. Try again in 2 minutes."],
    ["a busy server", () => refused(503, "the server is busy: try again", "busy"), "The server is busy. Try again in a moment."],
    ["a server error", () => refused(500, null), "Something went wrong (500). Try again."],
  ])("shows %s in words", async (_name, answer, text) => {
    stubAccount("viewer", { "POST /api/account/password": answer });
    renderApp("/account");
    const { user, form } = await fill("old password 123", "a brand new passphrase");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent(text);
  });

  it("says when the server cannot be reached", async () => {
    stubAccount("viewer", {
      "POST /api/account/password": () => {
        throw new TypeError("network");
      },
    });
    renderApp("/account");
    const { user, form } = await fill("old password 123", "a brand new passphrase");
    await user.click(within(form).getByRole("button", { name: "Change password" }));
    expect(await within(form).findByRole("alert")).toHaveTextContent("Could not reach the server.");
    expect(within(form).getByLabelText("Current password")).toHaveValue("old password 123");
    expect(within(form).getByLabelText("New password")).toHaveValue("a brand new passphrase");
  });
});

describe("Account: personal API tokens", () => {
  it("lists each token with its prefix, when it was made and when it was last used", async () => {
    stubAccount("developer");
    renderApp("/account");
    const table = await screen.findByRole("table", { name: "Personal API tokens" });
    const laptop = within(table).getByRole("row", { name: /laptop/ });
    expect(laptop).toHaveTextContent("hmt_1abc…");
    expect(laptop).toHaveTextContent("1 hour ago");
    expect(within(within(table).getByRole("row", { name: /ci/ })).getByText("Never")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(SECRET);
  });

  it("says so when there are no tokens", async () => {
    const { world } = stubAccount("developer");
    world.tokens = [];
    renderApp("/account");
    expect(await screen.findByText(/You have no tokens/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Personal API tokens" })).not.toBeInTheDocument();
  });

  it("offers a retry when the list cannot be loaded", async () => {
    stubAccount("developer", { "GET /api/tokens": () => refused(500, null) });
    renderApp("/account");
    const alert = await screen.findByText("Could not load your tokens.");
    expect(alert).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("asks for a name first, and focuses the field", async () => {
    const { calls } = stubAccount("developer");
    renderApp("/account");
    const user = userEvent.setup();
    const open = await screen.findByRole("button", { name: "Create token" });
    await user.click(open);
    const dialog = screen.getByRole("dialog", { name: "Create an API token" });
    expect(within(dialog).getByLabelText("Name")).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Create token" }));
    expect(within(dialog).getByLabelText("Name")).toHaveFocus();
    expect(within(dialog).getByLabelText("Name")).toHaveAccessibleDescription(/Enter a name for the token/);
    expect(sentTo(calls, "POST", "/api/tokens")).toHaveLength(0);
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(open).toHaveFocus();
  });

  it("shows the secret once, with a copy button and a plain warning, and cannot be closed by accident", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    const { world, calls } = stubAccount("developer", {
      "POST /api/tokens": (init) => {
        const created = { ...token(3, JSON.parse(String(init?.body)).name), secret: SECRET };
        world.tokens = [created, ...world.tokens];
        return new Response(JSON.stringify(created), { status: 201 });
      },
    });
    renderApp("/account");
    const user = userEvent.setup();
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true }); // after user-event's own
    await user.click(await screen.findByRole("button", { name: "Create token" }));
    await user.type(screen.getByLabelText("Name"), "  deploy  ");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create token" }));
    const dialog = await screen.findByRole("dialog", { name: "Copy your new token now" });
    expect(sentTo(calls, "POST", "/api/tokens")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" }, body: { name: "deploy" } });
    expect(dialog).toHaveTextContent("You will not see this again.");
    expect(within(dialog).getByLabelText("The new token")).toHaveTextContent(SECRET);
    expect(within(dialog).getByRole("button", { name: "I have saved the token" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Copy token" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith(SECRET));

    // Escape does not drop a secret nobody has copied.
    await user.keyboard("{Escape}");
    expect(screen.getByRole("dialog", { name: "Copy your new token now" })).toBeInTheDocument();

    // The list behind the dialog already shows the new token, by prefix only.
    await waitFor(() => expect(screen.getByRole("row", { name: /deploy/ })).toBeInTheDocument());
    expect(within(screen.getByRole("table", { name: "Personal API tokens" })).queryByText(SECRET)).not.toBeInTheDocument();

    await user.click(within(dialog).getByRole("button", { name: "I have saved the token" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(SECRET);
    expect(screen.getByRole("button", { name: "Create token" })).toHaveFocus();
    // The secret went nowhere but the reply: no URL, no storage.
    expect(calls.every((path) => !path.includes(SECRET))).toBe(true);
    expect(JSON.stringify(window.localStorage) + JSON.stringify(window.sessionStorage)).not.toContain(SECRET);
    // Opening the dialog again starts clean.
    await user.click(screen.getByRole("button", { name: "Create token" }));
    expect(screen.getByRole("dialog", { name: "Create an API token" })).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(SECRET);
  });

  it.each([
    ["the most tokens a person may hold", () => refused(409, "you already hold 50 open tokens", "limit"), /already hold 50 open tokens/],
    ["a throttle", () => refused(429, "slow", { "Retry-After": "30" }), "Too many requests. Try again in 30 seconds."],
    ["a role that dropped", () => refused(403, "a Developer or higher can do that"), "Your role no longer allows this."],
  ])("keeps the dialog and says why on %s", async (_name, answer, text) => {
    stubAccount("developer", { "POST /api/tokens": answer });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Create token" }));
    await user.type(screen.getByLabelText("Name"), "deploy");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create token" }));
    expect(await within(screen.getByRole("dialog")).findByRole("alert")).toHaveTextContent(text);
    expect(screen.getByRole("dialog", { name: "Create an API token" })).toBeInTheDocument();
  });

  it("puts a 422 on the name field", async () => {
    stubAccount("developer", { "POST /api/tokens": () => refused(422, [{ loc: ["body", "name"], msg: "too long" }]) });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Create token" }));
    await user.type(screen.getByLabelText("Name"), "x");
    await user.click(within(screen.getByRole("dialog")).getByRole("button", { name: "Create token" }));
    await waitFor(() => expect(screen.getByLabelText("Name")).toHaveAccessibleDescription(/Enter a name of 1 to 100 characters/));
  });

  it("asks before revoking, with Cancel focused, and revokes only when confirmed", async () => {
    const { world, calls } = stubAccount("developer", {
      "DELETE /api/tokens/{id}": () => {
        world.tokens = world.tokens.filter((one) => one.id !== 1);
        return { detail: "token revoked" };
      },
    });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token laptop" }));
    let dialog = screen.getByRole("alertdialog", { name: "Revoke the token “laptop”?" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(sentTo(calls, "DELETE", "/api/tokens/1")).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Revoke the token laptop" })).toHaveFocus();

    await user.click(screen.getByRole("button", { name: "Revoke the token laptop" }));
    dialog = screen.getByRole("alertdialog");
    await user.click(within(dialog).getByRole("button", { name: "Revoke token" }));
    expect(await screen.findByText("The token “laptop” was revoked. It no longer works.")).toBeInTheDocument();
    expect(sentTo(calls, "DELETE", "/api/tokens/1")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" } });
    await waitFor(() => expect(screen.queryByRole("row", { name: /laptop/ })).not.toBeInTheDocument());
    // The row that had focus is gone: focus is on a heading, not lost to the page.
    await waitFor(() => expect(document.activeElement).toBeInstanceOf(HTMLHeadingElement));
  });

  it("says a token that is already gone is gone, and refreshes", async () => {
    stubAccount("developer", { "DELETE /api/tokens/{id}": () => refused(404, "no such token") });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token ci" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Revoke token" }));
    expect(await screen.findByText("The token “ci” was already gone.")).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("keeps the confirmation open on a failure that can be retried", async () => {
    stubAccount("developer", { "DELETE /api/tokens/{id}": () => refused(500, null) });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token ci" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Revoke token" }));
    expect(await within(screen.getByRole("alertdialog")).findByRole("alert")).toHaveTextContent("Something went wrong (500). Try again.");
    expect(screen.getByRole("row", { name: /ci/ })).toBeInTheDocument();
  });
});

describe("Account: the shared API token (Owner)", () => {
  it("says it is on, and turning it off asks first and explains what happens", async () => {
    const { world, calls } = stubAccount("owner", {
      "PUT /api/settings/legacy-token": () => {
        world.legacy = { ...world.legacy, enabled: false, accepted: false };
        return world.legacy;
      },
    });
    renderApp("/account");
    const user = userEvent.setup();
    const section = await screen.findByRole("region", { name: "Shared API token" });
    expect(await within(section).findByText("On")).toBeInTheDocument();
    await user.click(within(section).getByRole("button", { name: "Turn off…" }));
    const dialog = screen.getByRole("alertdialog", { name: "Turn off the shared token?" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    expect(dialog).toHaveTextContent("get a 401, and their runs are not stored");
    expect(dialog).toHaveTextContent("Runs already recorded with it stay as they are, with no person.");
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(sentTo(calls, "PUT", "/api/settings/legacy-token")).toHaveLength(0);

    await user.click(within(section).getByRole("button", { name: "Turn off…" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Turn off the shared token" }));
    expect(await screen.findByText("The shared token is off. Only personal tokens record runs now.")).toBeInTheDocument();
    expect(sentTo(calls, "PUT", "/api/settings/legacy-token")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" }, body: { enabled: false } });
    expect(within(section).getByText("Off")).toBeInTheDocument();
    expect(within(section).getByRole("button", { name: "Turn on…" })).toBeInTheDocument();
  });

  it("turns it back on after a confirmation that says runs have no person", async () => {
    const { world, calls } = stubAccount("owner", {
      "PUT /api/settings/legacy-token": () => {
        world.legacy = { ...world.legacy, enabled: true, accepted: true };
        return world.legacy;
      },
    });
    world.legacy = { ...world.legacy, enabled: false, accepted: false };
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Turn on…" }));
    const dialog = screen.getByRole("alertdialog", { name: "Accept the shared token again?" });
    expect(dialog).toHaveTextContent("Runs recorded with it have no person and no token");
    await user.click(within(dialog).getByRole("button", { name: "Accept the shared token" }));
    expect(await screen.findByText("The shared token records runs again.")).toBeInTheDocument();
    expect(sentTo(calls, "PUT", "/api/settings/legacy-token")[0]?.body).toEqual({ enabled: true });
  });

  it("offers no switch when the server has no shared token", async () => {
    const { world } = stubAccount("owner");
    world.legacy = { configured: false, enabled: true, accepted: false, deprecated: true };
    renderApp("/account");
    expect(await screen.findByText(/started without a shared token/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Turn o/ })).not.toBeInTheDocument();
  });

  it("keeps the confirmation open, with the reason, when the change fails", async () => {
    stubAccount("owner", { "PUT /api/settings/legacy-token": () => refused(403, "owner only") });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Turn off…" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Turn off the shared token" }));
    expect(await within(screen.getByRole("alertdialog")).findByRole("alert")).toHaveTextContent("Your role no longer allows this.");
    expect(screen.getByText("On")).toBeInTheDocument();
  });

  it("offers a retry when the setting cannot be read", async () => {
    stubAccount("owner", { "GET /api/settings/legacy-token": () => refused(500, null) });
    renderApp("/account");
    expect(await screen.findByText("Could not load the shared token setting.")).toBeInTheDocument();
  });
});

describe("Account: transfer ownership (Owner)", () => {
  it("reuses the Members dialog, and afterwards the page is an Admin's: no Owner sections", async () => {
    const { world, calls } = stubAccount("owner", {
      "POST /api/members/transfer-ownership": () => {
        world.role = "admin";
        return { detail: "ownership transferred: you are now an Admin" };
      },
    });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    const dialog = screen.getByRole("alertdialog", { name: "Transfer ownership" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.type(within(dialog).getByLabelText("Your password"), "correct horse battery");
    await user.click(within(dialog).getByRole("button", { name: "Transfer ownership" }));
    expect(await screen.findByText("Ownership moved to Priya. You are now an Admin.")).toBeInTheDocument();
    expect(sentTo(calls, "POST", "/api/members/transfer-ownership")[0]?.body).toEqual({ user_id: 2, password: "correct horse battery" });
    await waitFor(() => expect(screen.queryByRole("region", { name: "Ownership" })).not.toBeInTheDocument());
    expect(screen.queryByRole("region", { name: "Shared API token" })).not.toBeInTheDocument();
    expect(screen.getByRole("region", { name: "Personal API tokens" })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole("heading", { level: 1, name: "Account" })).toHaveFocus());
  });

  it("shows the reason when the server refuses", async () => {
    stubAccount("owner", { "POST /api/members/transfer-ownership": () => refused(409, "ownership can only go to an Admin: make them one first", "not_an_admin") });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    await user.type(screen.getByLabelText("Your password"), "correct horse battery");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Transfer ownership" }));
    expect(await screen.findByRole("alertdialog", { name: "That change is not allowed" })).toHaveTextContent("Ownership can only go to an Admin.");
    await user.click(screen.getByRole("button", { name: "OK" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("offers a retry in place of the button when the people cannot be loaded", async () => {
    stubAccount("owner", { "GET /api/members": () => refused(500, null) });
    renderApp("/account");
    expect(await screen.findByText("Could not load the members.")).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Transfer ownership" })).not.toBeInTheDocument();
  });
});

describe("Account: leave the workspace", () => {
  const PASSWORD = "correct horse battery";

  it("is absent for the Owner, whose Ownership section says they cannot leave until they transfer", async () => {
    stubAccount("owner");
    renderApp("/account");
    const ownership = await screen.findByRole("region", { name: "Ownership" });
    expect(ownership).toHaveTextContent("You cannot leave the workspace until you transfer ownership.");
    expect(screen.queryByRole("region", { name: "Leave workspace" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^Leave workspace/ })).not.toBeInTheDocument();
  });

  it.each(["admin", "developer", "viewer"] as const)("shows a %s the section, and nothing is sent by opening or cancelling", async (role) => {
    const { calls } = stubAccount(role);
    renderApp("/account");
    const section = await screen.findByRole("region", { name: "Leave workspace" });
    const user = userEvent.setup();
    await user.click(within(section).getByRole("button", { name: "Leave workspace…" }));
    const dialog = screen.getByRole("alertdialog", { name: "Leave this workspace?" });
    expect(dialog).toHaveTextContent("signed out everywhere");
    expect(dialog).toHaveTextContent("personal tokens stop working");
    expect(dialog).toHaveTextContent("past runs stay under your name");
    expect(dialog).toHaveTextContent("An Admin can invite you again");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(sentTo(calls, "POST", "/api/members/leave")).toHaveLength(0);
  });

  it("asks for the password before sending anything", async () => {
    const { calls } = stubAccount("viewer");
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Leave workspace…" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Leave workspace" }));
    expect(await screen.findByText("Enter your password to confirm.")).toBeInTheDocument();
    expect(sentTo(calls, "POST", "/api/members/leave")).toHaveLength(0);
  });

  it("answers a wrong password on the field and keeps the dialog open", async () => {
    stubAccount("developer", { "POST /api/members/leave": () => refused(403, "the current password is wrong", "wrong_password") });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Leave workspace…" }));
    const dialog = screen.getByRole("alertdialog");
    await user.type(within(dialog).getByLabelText("Your password"), "not the password");
    await user.click(within(dialog).getByRole("button", { name: "Leave workspace" }));
    expect(await within(dialog).findByText("That password is not right. Enter your own password.")).toBeInTheDocument();
    expect(within(dialog).getByLabelText("Your password")).toHaveValue("");
    expect(screen.getByRole("heading", { level: 1, name: "Account" })).toBeInTheDocument();
  });

  it.each([
    [429, "throttled", /Too many attempts|try again/i],
    [403, "owner_protected", /Owner cannot leave/],
    [404, "not_found", /no longer a member/],
  ] as const)("shows a %s refusal (%s) in the dialog by its code", async (status, code, words) => {
    stubAccount("admin", { "POST /api/members/leave": () => refused(status, "reworded text that is not matched", code) });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Leave workspace…" }));
    const dialog = screen.getByRole("alertdialog");
    await user.type(within(dialog).getByLabelText("Your password"), PASSWORD);
    await user.click(within(dialog).getByRole("button", { name: "Leave workspace" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent(words);
  });

  it("ends the session and lands on sign-in with the notice", async () => {
    const held: { world?: World } = {};
    const { world, calls } = stubAccount("developer", {
      "POST /api/members/leave": () => {
        if (held.world) held.world.gone = true;
        return { detail: "you left the workspace" };
      },
    });
    held.world = world;
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Leave workspace…" }));
    const dialog = screen.getByRole("alertdialog");
    await user.type(within(dialog).getByLabelText("Your password"), PASSWORD);
    await user.click(within(dialog).getByRole("button", { name: "Leave workspace" }));
    expect(await screen.findByText(/You left the workspace\./)).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Welcome back" })).toBeInTheDocument();
    expect(sentTo(calls, "POST", "/api/members/leave")[0]?.body).toEqual({ password: PASSWORD });
    expect(sentTo(calls, "POST", "/api/auth/sign-out")).toHaveLength(0); // the server already ended it
    expect(window.location.href).not.toContain(PASSWORD);
  });
});

describe("Account: everyone's tokens (Admin and Owner)", () => {
  const everyoneCalls = (calls: string[]) => calls.filter((path) => path.includes("everyone"));

  it.each(["viewer", "developer"] as const)("does not draw the section for a %s, nor ask for everyone's tokens", async (role) => {
    const calls = stubAccount(role).calls;
    renderApp("/account");
    expect(await screen.findByRole("heading", { level: 1, name: "Account" })).toBeInTheDocument();
    if (role === "developer") await screen.findByRole("region", { name: "Personal API tokens" });
    expect(screen.queryByRole("region", { name: "Everyone's tokens" })).not.toBeInTheDocument();
    expect(everyoneCalls(calls)).toEqual([]);
  });

  it.each(["admin", "owner"] as const)("lists other people's tokens for an %s, leaving their own to Personal API tokens", async (role) => {
    const { calls } = stubAccount(role);
    renderApp("/account");
    const section = await screen.findByRole("region", { name: "Everyone's tokens" });
    const table = await within(section).findByRole("table", { name: "Everyone's tokens" });
    expect(everyoneCalls(calls)).toEqual(["/api/tokens?everyone=true"]);
    expect(within(table).getAllByRole("columnheader").map((cell) => cell.textContent)).toEqual(["Person", "Name", "Starts with", "Created", "Last used", "Actions"]);
    const deploy = within(table).getByRole("row", { name: /deploy/ });
    expect(deploy).toHaveTextContent("marco@acme.example");
    expect(deploy).toHaveTextContent("hmt_11abc…");
    expect(within(deploy).getByText("2 hours ago")).toBeInTheDocument();
    expect(within(table).getByRole("row", { name: /nightly/ })).toHaveTextContent("Never");
    // The caller's own tokens (user 7) are in Personal API tokens only.
    expect(within(table).queryByRole("row", { name: /laptop|ci\b/ })).not.toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Personal API tokens" })).getByRole("row", { name: /laptop/ })).toBeInTheDocument();
    expect(within(table).getAllByRole("button", { name: /^Revoke the token/ })).toHaveLength(2);
  });

  it("says nobody else has a token when only the caller's are there", async () => {
    const { world } = stubAccount("admin");
    world.everyone = world.tokens;
    renderApp("/account");
    const section = await screen.findByRole("region", { name: "Everyone's tokens" });
    expect(await within(section).findByText("Nobody else has a token.")).toBeInTheDocument();
    expect(within(section).queryByRole("table")).not.toBeInTheDocument();
  });

  it("offers a retry when everyone's tokens cannot be loaded, without disturbing Your tokens", async () => {
    let fail = true;
    const { world } = stubAccount("admin", { "GET /api/tokens?everyone": () => (fail ? refused(500, null) : { tokens: world.everyone }) });
    renderApp("/account");
    const section = await screen.findByRole("region", { name: "Everyone's tokens" });
    expect(await within(section).findByText("Could not load everyone's tokens.")).toBeInTheDocument();
    expect(await screen.findByRole("row", { name: /laptop/ })).toBeInTheDocument();
    fail = false;
    await userEvent.setup().click(within(section).getByRole("button", { name: "Try again" }));
    expect(await within(section).findByRole("table", { name: "Everyone's tokens" })).toBeInTheDocument();
  });

  it("asks before revoking someone else's token, says whose it is, and revokes only when confirmed", async () => {
    const { world, calls } = stubAccount("admin", {
      "DELETE /api/tokens/{id}": () => {
        world.everyone = world.everyone.filter((one) => one.id !== 11);
        return { detail: "token revoked" };
      },
    });
    renderApp("/account");
    const user = userEvent.setup();
    const opener = await screen.findByRole("button", { name: "Revoke the token deploy of marco@acme.example" });
    await user.click(opener);
    let dialog = screen.getByRole("alertdialog", { name: "Revoke the token “deploy”?" });
    expect(dialog).toHaveTextContent("This is marco@acme.example's token. It stops working at once");
    expect(dialog).toHaveTextContent("a job of theirs that still uses it gets a 401");
    expect(dialog).toHaveTextContent("Starts with hmt_11abc");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.click(within(dialog).getByRole("button", { name: "Cancel" }));
    expect(sentTo(calls, "DELETE", "/api/tokens/11")).toHaveLength(0);
    expect(opener).toHaveFocus();

    await user.click(opener);
    dialog = screen.getByRole("alertdialog");
    await user.click(within(dialog).getByRole("button", { name: "Revoke token" }));
    expect(await screen.findByText("The token “deploy” of marco@acme.example was revoked. It no longer works.")).toBeInTheDocument();
    expect(sentTo(calls, "DELETE", "/api/tokens/11")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" } });
    await waitFor(() => expect(screen.queryByRole("row", { name: /deploy/ })).not.toBeInTheDocument());
    expect(screen.getByRole("row", { name: /nightly/ })).toBeInTheDocument();
    await waitFor(() => expect(document.activeElement).toBeInstanceOf(HTMLHeadingElement));
  });

  it("lets the Owner revoke someone else's token the same way", async () => {
    const { calls } = stubAccount("owner");
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token nightly of ana@acme.example" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Revoke token" }));
    expect(await screen.findByText("The token “nightly” of ana@acme.example was revoked. It no longer works.")).toBeInTheDocument();
    expect(sentTo(calls, "DELETE", "/api/tokens/12")).toHaveLength(1);
  });

  it("says a token that is already gone is gone", async () => {
    stubAccount("admin", { "DELETE /api/tokens/{id}": () => refused(404, "no such token") });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token deploy of marco@acme.example" }));
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Revoke token" }));
    expect(await screen.findByText("The token “deploy” of marco@acme.example was already gone.")).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("keeps the confirmation open on a failure that can be retried, and explains a role that no longer allows it", async () => {
    let answer = () => refused(500, null);
    stubAccount("admin", { "DELETE /api/tokens/{id}": () => answer() });
    renderApp("/account");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the token deploy of marco@acme.example" }));
    const dialog = screen.getByRole("alertdialog");
    await user.click(within(dialog).getByRole("button", { name: "Revoke token" }));
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Something went wrong (500). Try again.");
    answer = () => refused(403, "no", "forbidden");
    await user.click(within(dialog).getByRole("button", { name: "Revoke token" }));
    await waitFor(() => expect(within(dialog).getByRole("alert")).toHaveTextContent("Your role no longer allows this."));
    expect(screen.getByRole("row", { name: /deploy/ })).toBeInTheDocument();
  });
});

describe("Account: the shared token notice (Admin)", () => {
  const NOTICE = "Shared API token in use";

  it("tells an Admin it is in use, with no switch and no write", async () => {
    const { calls } = stubAccount("admin");
    renderApp("/account");
    const notice = await screen.findByRole("region", { name: NOTICE });
    expect(notice).toHaveTextContent("Runs recorded with it have no person attached.");
    expect(notice).toHaveTextContent("deprecated in favour of personal tokens");
    expect(notice).toHaveTextContent("only the Owner can turn it off");
    expect(within(notice).queryByRole("button")).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Shared API token" })).not.toBeInTheDocument();
    expect(sentTo(calls, "PUT", "/api/settings/legacy-token")).toHaveLength(0);
  });

  it.each([
    ["the server has no shared token", { configured: false, enabled: true, accepted: false, deprecated: true as const }],
    ["the Owner turned it off", { configured: true, enabled: false, accepted: false, deprecated: true as const }],
  ])("says nothing to an Admin when %s", async (_name, legacy) => {
    const { world, calls } = stubAccount("admin");
    world.legacy = legacy;
    renderApp("/account");
    await screen.findByRole("region", { name: "Personal API tokens" });
    await waitFor(() => expect(touched(calls, "/api/settings/legacy-token")).toBe(true));
    await waitFor(() => expect(screen.queryByRole("region", { name: NOTICE })).not.toBeInTheDocument());
  });

  it("says nothing, and no error, when the setting cannot be read", async () => {
    const { calls } = stubAccount("admin", { "GET /api/settings/legacy-token": () => refused(500, null) });
    renderApp("/account");
    await screen.findByRole("region", { name: "Personal API tokens" });
    await waitFor(() => expect(touched(calls, "/api/settings/legacy-token")).toBe(true));
    expect(screen.queryByRole("region", { name: NOTICE })).not.toBeInTheDocument();
    expect(screen.queryByText("Could not load the shared token setting.")).not.toBeInTheDocument();
  });

  it.each(["viewer", "developer"] as const)("does not show a %s the notice or ask for the setting", async (role) => {
    const { calls } = stubAccount(role);
    renderApp("/account");
    await screen.findByRole("heading", { level: 1, name: "Account" });
    expect(screen.queryByRole("region", { name: NOTICE })).not.toBeInTheDocument();
    expect(touched(calls, "/api/settings")).toBe(false);
  });

  it("leaves the Owner with the switch only, not the notice", async () => {
    stubAccount("owner");
    renderApp("/account");
    expect(await screen.findByRole("region", { name: "Shared API token" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: NOTICE })).not.toBeInTheDocument();
  });
});
