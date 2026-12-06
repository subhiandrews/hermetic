import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it } from "vitest";
import { App, makeQueryClient } from "../App";
import { authRoutes, refused, renderApp, setCsrfCookie, stubApi } from "../test/helpers";
import { Where } from "../test/where";

const NEW_PASSWORD = "another long passphrase";

function stubReset(request: () => unknown = () => ({ detail: "if that address can use it, a link was sent" }), confirm: () => unknown = () => ({ detail: "password changed" })) {
  setCsrfCookie("tok");
  return stubApi({
    ...authRoutes("signed-out"),
    "/api/auth/password-reset$": request,
    "/api/auth/password-reset/confirm$": confirm,
  });
}

describe("Reset password: asking for a link", () => {
  it("is a form with a labelled email field, and a note on how long links last", async () => {
    stubReset();
    renderApp("/reset-password");
    expect(await screen.findByRole("heading", { level: 1, name: "Reset your password" })).toBeInTheDocument();
    expect(screen.getByLabelText("Email")).toHaveAttribute("autocomplete", "email");
    expect(screen.getByText(/Reset links last 1 hour and work once/)).toBeInTheDocument();
    expect(screen.getAllByRole("link", { name: /sign in/i }).every((link) => link.getAttribute("href") === "/sign-in")).toBe(true);
  });

  it("checks the address, then gives the same reply whatever it was", async () => {
    const calls = stubReset();
    renderApp("/reset-password");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Send reset link" }));
    const email = screen.getByLabelText("Email");
    expect(email).toBeInvalid();
    expect(email).toHaveFocus();
    await user.type(email, "ghost@nowhere.example");
    await user.click(screen.getByRole("button", { name: "Send reset link" }));
    const heading = await screen.findByRole("heading", { level: 1, name: "Check your email" });
    expect(heading).toHaveFocus();
    expect(screen.getByText(/If an account exists for that address/)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to sign in" })).toHaveAttribute("href", "/sign-in");
    expect(calls.sent.find((request) => request.path === "/api/auth/password-reset")).toMatchObject({
      method: "POST",
      headers: { "x-csrf-token": "tok" },
      body: { email: "ghost@nowhere.example" },
    });
  });

  it.each([
    ["throttled", () => refused(429, "too many attempts: wait before trying again", { "Retry-After": "75" }), /Try again in 2 minutes/],
    ["mail not set up", () => refused(503, "this server cannot send email: use --smtp-host", "no_mail"), /This server cannot send email/],
  ])("explains a refusal: %s", async (_name, answer, words) => {
    stubReset(answer);
    renderApp("/reset-password");
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("Email"), "dana@acme.example");
    await user.click(screen.getByRole("button", { name: "Send reset link" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
  });
});

describe("Reset password: choosing a new one from the link", () => {
  const LINK = "/reset-password#token=tok-123";

  it("asks only for a new password, with the right autocomplete, and takes the token out of the address bar", async () => {
    stubReset();
    let hash = "unset";
    render(
      <MemoryRouter initialEntries={[LINK]}>
        <App client={makeQueryClient()} />
        <Where onChange={(location) => (hash = location.hash)} />
      </MemoryRouter>,
    );
    expect(await screen.findByRole("heading", { level: 1, name: "Choose a new password" })).toBeInTheDocument();
    const password = screen.getByLabelText("New password");
    expect(password).toHaveAttribute("autocomplete", "new-password");
    expect(password).toHaveAttribute("type", "password");
    expect(hash).toBe("");
  });

  it("refuses a short password next to the field before asking the server", async () => {
    const calls = stubReset();
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), "too short");
    await user.click(screen.getByRole("button", { name: "Change password" }));
    const password = screen.getByLabelText("New password");
    expect(password).toBeInvalid();
    expect(password).toHaveAccessibleDescription(/at least 12 characters/i);
    expect(password).toHaveFocus();
    expect(calls.sent.map((request) => request.path)).not.toContain("/api/auth/password-reset/confirm");
  });

  it("sets the password with the token in the body only, then sends the person to sign in with a notice", async () => {
    const calls = stubReset();
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), NEW_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByRole("heading", { level: 1, name: "Welcome back" })).toBeInTheDocument();
    expect(screen.getByText("Your password was changed. Sign in with the new one.")).toBeInTheDocument();
    expect(calls.sent.find((request) => request.path === "/api/auth/password-reset/confirm")).toMatchObject({
      method: "POST",
      headers: { "x-csrf-token": "tok" },
      body: { token: "tok-123", password: NEW_PASSWORD },
    });
    for (const path of calls) expect(path).not.toMatch(/tok-123|passphrase/);
  });

  it("says an expired or used link no longer works, and asks for a new one", async () => {
    stubReset(undefined, () => refused(400, "this link is not valid, has expired or was already used: ask for a new one", "bad_link"));
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), NEW_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    const heading = await screen.findByRole("heading", { level: 1, name: "This link has expired" });
    expect(heading).toHaveFocus();
    await user.click(screen.getByRole("button", { name: "Ask for a new link" }));
    expect(screen.getByRole("heading", { level: 1, name: "Reset your password" })).toBeInTheDocument();
  });

  it("maps a 422 on the password to the field, and explains other failures", async () => {
    let answer: () => unknown = () => refused(422, [{ loc: ["password"], msg: "bad" }]);
    stubReset(undefined, () => answer());
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), NEW_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    const password = screen.getByLabelText("New password");
    await screen.findByText(/characters, without control characters/);
    expect(password).toBeInvalid();
    expect(password).toHaveFocus();
    answer = () => refused(429, "too many attempts", { "Retry-After": "10" });
    await user.type(password, NEW_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Try again in 10 seconds");
  });

  it("keeps what was typed when the failure is not about the password itself", async () => {
    stubReset(undefined, () => refused(429, "too many attempts", { "Retry-After": "10" }));
    renderApp(LINK);
    const user = userEvent.setup();
    await user.type(await screen.findByLabelText("New password"), NEW_PASSWORD);
    await user.click(screen.getByRole("button", { name: "Change password" }));
    await screen.findByRole("alert");
    expect(screen.getByLabelText("New password")).toHaveValue(NEW_PASSWORD);
  });
});
