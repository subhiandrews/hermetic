import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it } from "vitest";
import type { Invitation, Member } from "../api/types";
import type { Role } from "../lib/roles";
import { authRoutes, me, refused, renderApp, setCsrfCookie, stubApi, type Sent } from "../test/helpers";

const NOW = Date.now();
const iso = (offsetMs: number) => new Date(NOW + offsetMs).toISOString();
const DAY = 86_400_000;

function member(user_id: number, email: string, name: string | null, role: Role, last: number | null = -3_600_000): Member {
  return { user_id, email, name, role, status: "active", joined_at: iso(-30 * DAY), last_active_at: last === null ? null : iso(last) };
}

function invitation(id: number, email: string, role: Invitation["role"], expiresIn = 5 * DAY): Invitation {
  return {
    id,
    email,
    role,
    status: expiresIn <= 0 ? "expired" : "invited",
    invited_by: 2,
    created_at: iso(-2 * DAY),
    expires_at: iso(expiresIn),
  };
}

/** The workspace as `role` (user 7, Dana Reyes) sees it. */
function team(role: Role): Member[] {
  const dana = member(7, "dana@acme.example", "Dana Reyes", role, 0);
  const others = [
    member(2, "priya@acme.example", "Priya Nair", "admin"),
    member(3, "marco@acme.example", "Marco Silva", "developer", -DAY),
    member(4, "lena@acme.example", "Lena Park", "viewer", null),
  ];
  return role === "owner" ? [dana, ...others] : [member(1, "olga@acme.example", "Olga Ortiz", "owner"), dana, ...others];
}

interface World {
  people: Member[];
  invitations: Invitation[];
  /** The caller's role as the server knows it now; a change of it shows in the next session read. */
  role: Role;
}

function stubMembers(role: Role, handlers: Record<string, (init: RequestInit | undefined, url: URL) => unknown> = {}) {
  setCsrfCookie("tok");
  const world: World = { people: team(role), invitations: [invitation(11, "jo@acme.example", "viewer"), invitation(12, "old@acme.example", "developer", -DAY)], role };
  const calls = stubApi({
    ...authRoutes(role),
    "/api/auth/session$": () => me(world.role),
    "/api/members": (url, init) => {
      const method = init?.method ?? "GET";
      const key = `${method} ${url.pathname}`;
      const handler = handlers[key];
      if (handler) return handler(init, url);
      if (method === "GET") return { members: world.people, invitations: world.invitations };
      return { detail: "ok" };
    },
    "/api/invitations": (url, init) => {
      const key = `${init?.method ?? "GET"} ${url.pathname}`;
      const handler = handlers[key];
      return handler ? handler(init, url) : { invitations: [] };
    },
  });
  return { world, calls };
}

const sentTo = (calls: { sent: Sent[] }, method: string, path: string) => calls.sent.filter((request) => request.method === method && request.path === path);

afterEach(() => setCsrfCookie(null));

