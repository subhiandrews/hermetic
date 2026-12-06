import { act, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { StrictMode } from "react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App, makeQueryClient } from "../App";
import { authRoutes, refused, renderApp, setCsrfCookie, stubApi } from "../test/helpers";
import { Where } from "../test/where";

const LINK = "/verify-email#token=abc123";

function stubVerify(verify: () => unknown, resend: () => unknown = () => ({ detail: "if that address can use it, a link was sent" })) {
  setCsrfCookie("tok");
  return stubApi({
    ...authRoutes("signed-out"),
    "/api/auth/verify-email$": verify,
    "/api/auth/resend-verification$": resend,
  });
}

afterEach(() => {
  vi.useRealTimers();
});

describe("Verify email", () => {
  it("confirms a valid link once, even when React runs the effect twice, and says you can sign in", async () => {
    const calls = stubVerify(() => ({ detail: "email confirmed: you can sign in" }));
    const client = makeQueryClient();
    render(
      <StrictMode>
        <MemoryRouter initialEntries={[LINK]}>
          <App client={client} />
        </MemoryRouter>
      </StrictMode>,
    );
    const heading = await screen.findByRole("heading", { level: 1, name: "You are all set" });
    expect(heading).toHaveFocus();
    expect(screen.getByText("Email verified")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Continue to sign in" })).toHaveAttribute("href", "/sign-in");
    const posts = calls.sent.filter((request) => request.path === "/api/auth/verify-email");
    expect(posts).toHaveLength(1);
    expect(posts[0]).toMatchObject({ method: "POST", headers: { "x-csrf-token": "tok" }, body: { token: "abc123" } });
  });

  it("shows a checking state while it asks", async () => {
    stubVerify(() => new Promise(() => undefined) as never);
    renderApp(LINK);
    expect(await screen.findByRole("status")).toHaveTextContent("Checking your link");
  });

  it("takes the token out of the address bar", async () => {
    stubVerify(() => ({ detail: "ok" }));
    let hash = "unset";
    render(
      <MemoryRouter initialEntries={[LINK]}>
        <App client={makeQueryClient()} />
        <Where onChange={(location) => (hash = location.hash)} />
      </MemoryRouter>,
    );
    await screen.findByRole("heading", { name: "You are all set" });
    expect(hash).toBe("");
  });

  it("says an expired or used link no longer works and asks for the address to send a new one", async () => {
    const calls = stubVerify(() => refused(400, "this link is not valid, has expired or was already used: ask for a new one", "bad_link"));
    renderApp(LINK);
    const user = userEvent.setup();
    const heading = await screen.findByRole("heading", { level: 1, name: "This link has expired" });
    expect(heading).toHaveFocus();
    expect(screen.getByText("Link no longer works")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Sign in" })).toHaveAttribute("href", "/sign-in");
    await user.type(screen.getByLabelText("Email"), "Dana@Acme.example");
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Check your email" })).toHaveFocus();
    expect(screen.getByText(/If an account exists for that address/)).toBeInTheDocument();
    expect(screen.getByText(/nobody can use this page to find out who is registered/)).toBeInTheDocument();
    expect(calls.sent.find((request) => request.path === "/api/auth/resend-verification")).toMatchObject({ body: { email: "Dana@Acme.example" } }); // the server lower-cases it
  });

  it("counts down before it allows another link", async () => {
    stubVerify(() => refused(400, "this link is not valid", "bad_link"));
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "dana@acme.example");
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("button", { name: "Send again in 1:00" })).toBeDisabled();
    act(() => vi.advanceTimersByTime(18_000));
    expect(screen.getByRole("button", { name: "Send again in 0:42" })).toBeDisabled();
    act(() => vi.advanceTimersByTime(42_000));
    expect(screen.getByRole("button", { name: "Send again" })).toBeEnabled();
  });

  it("sends again after the wait, and shows the server's wait when it is asked too soon", async () => {
    let tries = 0;
    stubVerify(
      () => refused(400, "this link is not valid", "bad_link"),
      () => {
        tries += 1;
        return tries === 3 ? refused(429, "too many attempts: wait before trying again", { "Retry-After": "45" }) : { detail: "sent" };
      },
    );
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "dana@acme.example");
    vi.useFakeTimers({ toFake: ["setInterval", "clearInterval"] });
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    await screen.findByRole("heading", { name: "Check your email" });
    act(() => vi.advanceTimersByTime(60_000));
    await user.click(screen.getByRole("button", { name: "Send again" }));
    expect(await screen.findByRole("button", { name: "Send again in 1:00" })).toBeDisabled();
    act(() => vi.advanceTimersByTime(60_000));
    await user.click(screen.getByRole("button", { name: "Send again" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again in 45 seconds");
    expect(screen.getByRole("button", { name: "Send again in 0:45" })).toBeDisabled();
  });

  it("asks for an address when there is no token at all", async () => {
    stubVerify(() => ({ detail: "never asked" }));
    renderApp("/verify-email");
    expect(await screen.findByRole("heading", { level: 1, name: "Send a new verification link" })).toBeInTheDocument();
    expect(screen.queryByText("Link no longer works")).not.toBeInTheDocument();
    expect(vi.mocked(fetch).mock.calls.map(([path]) => String(path))).not.toContain("/api/auth/verify-email");
  });

  it("checks the address before it sends, and says what went wrong afterwards", async () => {
    stubVerify(() => ({}), () => refused(503, "this server cannot send email: set it up with --smtp-host", "no_mail"));
    renderApp("/verify-email");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "nobody");
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    const email = screen.getByLabelText("Email");
    expect(email).toBeInvalid();
    expect(email).toHaveAccessibleDescription(/Enter an email address/);
    expect(email).toHaveFocus();
    await user.clear(email);
    await user.type(email, "dana@acme.example");
    await user.click(screen.getByRole("button", { name: "Send a new link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This server cannot send email, so it cannot send links.");
  });

  it("offers to try again when the check itself fails, and does not call it expired", async () => {
    let up = false;
    stubVerify(() => (up ? { detail: "ok" } : refused(500, "internal server error")));
    renderApp(LINK);
    const user = userEvent.setup();
    expect(await screen.findByRole("heading", { name: "We could not check the link" })).toBeInTheDocument();
    expect(screen.queryByText("This link has expired")).not.toBeInTheDocument();
    up = true;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "You are all set" })).toBeInTheDocument();
  });
});
