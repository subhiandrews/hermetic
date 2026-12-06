import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it } from "vitest";
import { App, makeQueryClient } from "../App";
import type { InvitationPreview } from "../api/types";
import { authRoutes, me, refused, renderApp, run, service, setCsrfCookie, stubApi } from "../test/helpers";
import { Where } from "../test/where";

const LINK = "/accept-invitation#token=secret-invite-token";
const BAD = "this invitation is not valid, has expired or was already used: ask an admin";
const PASSWORD = "orchid lantern carpet";

const preview = (overrides: Partial<InvitationPreview> = {}): InvitationPreview => ({
  workspace: "Acme Payments",
  email: "sam@acme.example",
  role: "viewer",
  ...overrides,
});

function stubInvite(
  look: () => unknown = () => preview(),
  accept: () => unknown = () => me("viewer", { id: 9, email: "sam@acme.example", name: "Sam Okafor" }),
) {
  setCsrfCookie("tok");
  let joined = false; // the server's cookie: from the acceptance on, status and session say who it is
  return stubApi({
    ...authRoutes("signed-out"),
    "/api/auth/status$": () => ({ accounts: true, setup: false, registration_open: false, email: true, signed_in: joined }),
    "/api/auth/session$": () => me("viewer", { id: 9, email: "sam@acme.example", name: "Sam Okafor" }),
    "/api/invitations/preview$": look,
    "/api/invitations/accept$": () => {
      const answer = accept();
      joined = !(answer instanceof Response);
      return answer;
    },
    "/api/services$": () => [service("petclinic", [run()])],
  });
}

afterEach(() => setCsrfCookie(null));

async function fill(user: ReturnType<typeof userEvent.setup>, name = "Sam Okafor", password = PASSWORD) {
  if (name) await user.type(screen.getByLabelText("Your name"), name);
  if (password) await user.type(screen.getByLabelText("Create a password"), password);
}

describe("Accept invitation: a valid link", () => {
  it("shows the workspace, the role and the fixed email, and asks only for a name and a password", async () => {
    const calls = stubInvite();
    renderApp(LINK);
    const heading = await screen.findByRole("heading", { level: 1, name: "Acme Payments" });
    expect(heading).toHaveFocus();
    expect(screen.getByText("Viewer")).toBeInTheDocument();
    expect(screen.getByText(/Can see the dashboard\. Nothing else\. An admin can change your role later\./)).toBeInTheDocument();
    const email = screen.getByLabelText("Email");
    expect(email).toHaveValue("sam@acme.example");
    expect(email).toHaveAttribute("readonly");
    expect(email).toHaveAccessibleDescription("Set by the invitation. It cannot be changed here.");
    expect(screen.getByLabelText("Your name")).toHaveAttribute("autocomplete", "name");
    expect(screen.getByLabelText("Create a password")).toHaveAttribute("type", "password");
    expect(screen.getByLabelText("Create a password")).toHaveAttribute("autocomplete", "new-password");
    expect(screen.getAllByRole("textbox").length + document.querySelectorAll('input[type="password"]').length).toBe(3);
    const posts = calls.sent.filter((request) => request.path === "/api/invitations/preview");
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({ method: "POST", headers: { "x-csrf-token": "tok" }, body: { token: "secret-invite-token" } });
  });

  it.each([
    ["admin", /invite people and change roles/],
    ["developer", /plus record runs/],
  ] as const)("says what a %s can do", async (role, words) => {
    stubInvite(() => preview({ role }));
    renderApp(LINK);
    await screen.findByRole("heading", { name: "Acme Payments" });
    expect(screen.getByText(words)).toBeInTheDocument();
  });

  it("asks once even when React runs the effect twice, and takes the token out of the address bar", async () => {
    const calls = stubInvite();
    let hash = "unset";
    render(
      <StrictMode>
        <MemoryRouter initialEntries={[LINK]}>
          <App client={makeQueryClient()} />
          <Where onChange={(location) => (hash = location.hash)} />
        </MemoryRouter>
      </StrictMode>,
    );
    await screen.findByRole("heading", { name: "Acme Payments" });
    expect(hash).toBe("");
    expect(calls.sent.filter((request) => request.path === "/api/invitations/preview")).toHaveLength(1);
    expect(calls.every((path) => !path.includes("secret-invite-token"))).toBe(true);
  });

  it("shows a checking state while it asks", async () => {
    stubInvite(() => new Promise(() => undefined) as never);
    renderApp(LINK);
    expect(await screen.findByRole("status")).toHaveTextContent("Checking your invitation");
  });

  it("checks the name and the password, and puts focus on the first problem", async () => {
    const calls = stubInvite();
    renderApp(LINK);
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Acme Payments" });
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    const name = screen.getByLabelText("Your name");
    expect(name).toBeInvalid();
    expect(name).toHaveFocus();
    expect(name).toHaveAccessibleDescription("Enter your name.");
    expect(screen.getByLabelText("Create a password")).toHaveAccessibleDescription(/At least 12 characters.*Use at least 12 characters/);
    await user.type(name, "Sam");
    await user.type(screen.getByLabelText("Create a password"), "short");
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    expect(screen.getByLabelText("Create a password")).toHaveFocus();
    expect(calls.sent.filter((request) => request.path === "/api/invitations/accept")).toHaveLength(0);
  });

  it("joins: sends the token, name and password in the body, signs the person in and opens the dashboard", async () => {
    const calls = stubInvite();
    renderApp(LINK);
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Acme Payments" });
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    expect(await screen.findByRole("link", { name: "petclinic" })).toBeInTheDocument();
    const accept = calls.sent.find((request) => request.path === "/api/invitations/accept");
    expect(accept).toMatchObject({
      method: "POST",
      headers: { "x-csrf-token": "tok" },
      body: { token: "secret-invite-token", name: "Sam Okafor", password: PASSWORD },
    });
    expect(screen.getByRole("button", { name: "Account menu for Sam Okafor" })).toBeInTheDocument();
    // Neither the token nor the password is ever in an address.
    expect(calls.every((path) => !path.includes("secret-invite-token") && !path.includes("orchid"))).toBe(true);
  });

  it("goes back to the unusable state when the link was used in the meantime", async () => {
    stubInvite(undefined, () => refused(400, BAD, "bad_link"));
    renderApp(LINK);
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Acme Payments" });
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    const heading = await screen.findByRole("heading", { level: 1, name: "This invitation cannot be used" });
    expect(heading).toHaveFocus();
  });

  it("names a field the server rejected, in our words", async () => {
    stubInvite(undefined, () => refused(422, [{ loc: ["body", "name"], msg: "String should have at most 200 characters" }]));
    renderApp(LINK);
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Acme Payments" });
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    await waitFor(() => expect(screen.getByLabelText("Your name")).toHaveAccessibleDescription("Enter your name, up to 200 characters."));
    expect(screen.getByLabelText("Your name")).toHaveFocus();
    expect(document.body).not.toHaveTextContent("String should have");
  });

  it.each([
    [429, "too many attempts", /Too many requests\. Try again in 45 seconds\./],
    [503, "the server is busy checking passwords: try again in a moment", /The server is busy\. Try again in a moment\./],
    [500, "internal error: orchid lantern carpet", /Something went wrong \(500\)\. Try again\./],
  ])("explains a %s without quoting the server, and keeps what was typed apart from the password", async (status, detail, words) => {
    stubInvite(undefined, () => refused(status, detail, { "Retry-After": "45" }, status === 503 ? "busy" : undefined));
    renderApp(LINK);
    const user = userEvent.setup();
    await screen.findByRole("heading", { name: "Acme Payments" });
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Accept invitation and sign in" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.getByLabelText("Your name")).toHaveValue("Sam Okafor");
    expect(document.body).not.toHaveTextContent("internal error");
    expect(document.body).not.toHaveTextContent("secret-invite-token");
  });
});