describe("Members: who may see it", () => {
  it.each(["viewer", "developer"] as const)("gives a %s no nav entry and, on a direct visit, the 403 page without asking for anyone", async (role) => {
    const { calls } = stubMembers(role);
    renderApp("/members");
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByRole("heading", { level: 1 })).toHaveTextContent("403");
    expect(alert).toHaveTextContent("needs the Admin role or higher");
    expect(screen.queryByRole("link", { name: "Members" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Members" })).not.toBeInTheDocument();
    expect(calls.some((path) => path.startsWith("/api/members"))).toBe(false);
  });

  it.each(["admin", "owner"] as const)("gives an %s the nav entry, marked while on the page", async (role) => {
    stubMembers(role);
    renderApp("/members");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Members" })).toHaveAttribute("aria-current", "page");
    expect(await screen.findByRole("heading", { level: 1, name: "Members" })).toBeInTheDocument();
  });

  it("keeps everyone out in setup mode, where nobody has a role", async () => {
    stubApi(authRoutes("setup"));
    renderApp("/members");
    expect(await screen.findByRole("alert")).toHaveTextContent("403");
  });
});

describe("Members: the page", () => {
  it("lists people with role, status and last activity, and the invitations with who invited them", async () => {
    stubMembers("admin");
    renderApp("/members");
    const table = await screen.findByRole("table", { name: "Members" });
    expect(screen.getByText("5 people and 2 pending invitations in Acme Payments.")).toBeInTheDocument();
    const marco = within(table).getByRole("row", { name: /Marco Silva/ });
    expect(within(marco).getByText("marco@acme.example")).toBeInTheDocument();
    expect(within(marco).getByText("Active")).toBeInTheDocument();
    expect(within(marco).getByText("Yesterday")).toBeInTheDocument();
    expect(within(marco).getByRole("button", { name: "Role of Marco Silva: Developer" })).toBeInTheDocument();
    expect(within(within(table).getByRole("row", { name: /Lena Park/ })).getByText("Not yet")).toBeInTheDocument();
    expect(within(table).getByText("Dana Reyes (you)")).toBeInTheDocument();

    const pending = screen.getByRole("table", { name: "Pending invitations" });
    const jo = within(pending).getByRole("row", { name: /jo@acme.example/ });
    expect(within(jo).getByText("Invited")).toBeInTheDocument();
    expect(within(jo).getByText("in 4 days")).toBeInTheDocument();
    expect(within(jo).getByText("Priya Nair")).toBeInTheDocument();
    const old = within(pending).getByRole("row", { name: /old@acme.example/ });
    expect(within(old).getByText("Expired")).toBeInTheDocument();
    expect(within(old).getByRole("button", { name: "Resend the invitation to old@acme.example" })).toBeInTheDocument();
    expect(within(old).getByRole("button", { name: "Revoke the invitation to old@acme.example" })).toBeInTheDocument();
  });

  it("says so when nothing is pending", async () => {
    const { world } = stubMembers("admin");
    world.invitations = [];
    renderApp("/members");
    expect(await screen.findByText(/No pending invitations/)).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Pending invitations" })).not.toBeInTheDocument();
  });

  it("offers an Admin no way to touch the Owner or themselves out of the workspace, and no Transfer", async () => {
    stubMembers("admin");
    renderApp("/members");
    const table = await screen.findByRole("table", { name: "Members" });
    const owner = within(table).getByRole("row", { name: /Olga Ortiz/ });
    const role = within(owner).getByRole("button", { name: "Role of Olga Ortiz: Owner" });
    expect(role).toBeDisabled();
    expect(role).toHaveAccessibleDescription("The Owner's role cannot be changed. Transfer ownership first.");
    expect(within(owner).queryByRole("button", { name: /Remove/ })).not.toBeInTheDocument();
    const dana = within(table).getByRole("row", { name: /Dana Reyes/ });
    expect(within(dana).queryByRole("button", { name: /Remove/ })).not.toBeInTheDocument();
    expect(within(dana).getByRole("button", { name: "Role of Dana Reyes (you): Admin" })).toBeEnabled();
    expect(within(table).getAllByRole("button", { name: /^Remove / })).toHaveLength(3);
    expect(screen.queryByRole("button", { name: "Transfer ownership" })).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Invite people" })).toBeInTheDocument();
  });

  it("shows the Owner their own role disabled with the reason, and the Transfer button", async () => {
    stubMembers("owner");
    renderApp("/members");
    const table = await screen.findByRole("table", { name: "Members" });
    const dana = within(table).getByRole("row", { name: /Dana Reyes/ });
    const role = within(dana).getByRole("button", { name: "Role of Dana Reyes (you): Owner" });
    expect(role).toBeDisabled();
    expect(role).toHaveAccessibleDescription("Your role cannot be changed here. Transfer ownership first.");
    expect(screen.getByRole("button", { name: "Transfer ownership" })).toBeInTheDocument();
  });

  it("explains a failed load and tries again", async () => {
    let fail = true;
    stubMembers("admin", {
      "GET /api/members": () => (fail ? refused(500, "boom") : { members: team("admin"), invitations: [] }),
    });
    renderApp("/members");
    const user = userEvent.setup();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the members.");
    fail = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table", { name: "Members" })).toBeInTheDocument();
  });
});

describe("Members: the role menu and the change dialog", () => {
  it.each(["admin", "owner"] as const)("offers an %s Admin, Developer and Viewer, never Owner", async (role) => {
    stubMembers(role);
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    const list = screen.getByRole("listbox", { name: "Role for Marco Silva" });
    expect(within(list).getAllByRole("option")).toHaveLength(3);
    expect(within(list).getByRole("option", { name: /^Admin/ })).toBeInTheDocument();
    expect(within(list).getByRole("option", { name: /^Developer/ })).toHaveAttribute("aria-selected", "true");
    expect(within(list).getByRole("option", { name: /^Viewer/ })).toBeInTheDocument();
    expect(within(list).queryByRole("option", { name: /Owner/ })).not.toBeInTheDocument();
    expect(within(list).getByText("Owner is changed only by transferring ownership.")).toBeInTheDocument();
  });

  it("moves through the options with the arrow keys and closes with Escape, back on the button", async () => {
    stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Role of Marco Silva: Developer" });
    await user.click(button);
    expect(button).toHaveAttribute("aria-expanded", "true");
    expect(screen.getByRole("option", { name: /^Developer/ })).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("option", { name: /^Viewer/ })).toHaveFocus();
    await user.keyboard("{ArrowDown}");
    expect(screen.getByRole("option", { name: /^Admin/ })).toHaveFocus();
    await user.keyboard("{ArrowUp}");
    expect(screen.getByRole("option", { name: /^Viewer/ })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("listbox")).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(button).toHaveAttribute("aria-expanded", "false");
  });

  it("does nothing when the current role is chosen again", async () => {
    stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Developer/ }));
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("asks first, with Cancel focused, naming the person and both roles; Escape closes and focus goes back", async () => {
    const { calls } = stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Role of Marco Silva: Developer" });
    await user.click(button);
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    const dialog = screen.getByRole("alertdialog", { name: "Change Marco Silva from Developer to Viewer?" });
    expect(dialog).toHaveAttribute("aria-modal", "true");
    expect(dialog).toHaveAccessibleDescription(/can no longer record runs/);
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.keyboard("{Enter}"); // Enter on the focused Cancel closes; it cannot confirm
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(sentTo(calls, "PATCH", "/api/members/3")).toHaveLength(0);

    await user.click(button);
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(sentTo(calls, "PATCH", "/api/members/3")).toHaveLength(0);
  });

  it("still closes on Escape and traps Tab after focus has been lost to the page", async () => {
    stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    const dialog = screen.getByRole("alertdialog");
    (document.activeElement as HTMLElement).blur();
    expect(document.body).toHaveFocus();
    await user.keyboard("{Tab}");
    expect(dialog).toContainElement(document.activeElement as HTMLElement);
    (document.activeElement as HTMLElement).blur();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("keeps Tab inside the dialog", async () => {
    stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    const dialog = screen.getByRole("alertdialog");
    const cancel = within(dialog).getByRole("button", { name: "Cancel" });
    const confirm = within(dialog).getByRole("button", { name: "Change to Viewer" });
    expect(cancel).toHaveFocus();
    await user.tab();
    expect(confirm).toHaveFocus();
    await user.tab();
    expect(cancel).toHaveFocus();
    await user.tab({ shift: true });
    expect(confirm).toHaveFocus();
  });

  it("changes the role with the CSRF header, says so, and reads the list again", async () => {
    const { world, calls } = stubMembers("admin", {
      "PATCH /api/members/3": () => {
        world.people = world.people.map((person) => (person.user_id === 3 ? { ...person, role: "viewer" } : person));
        return world.people.find((person) => person.user_id === 3);
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    await user.click(screen.getByRole("button", { name: "Change to Viewer" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Marco Silva is now a Viewer.");
    expect(sentTo(calls, "PATCH", "/api/members/3")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" }, body: { role: "viewer" } });
    expect(await screen.findByRole("button", { name: "Role of Marco Silva: Viewer" })).toBeInTheDocument();
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
  });

  it("refreshes the session when the person changes their own role, and then shows the 403 page", async () => {
    const { world, calls } = stubMembers("admin", {
      "PATCH /api/members/7": () => {
        world.role = "developer";
        return member(7, "dana@acme.example", "Dana Reyes", "developer");
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Dana Reyes (you): Admin" }));
    await user.click(screen.getByRole("option", { name: /^Developer/ }));
    const dialog = screen.getByRole("alertdialog", { name: "Change yourself from Admin to Developer?" });
    expect(dialog).toHaveAccessibleDescription(/may lose access to this page/);
    const before = calls.filter((path) => path === "/api/auth/session").length;
    await user.click(within(dialog).getByRole("button", { name: "Change to Developer" }));
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("403");
    expect(calls.filter((path) => path === "/api/auth/session").length).toBeGreaterThan(before);
    expect(screen.queryByRole("link", { name: "Members" })).not.toBeInTheDocument();
  });

  it("shows a refused change with its reason, in our words, and changes nothing", async () => {
    stubMembers("admin", {
      "PATCH /api/members/3": () => refused(403, "the Owner cannot be changed or removed: transfer ownership first", "owner_protected"),
    });
    renderApp("/members");
    const user = userEvent.setup();
    const button = await screen.findByRole("button", { name: "Role of Marco Silva: Developer" });
    await user.click(button);
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    await user.click(screen.getByRole("button", { name: "Change to Viewer" }));
    const refusal = await screen.findByRole("alertdialog", { name: "That change is not allowed" });
    expect(refusal).toHaveTextContent("The Owner cannot be changed or removed. Transfer ownership first, then try again.");
    expect(refusal).not.toHaveTextContent("the Owner cannot be changed or removed:");
    const ok = within(refusal).getByRole("button", { name: "OK" });
    expect(ok).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(button).toHaveFocus();
    expect(screen.queryByText(/is now a/)).not.toBeInTheDocument();
  });

  it.each([
    [404, "there is no such member", "no longer in the workspace"],
    [403, "only an Admin or the Owner can do this", "Your role no longer allows this"],
    [409, "something the rules say", "The workspace rules do not allow this change"],
  ])("explains a %s refusal without quoting the server", async (status, detail, words) => {
    stubMembers("admin", { "PATCH /api/members/3": () => refused(status, detail) });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Admin/ }));
    await user.click(screen.getByRole("button", { name: "Change to Admin" }));
    const refusal = await screen.findByRole("alertdialog", { name: "That change is not allowed" });
    expect(refusal).toHaveTextContent(words);
    expect(refusal).not.toHaveTextContent(detail);
  });

  it("keeps the dialog open for a throttle, so the person can try again", async () => {
    stubMembers("admin", {
      "PATCH /api/members/3": () => {
        (document.activeElement as HTMLElement).blur(); // a browser drops focus from a button that disables itself
        return refused(429, "too many attempts", { "Retry-After": "30" });
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Role of Marco Silva: Developer" }));
    await user.click(screen.getByRole("option", { name: /^Viewer/ }));
    await user.click(screen.getByRole("button", { name: "Change to Viewer" }));
    const dialog = await screen.findByRole("alertdialog", { name: /Change Marco Silva/ });
    expect(await within(dialog).findByRole("alert")).toHaveTextContent("Too many requests. Try again in 30 seconds.");
    expect(within(dialog).getByRole("button", { name: "Change to Viewer" })).toBeEnabled();
    expect(dialog).toContainElement(document.activeElement as HTMLElement); // focus came back after the busy confirm button
  });
});

describe("Members: remove a person", () => {
  it("needs their email typed: Cancel has focus, the button is off, Enter removes nobody", async () => {
    const { calls } = stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    const open = await screen.findByRole("button", { name: "Remove Lena Park" });
    await user.click(open);
    const dialog = screen.getByRole("alertdialog", { name: "Remove Lena Park?" });
    expect(dialog).toHaveAccessibleDescription("They lose access to this workspace immediately.");
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    const remove = within(dialog).getByRole("button", { name: "Remove Lena Park" });
    expect(remove).toBeDisabled();
    const field = within(dialog).getByLabelText(/Type their email to confirm/);
    await user.type(field, "lena@acme.exampl{Enter}");
    expect(remove).toBeDisabled();
    expect(sentTo(calls, "DELETE", "/api/members/4")).toHaveLength(0);
    await user.type(field, "x");
    expect(remove).toBeDisabled(); // a near miss is not the address
    await user.clear(field);
    await user.type(field, "  LENA@acme.example ");
    expect(remove).toBeEnabled();
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("alertdialog")).not.toBeInTheDocument();
    expect(open).toHaveFocus();
    expect(sentTo(calls, "DELETE", "/api/members/4")).toHaveLength(0);
  });

  it("removes once the address matches, then puts focus on the page heading because the row is gone", async () => {
    const { world, calls } = stubMembers("admin", {
      "DELETE /api/members/4": () => {
        world.people = world.people.filter((person) => person.user_id !== 4);
        return { detail: "member removed: they are signed out everywhere" };
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Remove Lena Park" }));
    await user.type(screen.getByLabelText(/Type their email to confirm/), "lena@acme.example");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Remove Lena Park" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Lena Park was removed. They are signed out everywhere.");
    expect(sentTo(calls, "DELETE", "/api/members/4")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" } });
    await waitFor(() => expect(screen.queryByRole("row", { name: /Lena Park/ })).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("heading", { level: 1, name: "Members" })).toHaveFocus());
  });

  it("shows a refusal for a person the rules protect", async () => {
    stubMembers("admin", { "DELETE /api/members/4": () => refused(403, "the Owner cannot be changed or removed: transfer ownership first", "owner_protected") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Remove Lena Park" }));
    await user.type(screen.getByLabelText(/Type their email to confirm/), "lena@acme.example");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Remove Lena Park" }));
    expect(await screen.findByRole("alertdialog", { name: "That change is not allowed" })).toHaveTextContent("The Owner cannot be changed or removed.");
  });

  it("names a person by their address when they gave no name", async () => {
    const { world } = stubMembers("admin");
    world.people = [...world.people, member(9, "nameless@acme.example", null, "viewer")];
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Remove nameless@acme.example" }));
    expect(screen.getByRole("alertdialog", { name: "Remove nameless@acme.example?" })).toBeInTheDocument();
  });
});

describe("Members: invitations", () => {
  it("revokes only after a confirmation with Cancel focused", async () => {
    const { world, calls } = stubMembers("admin", {
      "DELETE /api/invitations/11": () => {
        world.invitations = world.invitations.filter((item) => item.id !== 11);
        return { detail: "invitation revoked: its link no longer works" };
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    const open = await screen.findByRole("button", { name: "Revoke the invitation to jo@acme.example" });
    await user.click(open);
    const dialog = screen.getByRole("alertdialog", { name: "Revoke the invitation to jo@acme.example?" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    await user.keyboard("{Escape}");
    expect(open).toHaveFocus();
    expect(sentTo(calls, "DELETE", "/api/invitations/11")).toHaveLength(0);

    await user.click(open);
    await user.click(screen.getByRole("button", { name: "Revoke invitation" }));
    expect(await screen.findByRole("status")).toHaveTextContent("The invitation to jo@acme.example was revoked.");
    expect(sentTo(calls, "DELETE", "/api/invitations/11")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" } });
    await waitFor(() => expect(screen.queryByRole("row", { name: /jo@acme.example/ })).not.toBeInTheDocument());
    await waitFor(() => expect(screen.getByRole("heading", { level: 1, name: "Members" })).toHaveFocus());
  });

  it("shows a refusal when the invitation is already gone", async () => {
    stubMembers("admin", { "DELETE /api/invitations/11": () => refused(404, "there is no open invitation with that id") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Revoke the invitation to jo@acme.example" }));
    await user.click(screen.getByRole("button", { name: "Revoke invitation" }));
    expect(await screen.findByRole("alertdialog", { name: "That change is not allowed" })).toHaveTextContent("no longer in the workspace");
  });

  it("resends with one click (nothing destructive) and says the earlier link stopped working", async () => {
    const { calls } = stubMembers("admin", { "POST /api/invitations/11/resend": () => invitation(11, "jo@acme.example", "viewer") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Resend the invitation to jo@acme.example" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Invitation sent again to jo@acme.example. The earlier link no longer works.");
    expect(sentTo(calls, "POST", "/api/invitations/11/resend")[0]).toMatchObject({ headers: { "x-csrf-token": "tok" } });
  });

  it.each([
    [429, "wait a minute", "Too many requests. Try again in 40 seconds."],
    [503, "this server cannot send email: set HERMETIC_SMTP_HOST", "This server cannot send email, so it cannot send links."],
  ])("explains a %s when resending", async (status, detail, words) => {
    stubMembers("admin", { "POST /api/invitations/11/resend": () => refused(status, detail, { "Retry-After": "40" }, status === 503 ? "no_mail" : undefined) });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Resend the invitation to jo@acme.example" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(words);
  });
});

describe("Members: invite people", () => {
  it.each(["admin", "owner"] as const)("offers an %s Viewer (the default), Developer and Admin, never Owner", async (role) => {
    stubMembers(role);
    renderApp("/members");
    const user = userEvent.setup();
    const open = await screen.findByRole("button", { name: "Invite people" });
    await user.click(open);
    const dialog = screen.getByRole("dialog", { name: "Invite people" });
    expect(dialog).toHaveAccessibleDescription("They get an email with a link valid for 7 days.");
    expect(within(dialog).getByLabelText("Email addresses")).toHaveFocus();
    const select = within(dialog).getByLabelText("Role");
    expect(select).toHaveValue("viewer");
    expect(within(select).getAllByRole("option").map((option) => option.textContent)).toEqual(["Viewer (default)", "Developer", "Admin"]);
    expect(select).toHaveAccessibleDescription("Can see the dashboard. Nothing else.");
    await user.selectOptions(select, "developer");
    expect(select).toHaveAccessibleDescription("Everything a viewer can do, plus record runs.");
    await user.keyboard("{Escape}");
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(open).toHaveFocus();
  });

  it("checks the addresses, focuses the field and names the one that is wrong", async () => {
    const { calls } = stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    const field = screen.getByLabelText("Email addresses");
    await user.click(screen.getByRole("button", { name: "Send invitation" }));
    expect(field).toBeInvalid();
    expect(field).toHaveFocus();
    expect(field).toHaveAccessibleDescription(/Enter at least one email address/);
    await user.type(field, "jo@acme.example, nobody");
    await user.click(screen.getByRole("button", { name: "Send 2 invitations" }));
    expect(field).toHaveAccessibleDescription(/"nobody" is not an email address/);
    expect(sentTo(calls, "POST", "/api/invitations")).toHaveLength(0);
  });

  it("refuses more than twenty addresses before asking the server", async () => {
    stubMembers("admin");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    const many = Array.from({ length: 21 }, (_, index) => `p${index}@acme.example`).join(" ");
    await user.click(screen.getByLabelText("Email addresses"));
    await user.paste(many);
    await user.click(screen.getByRole("button", { name: "Send 21 invitations" }));
    expect(screen.getByLabelText("Email addresses")).toHaveAccessibleDescription(/at most 20/);
  });

  it("sends each address once, with the role, and says how many went out", async () => {
    const { calls } = stubMembers("admin", {
      "POST /api/invitations": () => ({ invitations: [invitation(21, "kim@acme.example", "developer"), invitation(22, "ray@acme.example", "developer")] }),
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    await user.type(screen.getByLabelText("Email addresses"), "Kim@acme.example, ray@acme.example kim@acme.example");
    await user.selectOptions(screen.getByLabelText("Role"), "developer");
    await user.click(screen.getByRole("button", { name: "Send 2 invitations" }));
    expect(await screen.findByRole("status")).toHaveTextContent("2 invitations sent.");
    expect(sentTo(calls, "POST", "/api/invitations")[0]).toMatchObject({
      headers: { "x-csrf-token": "tok" },
      body: { emails: ["kim@acme.example", "ray@acme.example"], role: "developer" },
    });
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });

  it("names the person who is already a member and says nothing was sent", async () => {
    stubMembers("admin", { "POST /api/invitations": () => refused(409, "marco@acme.example is already a member", "already_member") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    const field = screen.getByLabelText("Email addresses");
    await user.type(field, "jo@acme.example, marco@acme.example");
    await user.click(screen.getByRole("button", { name: "Send 2 invitations" }));
    await waitFor(() => expect(field).toHaveAccessibleDescription(/marco@acme.example is already in the workspace.*nothing was sent/));
    expect(field).toHaveFocus();
  });

  it("does not name anyone when no typed address is on the member list it has, and never reads the server's wording", async () => {
    stubMembers("admin", { "POST /api/invitations": () => refused(409, "marco@acme.example.uk is already a member", "already_member") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    const field = screen.getByLabelText("Email addresses");
    await user.type(field, "new@acme.example, marco@acme.example.uk");
    await user.click(screen.getByRole("button", { name: "Send 2 invitations" }));
    await waitFor(() => expect(field).toHaveAccessibleDescription(/One of these people is already in the workspace/));
    expect(field).not.toHaveAccessibleDescription(/marco@acme.example.uk/);
  });

  it("names a typed address in another letter case that is on the member list", async () => {
    stubMembers("admin", { "POST /api/invitations": () => refused(409, "an address is already a member", "already_member") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    const field = screen.getByLabelText("Email addresses");
    await user.type(field, "new@acme.example, MARCO@acme.example");
    await user.click(screen.getByRole("button", { name: "Send 2 invitations" }));
    await waitFor(() => expect(field).toHaveAccessibleDescription(/marco@acme.example is already in the workspace/i));
  });

  it("says in our words that the server cannot send mail", async () => {
    stubMembers("admin", { "POST /api/invitations": () => refused(503, "this server cannot send email: set HERMETIC_SMTP_HOST", "no_mail") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Invite people" }));
    await user.type(screen.getByLabelText("Email addresses"), "jo@acme.example");
    await user.click(screen.getByRole("button", { name: "Send invitation" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("This server cannot send email, so it cannot send links.");
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });
});

describe("Members: transfer ownership", () => {
  it("is for the Owner: asks for an Admin and the password, with Cancel focused", async () => {
    const { calls } = stubMembers("owner");
    renderApp("/members");
    const user = userEvent.setup();
    const open = await screen.findByRole("button", { name: "Transfer ownership" });
    await user.click(open);
    const dialog = screen.getByRole("alertdialog", { name: "Transfer ownership" });
    expect(within(dialog).getByRole("button", { name: "Cancel" })).toHaveFocus();
    const select = within(dialog).getByLabelText("New owner");
    expect(within(select).getAllByRole("option").map((option) => option.textContent)).toEqual(["Priya Nair (priya@acme.example)"]);
    expect(within(dialog).getByLabelText("Your password")).toHaveAttribute("type", "password");
    await user.click(within(dialog).getByRole("button", { name: "Transfer ownership" }));
    expect(within(dialog).getByLabelText("Your password")).toHaveFocus();
    expect(within(dialog).getByLabelText("Your password")).toHaveAccessibleDescription("Enter your password to confirm.");
    expect(sentTo(calls, "POST", "/api/members/transfer-ownership")).toHaveLength(0);
    await user.keyboard("{Escape}");
    expect(open).toHaveFocus();
  });

  it("promises nothing the product does not have yet", async () => {
    stubMembers("owner");
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    expect(screen.getByRole("alertdialog", { name: "Transfer ownership" })).not.toHaveTextContent(/billing/i);
  });

  it("says what to do when no Admin exists", async () => {
    const { world } = stubMembers("owner");
    world.people = world.people.map((person) => (person.role === "admin" ? { ...person, role: "developer" } : person));
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    const dialog = screen.getByRole("alertdialog", { name: "Transfer ownership" });
    expect(dialog).toHaveTextContent("There is no Admin to hand the workspace to.");
    expect(within(dialog).queryByLabelText("Your password")).not.toBeInTheDocument();
    expect(within(dialog).getByRole("button", { name: "OK" })).toHaveFocus();
  });

  it("sends the password in the body only, then the Owner is an Admin: the session is read again and the button is gone", async () => {
    const { world, calls } = stubMembers("owner", {
      "POST /api/members/transfer-ownership": () => {
        world.role = "admin";
        world.people = world.people.map((person) =>
          person.user_id === 7 ? { ...person, role: "admin" } : person.user_id === 2 ? { ...person, role: "owner" } : person,
        );
        return { detail: "ownership transferred: you are now an Admin" };
      },
    });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    await user.type(screen.getByLabelText("Your password"), "correct horse battery");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Transfer ownership" }));
    expect(await screen.findByRole("status")).toHaveTextContent("Ownership moved to Priya Nair. You are now an Admin.");
    expect(sentTo(calls, "POST", "/api/members/transfer-ownership")[0]).toMatchObject({
      headers: { "x-csrf-token": "tok" },
      body: { user_id: 2, password: "correct horse battery" },
    });
    await waitFor(() => expect(screen.queryByRole("button", { name: "Transfer ownership" })).not.toBeInTheDocument());
    const who = screen.getByRole("button", { name: /Account menu/ });
    expect(who).toHaveTextContent("Admin");
    const table = screen.getByRole("table", { name: "Members" });
    expect(within(within(table).getByRole("row", { name: /Priya Nair/ })).getByRole("button", { name: "Role of Priya Nair: Owner" })).toBeDisabled();
    await waitFor(() => expect(screen.getByRole("heading", { level: 1, name: "Members" })).toHaveFocus());
    expect(calls.every((path) => !path.includes("correct") && !path.includes("password"))).toBe(true);
  });

  it("says the password is wrong, clears it and focuses it, without quoting the server", async () => {
    stubMembers("owner", { "POST /api/members/transfer-ownership": () => refused(403, "the current password is wrong", "wrong_password") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    const password = screen.getByLabelText("Your password");
    await user.type(password, "not my password");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Transfer ownership" }));
    await waitFor(() => expect(password).toHaveAccessibleDescription("That password is not right. Enter your own password."));
    expect(password).toHaveFocus();
    expect(password).toHaveValue("");
    expect(screen.getByRole("alertdialog")).toBeInTheDocument();
    expect(document.body).not.toHaveTextContent("the current password is wrong");
    expect(document.body).not.toHaveTextContent("not my password");
  });

  it("keeps the typed password when the failure is not about the password", async () => {
    stubMembers("owner", { "POST /api/members/transfer-ownership": () => refused(429, "too many attempts", { "Retry-After": "30" }) });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    const password = screen.getByLabelText("Your password");
    await user.type(password, "hunter2 hunter2");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Transfer ownership" }));
    expect(await within(screen.getByRole("alertdialog")).findByRole("alert")).toHaveTextContent("Too many requests");
    expect(password).toHaveValue("hunter2 hunter2");
  });

  it("shows a refusal when the target is no longer an Admin", async () => {
    stubMembers("owner", { "POST /api/members/transfer-ownership": () => refused(409, "ownership can only go to an Admin: make them one first", "not_an_admin") });
    renderApp("/members");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Transfer ownership" }));
    await user.type(screen.getByLabelText("Your password"), "hunter2 hunter2");
    await user.click(within(screen.getByRole("alertdialog")).getByRole("button", { name: "Transfer ownership" }));
    expect(await screen.findByRole("alertdialog", { name: "That change is not allowed" })).toHaveTextContent("Ownership can only go to an Admin.");
  });
});

describe("Members: what the page asks for", () => {
  it.each(["admin", "owner"] as const)("reads the list and nothing else on load, with no query string, for an %s", async (role) => {
    const { calls } = stubMembers(role);
    renderApp("/members");
    await screen.findByRole("table", { name: "Members" });
    expect(calls.filter((path) => path.startsWith("/api/members") || path.startsWith("/api/invitations"))).toEqual(["/api/members"]);
  });
});
