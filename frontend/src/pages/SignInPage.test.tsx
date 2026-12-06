import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App, makeQueryClient } from "../App";
import { authRoutes, me, refused, renderApp, run, service, setCsrfCookie, stubApi } from "../test/helpers";
import { Where } from "../test/where";

const PASSWORD = "correct horse battery";

function stubSignIn(signIn: () => unknown, mode: Parameters<typeof authRoutes>[0] = "signed-out", extra = {}) {
  setCsrfCookie("tok");
  let open = false;
  const routes = authRoutes(mode);
  return stubApi({
    ...routes,
    // The server says the person is signed in once a sign-in has succeeded.
    "/api/auth/status$": (url, init) => ({ ...(routes["/api/auth/status$"]?.(url, init) as object), signed_in: open }),
    "/api/auth/session$": () => me("developer"),
    "/api/auth/sign-in$": () => {
      const answer = signIn();
      if (!(answer instanceof Response)) open = true;
      return answer;
    },
    "/api/auth/resend-verification$": () => ({ detail: "sent" }),
    "/api/services$": () => [service("petclinic", [run()])],
    ...extra,
  });
}

async function signIn(user: ReturnType<typeof userEvent.setup>, email = "dana@acme.example", password = PASSWORD) {
  await user.type(await screen.findByLabelText("Email"), email);
  await user.type(screen.getByLabelText("Password"), password);
  await user.click(screen.getByRole("button", { name: "Sign in" }));
}

afterEach(() => {
  vi.useRealTimers();
});