describe("Accept invitation: a link that cannot be used", () => {
  it("says so for an expired, cancelled or used one (the server gives one answer) and what to do", async () => {
    stubInvite(() => refused(400, BAD, "bad_link"));
    renderApp(LINK);
    const heading = await screen.findByRole("heading", { level: 1, name: "This invitation cannot be used" });
    expect(heading).toHaveFocus();
    expect(screen.getByText("Invitation not usable")).toBeInTheDocument();
    expect(screen.getByText(/expired \(invitations last 7 days\), been cancelled by an admin, or already been used/)).toBeInTheDocument();
    expect(screen.getByText(/Ask an admin of the workspace to send a new invitation/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/sign-in");
    expect(screen.queryByLabelText("Create a password")).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("ask an admin:"); // not the server's wording
  });

  it("says the same without a link at all, and asks nothing of the server", async () => {
    const calls = stubInvite();
    renderApp("/accept-invitation");
    expect(await screen.findByRole("heading", { level: 1, name: "This invitation cannot be used" })).toBeInTheDocument();
    expect(calls.some((path) => path.startsWith("/api/invitations"))).toBe(false);
  });

  it("says the server keeps no accounts", async () => {
    stubInvite(() => refused(404, "accounts are not configured on this server", "no_accounts"));
    renderApp(LINK);
    expect(await screen.findByRole("heading", { level: 1, name: "This server has no accounts" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Go to the dashboard" })).toHaveAttribute("href", "/");
  });

  it("tells a throttled or failed check apart from a bad link, and tries again with the token it kept", async () => {
    let answer: () => unknown = () => refused(429, "too many attempts", { "Retry-After": "120" });
    const calls = stubInvite(() => answer());
    renderApp(LINK);
    const user = userEvent.setup();
    const heading = await screen.findByRole("heading", { level: 1, name: "We could not check the invitation" });
    expect(heading).toHaveFocus();
    expect(screen.getByRole("alert")).toHaveTextContent("Too many requests. Try again in 2 minutes.");
    answer = () => preview();
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Acme Payments" })).toBeInTheDocument();
    const posts = calls.sent.filter((request) => request.path === "/api/invitations/preview");
    expect(posts.map((request) => request.body)).toEqual([{ token: "secret-invite-token" }, { token: "secret-invite-token" }]);
  });
});
