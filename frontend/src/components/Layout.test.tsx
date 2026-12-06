import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { ROLES } from "../lib/roles";
import { authRoutes, refused, renderApp, run, service, setCsrfCookie, stubApi } from "../test/helpers";

const services = { "/api/services$": () => [service("petclinic", [run()])] };

describe("the header, by role", () => {
  it.each(ROLES)("shows a %s the logo, Services, and who they are", async (role) => {
    stubApi({ ...authRoutes(role), ...services });
    renderApp("/");
    await screen.findByRole("link", { name: "petclinic" });
    const nav = screen.getByRole("navigation", { name: "Main" });
    // Members and the Audit log are for an Admin and the Owner.
    const members = role === "admin" || role === "owner";
    expect(within(nav).getAllByRole("link").map((link) => link.textContent)).toEqual(
      members ? ["Services", "Members", "Audit log"] : ["Services"],
    );
    expect(within(nav).getByRole("link", { name: "Services" })).toHaveAttribute("aria-current", "page");
    expect(screen.getByRole("link", { name: "Hermetic home" })).toHaveTextContent("hermetic");
    const who = screen.getByRole("button", { name: "Account menu for Dana Reyes" });
    expect(who).toHaveTextContent("Dana Reyes");
    expect(who).toHaveTextContent("Acme Payments");
    expect(who).toHaveTextContent({ viewer: "Viewer", developer: "Developer", admin: "Admin", owner: "Owner" }[role]);
    expect(screen.queryByRole("region", { name: "Setup mode" })).not.toBeInTheDocument();
  });

  it("keeps Services marked while the person is inside a service", async () => {
    stubApi({ ...authRoutes("viewer"), "/api/services/petclinic/runs$": () => [run()] });
    renderApp("/services/petclinic");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Services" })).toHaveAttribute("aria-current", "page");
  });

  it("opens the account menu with name, email, workspace and role, and closes it with Escape", async () => {
    stubApi({ ...authRoutes("admin"), ...services });
    renderApp("/");
    const user = userEvent.setup();
    const who = await screen.findByRole("button", { name: /Account menu/ });
    expect(who).toHaveAttribute("aria-expanded", "false");
    await user.click(who);
    expect(who).toHaveAttribute("aria-expanded", "true");
    const menu = document.getElementById("account-panel") as HTMLElement;
    expect(menu).toHaveTextContent("dana@acme.example");
    expect(within(menu).getByText("Acme Payments")).toBeInTheDocument();
    expect(within(menu).getByText("Admin")).toBeInTheDocument();
    expect(within(menu).getByRole("button", { name: "Sign out" })).toBeInTheDocument();
    expect(within(menu).getByRole("link", { name: "Account" })).toHaveAttribute("href", "/account");
    await user.keyboard("{Escape}");
    expect(document.getElementById("account-panel")).toBeNull();
    expect(who).toHaveFocus();
    await user.click(who);
    await user.click(document.body);
    expect(document.getElementById("account-panel")).toBeNull();
  });

  it("falls back to the email when the person has no name", async () => {
    stubApi({ ...authRoutes("viewer"), "/api/auth/session$": () => ({ user: { id: 1, email: "kim.lee@acme.example", name: null }, workspace: { id: 1, name: "W" }, role: "viewer" }), ...services });
    renderApp("/");
    const who = await screen.findByRole("button", { name: "Account menu for kim.lee@acme.example" });
    expect(who).toHaveTextContent("KL");
  });

  it("signs out with the CSRF header, then shows the sign-in page", async () => {
    setCsrfCookie("tok");
    let open = true;
    const sent = stubApi({
      ...authRoutes("owner"),
      "/api/auth/status$": () => ({ accounts: true, setup: false, registration_open: false, email: true, signed_in: open }),
      ...services,
      "/api/auth/sign-out$": () => {
        open = false; // the server ended the session: it says so from now on
        return { detail: "signed out" };
      },
    });
    renderApp("/");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /Account menu/ }));
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("heading", { name: "Welcome back" })).toBeInTheDocument();
    const out = sent.sent.find((request) => request.path === "/api/auth/sign-out");
    expect(out).toMatchObject({ method: "POST", headers: { "x-csrf-token": "tok" } });
  });

  it("stays signed in and says so when the server cannot end the session", async () => {
    setCsrfCookie("tok");
    stubApi({
      ...authRoutes("owner"),
      ...services,
      "/api/auth/sign-out$": () => refused(500, "internal server error"),
    });
    renderApp("/");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: /Account menu/ }));
    await user.click(screen.getByRole("button", { name: "Sign out" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not sign out. You are still signed in");
    expect(screen.queryByRole("heading", { name: "Welcome back" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Account menu/ })).toBeInTheDocument();
  });
});

describe("setup mode", () => {
  it("shows the banner with a link to Register, and the dashboard stays open", async () => {
    stubApi({ ...authRoutes("setup"), ...services });
    renderApp("/");
    expect(await screen.findByRole("link", { name: "petclinic" })).toBeInTheDocument();
    const banner = screen.getByRole("region", { name: "Setup mode" });
    expect(banner).toHaveTextContent("Anyone can see and record until the Owner registers");
    expect(within(banner).getByRole("link", { name: "Register" })).toHaveAttribute("href", "/register");
    expect(screen.queryByRole("button", { name: /Account menu/ })).not.toBeInTheDocument();
    expect(screen.getByRole("navigation", { name: "Main" })).toBeInTheDocument();
  });

  it("does not send reads anywhere when one is refused, and signs nobody out", async () => {
    stubApi({ ...authRoutes("setup"), "/api/services$": () => refused(401, "sign in required") });
    renderApp("/");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load");
    expect(screen.getByRole("region", { name: "Setup mode" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Welcome back" })).not.toBeInTheDocument();
  });
});

describe("a server without accounts", () => {
  it("is open as it always was: no banner, no account menu", async () => {
    stubApi({ ...authRoutes("no-accounts"), ...services });
    renderApp("/");
    expect(await screen.findByRole("link", { name: "petclinic" })).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Setup mode" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Account menu/ })).not.toBeInTheDocument();
  });

  it("is open when the status route does not exist (an older server)", async () => {
    stubApi(services);
    renderApp("/");
    expect(await screen.findByRole("link", { name: "petclinic" })).toBeInTheDocument();
  });
});

describe("the page frame", () => {
  it("says so when the server cannot be asked who is signed in, and asks again on request", async () => {
    let up = false;
    stubApi({
      "/api/auth/status$": () => (up ? { accounts: false, setup: false, registration_open: false, email: false, signed_in: false } : refused(500, "internal server error")),
      ...services,
    });
    renderApp("/");
    const user = userEvent.setup();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load your session");
    up = true;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByRole("link", { name: "petclinic" })).toBeInTheDocument());
  });

  it("answers an address that is no page without asking who is signed in", async () => {
    stubApi({ ...authRoutes("signed-out") });
    renderApp("/nowhere");
    expect(screen.getByText("This page does not exist.")).toBeInTheDocument();
  });
});