describe("Sign in", () => {
  it("is a form with real labels and the autocomplete values password managers expect", async () => {
    stubSignIn(() => me("viewer"));
    renderApp("/sign-in");
    expect(await screen.findByRole("heading", { level: 1, name: "Welcome back" })).toBeInTheDocument();
    expect(document.title).toBe("Hermetic: Sign in");
    expect(screen.getByLabelText("Email")).toHaveAttribute("autocomplete", "username");
    expect(screen.getByLabelText("Password")).toHaveAttribute("autocomplete", "current-password");
    expect(screen.getByLabelText("Password")).toHaveAttribute("type", "password");
    expect(screen.getByRole("link", { name: "Forgot password?" })).toHaveAttribute("href", "/reset-password");
  });

  it("does not offer Create an account once the install has accounts", async () => {
    stubSignIn(() => me("viewer"));
    renderApp("/sign-in");
    await screen.findByRole("heading", { name: "Welcome back" });
    expect(screen.queryByRole("link", { name: "Create an account" })).not.toBeInTheDocument();
    expect(screen.queryByText(/No account exists yet/)).not.toBeInTheDocument();
  });

  it("offers Create an account in setup mode only, and says nobody can sign in yet", async () => {
    stubSignIn(() => me("viewer"), "setup");
    renderApp("/sign-in");
    expect(await screen.findByRole("link", { name: "Create an account" })).toHaveAttribute("href", "/register");
    expect(screen.getByText(/No account exists yet/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Register the Owner" })).toHaveAttribute("href", "/register");
  });

  it("says so when the server has no accounts", async () => {
    stubSignIn(() => me("viewer"), "no-accounts");
    renderApp("/sign-in");
    expect(await screen.findByText(/does not keep accounts/)).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Create an account" })).not.toBeInTheDocument();
  });

  it("has the SSO slot drawn but off, marked Not available yet", async () => {
    stubSignIn(() => me("viewer"));
    renderApp("/sign-in");
    const sso = await screen.findByRole("button", { name: "Continue with SSO" });
    expect(sso).toBeDisabled();
    expect(sso).toHaveAccessibleDescription(/Not available yet/);
  });

  it("checks the fields before it asks, with messages tied to the inputs and focus on the first", async () => {
    stubSignIn(() => me("viewer"));
    renderApp("/sign-in");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Sign in" }));
    const email = screen.getByLabelText("Email");
    expect(email).toBeInvalid();
    expect(email).toHaveAccessibleDescription(/Enter an email address/);
    expect(email).toHaveFocus();
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription("Enter your password.");
    expect(vi.mocked(fetch).mock.calls.map(([path]) => String(path))).not.toContain("/api/auth/sign-in");
  });

  it("signs in with the CSRF header, shows the dashboard and the account in the header", async () => {
    const calls = stubSignIn(() => me("developer"));
    renderApp("/sign-in");
    const user = userEvent.setup();
    await signIn(user, "Dana@Acme.example");
    expect(await screen.findByRole("link", { name: "petclinic" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Account menu for Dana Reyes/ })).toHaveTextContent("Developer");
    expect(calls.sent.find((request) => request.path === "/api/auth/sign-in")).toMatchObject({
      method: "POST",
      headers: { "x-csrf-token": "tok" },
      body: { email: "Dana@Acme.example", password: PASSWORD },
    });
    for (const path of calls) expect(path).not.toContain(PASSWORD);
  });

  it("returns to the page it was sent from, and only to a page of this app", async () => {
    stubSignIn(() => me("developer"));
    for (const [from, landed] of [
      ["/services/petclinic", "/services/petclinic"],
      ["//evil.example/x", "/"],
      ["https://evil.example", "/"],
    ] as const) {
      let path = "";
      const { unmount } = render(
        <MemoryRouter initialEntries={[{ pathname: "/sign-in", state: { from } }]}>
          <App client={makeQueryClient()} />
          <Where onChange={(location) => (path = location.pathname)} />
        </MemoryRouter>,
      );
      await signIn(userEvent.setup());
      await waitFor(() => expect(path).toBe(landed));
      unmount();
      stubSignIn(() => me("developer"));
    }
  });

  it("goes straight on when someone already signed in opens it", async () => {
    stubApi({ ...authRoutes("viewer"), "/api/services$": () => [] });
    renderApp("/sign-in");
    expect(await screen.findByRole("heading", { name: "Services" })).toBeInTheDocument();
  });

  it("gives a wrong password and an unknown address the same words, and returns to the password", async () => {
    stubSignIn(() => refused(401, "wrong email or password", "wrong_credentials"));
    renderApp("/sign-in");
    const user = userEvent.setup();
    await signIn(user, "ghost@nowhere.example", "no such passphrase");
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("That email and password do not match. Check them and try again.");
    const password = screen.getByLabelText("Password");
    expect(password).toHaveValue("");
    expect(password).toHaveFocus();
    expect(password).toBeInvalid();
    expect(password).toHaveAccessibleDescription(/do not match/);
    expect(screen.getByLabelText("Email")).toHaveValue("ghost@nowhere.example");
    expect(alert.textContent).not.toMatch(/ghost|exist|registered|not found/i);
  });

  it("tells an unverified person to verify, and offers a new link with a countdown", async () => {
    const calls = stubSignIn(() => refused(403, "verify your email first: open the link we sent, or ask for a new one", "unverified"));
    renderApp("/sign-in");
    const user = userEvent.setup();
    await signIn(user);
    expect(await screen.findByRole("alert")).toHaveTextContent("Verify your email before signing in. We sent a link to dana@acme.example.");
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("button", { name: "Send again in 1:00" })).toBeDisabled();
    expect(screen.getByRole("status")).toHaveTextContent("If that address can use it");
    expect(calls.sent.find((request) => request.path === "/api/auth/resend-verification")).toMatchObject({ body: { email: "dana@acme.example" } });
    act(() => vi.advanceTimersByTime(60_000));
    expect(screen.getByRole("button", { name: "Send a new link" })).toBeEnabled();
  });

  it("shows the wait when a new link is asked for too soon", async () => {
    stubSignIn(() => refused(403, "verify your email first: open the link", "unverified"), "signed-out", {
      "/api/auth/resend-verification$": () => refused(429, "too many attempts: wait before trying again", { "Retry-After": "20" }),
    });
    renderApp("/sign-in");
    const user = userEvent.setup();
    await signIn(user);
    await screen.findByRole("alert");
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByText(/Try again in 20 seconds/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Send again in 0:20" })).toBeDisabled();
  });

  it("answers throttling with the time to try again and a way out, the same for any address", async () => {
    stubSignIn(() => refused(429, "too many attempts: wait before trying again", { "Retry-After": "900" }));
    renderApp("/sign-in");
    const user = userEvent.setup();
    await signIn(user);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent(/Too many attempts\. Sign-in is paused for a while: try again at \d\d:\d\d \(in 15 minutes\), or reset your password\./);
    expect(alert.querySelector("a")).toHaveAttribute("href", "/reset-password");
    expect(screen.getByLabelText("Password")).toHaveFocus();
  });

  it("answers throttling that names no wait without inventing one", async () => {
    stubSignIn(() => refused(429, "too many attempts"));
    renderApp("/sign-in");
    await signIn(userEvent.setup());
    expect(await screen.findByRole("alert")).toHaveTextContent("Sign-in is paused for a while, or reset your password.");
  });

  it.each([
    ["a removed member", () => refused(403, "this account is no longer a member of the workspace: ask an admin", "removed"), /no longer a member of the workspace/],
    ["a busy server", () => refused(503, "the server is busy checking passwords", { "Retry-After": "1" }, "busy"), /server is busy/],
    ["a broken server", () => refused(500, "internal server error"), /Something went wrong \(500\)/],
  ])("explains %s", async (_name, answer, words) => {
    stubSignIn(answer);
    renderApp("/sign-in");
    await signIn(userEvent.setup());
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
  });

  it("says when the server cannot be reached", async () => {
    stubSignIn(() => {
      throw new TypeError("offline");
    });
    renderApp("/sign-in");
    await signIn(userEvent.setup());
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not reach the server");
  });

  it("says why the person is here after a session ended, and after a password reset", async () => {
    stubSignIn(() => me("viewer"));
    for (const [state, words] of [
      [{ ended: true }, "Your session ended. Sign in again to continue."],
      [{ notice: "reset" }, "Your password was changed. Sign in with the new one."],
      [{ notice: "left" }, "You left the workspace. Your sessions and tokens there have ended."],
    ] as const) {
      const { unmount } = render(
        <MemoryRouter initialEntries={[{ pathname: "/sign-in", state }]}>
          <App client={makeQueryClient()} />
        </MemoryRouter>,
      );
      expect(await screen.findByText(words)).toBeInTheDocument();
      unmount();
    }
  });

  it("offers a retry when the page cannot ask the server", async () => {
    stubApi({ "/api/auth/status$": () => refused(500, "internal server error") });
    renderApp("/sign-in");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load this page");
  });
});
