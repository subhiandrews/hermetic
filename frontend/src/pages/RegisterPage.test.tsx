import { act, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { authRoutes, refused, renderApp, setCsrfCookie, stubApi } from "../test/helpers";

const PASSWORD = "correct horse battery";

function stubRegister(register: (body: unknown) => unknown = () => ({ detail: "check your email for a link to confirm this address" }), mode: Parameters<typeof authRoutes>[0] = "setup", status = {}) {
  setCsrfCookie("tok");
  return stubApi({
    ...authRoutes(mode, status),
    "/api/auth/register$": (_url, init) => register(JSON.parse(String(init?.body))),
    "/api/auth/resend-verification$": () => ({ detail: "if that address can use it, a link was sent" }),
  });
}

async function fill(user: ReturnType<typeof userEvent.setup>, values: { email?: string; password?: string; workspace?: string; code?: string } = {}) {
  await user.type(screen.getByLabelText("Work email"), values.email ?? "Dana@Acme.example");
  await user.type(screen.getByLabelText("Password"), values.password ?? PASSWORD);
  await user.type(screen.getByLabelText("Workspace name"), values.workspace ?? "Acme Payments");
  await user.type(screen.getByLabelText("Setup code"), values.code ?? "K7P2-9QXA");
}

afterEach(() => {
  vi.useRealTimers();
});

describe("Register", () => {
  it("is a form with real labels, hints and the right autocomplete values", async () => {
    stubRegister();
    renderApp("/register");
    expect(await screen.findByRole("heading", { level: 1, name: "Create your account" })).toBeInTheDocument();
    expect(document.title).toBe("Hermetic: Create your account");
    expect(screen.getByText("Step 1 of 2")).toBeInTheDocument();
    const fields = {
      "Work email": ["email", "email"],
      Password: ["password", "new-password"],
      "Workspace name": ["text", "organization"],
      "Setup code": ["text", "one-time-code"],
    } as const;
    for (const [label, [type, autocomplete]] of Object.entries(fields)) {
      const input = screen.getByLabelText(label);
      expect(input).toHaveAttribute("type", type);
      expect(input).toHaveAttribute("autocomplete", autocomplete);
      expect(input).toBeRequired();
      expect(input).toHaveAccessibleDescription(); // each has its hint
    }
    expect(screen.getByLabelText("Setup code")).toHaveAccessibleDescription(/server log/);
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/sign-in");
  });

  it("names every missing field next to it, ties the message to the input and focuses the first", async () => {
    stubRegister();
    renderApp("/register");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Password"), "short");
    await user.click(screen.getByRole("button", { name: "Create account" }));
    const email = screen.getByLabelText("Work email");
    expect(email).toBeInvalid();
    expect(email).toHaveAccessibleDescription(/Enter an email address/);
    expect(screen.getByLabelText("Password")).toHaveAccessibleDescription(/at least 12 characters/i);
    expect(screen.getByLabelText("Workspace name")).toHaveAccessibleDescription(/Enter a workspace name/);
    expect(screen.getByLabelText("Setup code")).toHaveAccessibleDescription(/Enter the setup code/);
    expect(email).toHaveFocus();
    expect(vi.mocked(fetch).mock.calls.map(([path]) => String(path))).not.toContain("/api/auth/register");
  });

  it("sends the details with the CSRF header, then shows Check your email and forgets the password", async () => {
    const calls = stubRegister();
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    const heading = await screen.findByRole("heading", { level: 1, name: "Check your email" });
    expect(heading).toHaveFocus();
    expect(screen.getByText("Step 2 of 2")).toBeInTheDocument();
    expect(screen.getByText("dana@acme.example")).toBeInTheDocument();
    expect(screen.getByText(/expires in 24 hours/)).toBeInTheDocument();
    const sent = calls.sent.find((request) => request.path === "/api/auth/register");
    expect(sent).toMatchObject({
      method: "POST",
      headers: { "x-csrf-token": "tok" },
      body: { email: "Dana@Acme.example", password: PASSWORD, workspace: "Acme Payments", setup_code: "K7P2-9QXA" },
    });
    // The password was in a body only: no URL carried it, and the page no longer holds it.
    for (const path of calls) expect(path).not.toContain(PASSWORD);
    expect(document.body.textContent).not.toContain(PASSWORD);
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
  });

  it("makes the person wait a minute before asking for another link, with a visible countdown", async () => {
    const calls = stubRegister();
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await user.click(screen.getByRole("button", { name: "Create account" }));
    const wait = await screen.findByRole("button", { name: "Send again in 1:00" });
    expect(wait).toBeDisabled();
    act(() => vi.advanceTimersByTime(18_000));
    expect(screen.getByRole("button", { name: "Send again in 0:42" })).toBeDisabled();
    act(() => vi.advanceTimersByTime(42_000));
    const again = screen.getByRole("button", { name: "Send a new link" });
    expect(again).toBeEnabled();
    vi.useRealTimers();
    await user.click(again);
    expect(await screen.findByRole("status")).toHaveTextContent("If that address can use it, a new link is on its way");
    expect(calls.sent.find((request) => request.path === "/api/auth/resend-verification")).toMatchObject({ body: { email: "dana@acme.example" } });
    expect(screen.getByRole("button", { name: "Send again in 1:00" })).toBeDisabled();
  });

  it("answers a refused resend with the server's wait", async () => {
    stubApi({
      ...authRoutes("setup"),
      "/api/auth/register$": () => ({ detail: "ok" }),
      "/api/auth/resend-verification$": () => refused(429, "too many attempts: wait before trying again", { "Retry-After": "30" }),
    });
    setCsrfCookie("tok");
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await user.click(screen.getByRole("button", { name: "Create account" }));
    await screen.findByRole("heading", { name: "Check your email" });
    act(() => vi.advanceTimersByTime(60_000));
    vi.useRealTimers();
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again in 30 seconds");
    expect(screen.getByRole("button", { name: "Send again in 0:30" })).toBeDisabled();
  });

  it("starts again from the check-your-email state", async () => {
    stubRegister();
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    await screen.findByRole("heading", { name: "Check your email" });
    await user.click(screen.getByRole("button", { name: "Start again" }));
    expect(screen.getByLabelText("Work email")).toHaveValue("");
    expect(screen.getByLabelText("Password")).toHaveValue("");
  });

  it("puts a wrong setup code next to the setup code field and focuses it", async () => {
    stubRegister(() => refused(403, "the setup code is wrong: it is printed in the server log", "setup_code"));
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    const code = screen.getByLabelText("Setup code");
    await waitFor(() => expect(code).toBeInvalid());
    expect(code).toHaveAccessibleDescription(/not right/);
    expect(code).toHaveFocus();
  });

  it("turns into the closed page when someone registered first", async () => {
    let closed = false;
    setCsrfCookie("tok");
    stubApi({
      "/api/auth/status$": () => ({ accounts: true, setup: !closed, registration_open: !closed, email: true, signed_in: false }),
      "/api/auth/register$": () => {
        closed = true;
        return refused(403, "registration is closed: people join by invitation", "registration_closed");
      },
    });
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Registration is closed" })).toBeInTheDocument();
  });

  it("maps a 422 to the field it names", async () => {
    stubRegister(() => refused(422, [{ loc: ["workspace"], msg: "must not contain control characters" }, { loc: ["*"], msg: "x" }]));
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    const workspace = screen.getByLabelText("Workspace name");
    await waitFor(() => expect(workspace).toBeInvalid());
    expect(workspace).toHaveFocus();
  });

  it.each([
    ["a 422 with no known field", () => refused(422, "the body is not valid JSON"), /Something went wrong \(422\)/],
    ["a throttled address", () => refused(429, "too many attempts: wait before trying again", { "Retry-After": "120" }), /Try again in 2 minutes/],
    ["a server that cannot send mail", () => refused(503, "this server cannot send email: start it with --smtp-host", "no_mail"), /This server cannot send email/],
    ["a server too busy", () => refused(503, "the server is busy checking passwords: try again", { "Retry-After": "1" }, "busy"), /server is busy/],
    ["a server error", () => refused(500, "internal server error"), /Something went wrong \(500\)/],
  ])("explains %s without quoting anything else", async (_name, answer, words) => {
    stubRegister(answer);
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
    expect(screen.getByLabelText("Password")).toHaveValue(PASSWORD); // nothing was lost
  });

  it("says when the server cannot be reached", async () => {
    stubRegister(() => {
      throw new TypeError("offline");
    });
    renderApp("/register");
    const user = userEvent.setup();
    await screen.findByLabelText("Work email");
    await fill(user);
    await user.click(screen.getByRole("button", { name: "Create account" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not reach the server");
  });

  it("disables the button, with the reason beside it, when the server cannot send mail", async () => {
    stubRegister(undefined, "setup", { email: false });
    renderApp("/register");
    const button = await screen.findByRole("button", { name: "Create account" });
    expect(button).toBeDisabled();
    expect(button).toHaveAccessibleDescription(/cannot send email yet/);
    expect(screen.getByRole("alert")).toHaveTextContent("--smtp-host");
  });

  it.each([
    ["registration is over", "signed-out", "Registration is closed", "/sign-in"],
    ["the server has no accounts", "no-accounts", "This server has no accounts", "/"],
  ] as const)("is a closed door when %s", async (_name, mode, heading, to) => {
    stubRegister(undefined, mode);
    renderApp("/register");
    const title = await screen.findByRole("heading", { level: 1, name: heading });
    expect(title).toHaveFocus();
    expect(screen.queryByLabelText("Work email")).not.toBeInTheDocument();
    expect(within(screen.getByRole("main")).getByRole("link")).toHaveAttribute("href", to);
  });

  it("offers a retry when the page cannot ask the server", async () => {
    stubApi({ "/api/auth/status$": () => refused(500, "internal server error") });
    renderApp("/register");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load this page");
  });
});
