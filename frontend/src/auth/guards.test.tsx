import { QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";
import { makeQueryClient } from "../App";
import { api } from "../api/client";
import { Layout } from "../components/Layout";
import { ROLES, type Role } from "../lib/roles";
import { authRoutes, refused, run, service, stubApi } from "../test/helpers";
import { RequireRole, RequireSession } from "./guards";
import { SessionProvider } from "./session";

// Two pages the next phase will add, to prove the mechanism now: one for admins, one for the Owner.
vi.mock("../lib/nav", async (original) => {
  const real = await original<typeof import("../lib/nav")>();
  return {
    ...real,
    NAV_ITEMS: [
      ...real.NAV_ITEMS,
      { to: "/members", label: "Members", least: "admin" },
      { to: "/billing", label: "Billing", least: "owner" },
    ],
  };
});

function Where() {
  const location = useLocation();
  return <p data-testid="where">{`${location.pathname}|${JSON.stringify(location.state)}`}</p>;
}

function renderTree(path: string) {
  const client = makeQueryClient();
  client.setDefaultOptions({ queries: { retry: false, staleTime: 0 } });
  return render(
    <MemoryRouter initialEntries={[path]}>
      <QueryClientProvider client={client}>
        <SessionProvider>
          <Routes>
            <Route path="sign-in" element={<Where />} />
            <Route element={<Layout />}>
              <Route element={<RequireSession />}>
                <Route index element={<p>Services page</p>} />
                <Route element={<RequireRole least="admin" />}>
                  <Route path="members" element={<p>Members page</p>} />
                </Route>
                <Route element={<RequireRole least="owner" />}>
                  <Route path="billing" element={<p>Billing page</p>} />
                </Route>
              </Route>
            </Route>
          </Routes>
        </SessionProvider>
      </QueryClientProvider>
    </MemoryRouter>,
  );
}

const MEMBERS: Role[] = ["admin", "owner"];
const BILLING: Role[] = ["owner"];

describe("a link a role cannot use is absent, not greyed out", () => {
  it.each(ROLES)("in the header of a %s", async (role) => {
    stubApi(authRoutes(role));
    renderTree("/");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    const links = within(nav).getAllByRole("link").map((link) => link.textContent);
    expect(links).toEqual(["Services", ...(MEMBERS.includes(role) ? ["Members"] : []), ...(BILLING.includes(role) ? ["Billing"] : [])]);
    // Absent means absent: no disabled link, no hidden one.
    expect(within(nav).queryAllByRole("link", { hidden: true })).toHaveLength(links.length);
  });

  it("marks the current page", async () => {
    stubApi(authRoutes("owner"));
    renderTree("/members");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Members" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: "Services" })).not.toHaveAttribute("aria-current");
  });
});

describe("a direct visit to a page the role cannot use", () => {
  it.each([
    ["viewer", "members"],
    ["developer", "members"],
    ["admin", "billing"],
  ] as const)("shows a %s the 403 page for /%s", async (role, page) => {
    stubApi(authRoutes(role));
    renderTree(`/${page}`);
    const alert = await screen.findByRole("alert");
    const heading = within(alert).getByRole("heading", { level: 1 });
    expect(heading).toHaveTextContent("403");
    expect(heading).toHaveFocus();
    expect(alert).toHaveTextContent(page === "members" ? "needs the Admin role or higher" : "needs the Owner role or higher");
    expect(within(alert).getByRole("link", { name: "Back to Services" })).toHaveAttribute("href", "/");
    expect(screen.queryByText("Members page")).not.toBeInTheDocument();
    expect(screen.queryByText("Billing page")).not.toBeInTheDocument();
  });

  it.each([
    ["admin", "members", "Members page"],
    ["owner", "members", "Members page"],
    ["owner", "billing", "Billing page"],
  ] as const)("lets a %s into /%s", async (role, page, text) => {
    stubApi(authRoutes(role));
    renderTree(`/${page}`);
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it("shows nobody a role page in setup mode, where no one has a role", async () => {
    stubApi(authRoutes("setup"));
    renderTree("/members");
    expect(await screen.findByRole("heading", { level: 1, name: /403/ })).toBeInTheDocument();
  });
});

describe("signed out", () => {
  it("goes to sign-in once, remembering where it was going", async () => {
    const calls = stubApi(authRoutes("signed-out"));
    renderTree("/members?x=1");
    const where = await screen.findByTestId("where");
    expect(where).toHaveTextContent('/sign-in|{"from":"/members?x=1","ended":false}');
    expect(calls.filter((path) => path === "/api/auth/status")).toHaveLength(1);
    expect(calls).not.toContain("/api/auth/session");
  });
});

describe("a session the server ends", () => {
  it.each(["owner", "viewer"] as const)("sends a signed-in %s to sign-in once when a read is answered 401", async (role) => {
    const calls = stubApi({ ...authRoutes(role), "/api/services$": () => refused(401, "sign in required") });
    renderTree("/");
    await screen.findByText("Services page");
    // The tree has no services page: ask through the shared client, as any page would.
    await expect(api.services()).rejects.toMatchObject({ status: 401 });
    expect(await screen.findByTestId("where")).toHaveTextContent('"ended":true');
    // A second 401 (another request in flight) neither redirects again nor asks the server again.
    await expect(api.services()).rejects.toMatchObject({ status: 401 });
    await waitFor(() => expect(screen.getByTestId("where")).toBeInTheDocument());
    expect(calls.filter((path) => path === "/api/auth/status")).toHaveLength(1);
  });

  it("does nothing for a 401 when nobody looked signed in (setup mode)", async () => {
    stubApi({ ...authRoutes("setup"), "/api/services$": () => refused(401, "sign in required") });
    renderTree("/");
    await screen.findByText("Services page");
    await expect(api.services()).rejects.toMatchObject({ status: 401 });
    expect(screen.getByText("Services page")).toBeInTheDocument();
    expect(screen.queryByTestId("where")).not.toBeInTheDocument();
  });

  it("is also what a refused session read means", async () => {
    stubApi({
      "/api/auth/status$": () => ({ accounts: true, setup: false, registration_open: false, email: true, signed_in: true }),
      "/api/auth/session$": () => refused(401, "sign in required"),
      "/api/services$": () => [service("petclinic", [run()])],
    });
    renderTree("/");
    expect(await screen.findByTestId("where")).toHaveTextContent('"ended":true');
  });
});
