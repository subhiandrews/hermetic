import { focusManager } from "@tanstack/react-query";
import { act, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import type { AuditEvent, Member } from "../api/types";
import type { Role } from "../lib/roles";
import { authRoutes, refused, renderApp, setCsrfCookie, stubApi } from "../test/helpers";

function event(id: number, overrides: Partial<AuditEvent> = {}): AuditEvent {
  return {
    id,
    at: "2026-12-02T09:42:31+00:00",
    action: "member.role_changed",
    actor_user_id: 2,
    actor_name: "Priya Nair",
    actor_email: "priya@acme.example",
    target: "marco@acme.example",
    detail: { from: "viewer", to: "developer" },
    source_ip: "203.0.113.9",
    ...overrides,
  };
}

function person(user_id: number, email: string, name: string | null, role: Role): Member {
  return { user_id, email, name, role, status: "active", joined_at: "2026-11-01T00:00:00+00:00", last_active_at: null };
}

type Page = { events: AuditEvent[]; next_before: number | null };

function stubAudit(role: Role, pages: (url: URL) => Page | Response, exporter?: (url: URL) => Response, without?: () => number | null) {
  setCsrfCookie("tok");
  const calls = stubApi({
    ...authRoutes(role),
    "/api/members": () => ({
      members: [person(7, "dana@acme.example", "Dana Reyes", role), person(2, "priya@acme.example", "Priya Nair", "admin"), person(3, "marco@acme.example", null, "developer")].filter(
        (member) => member.user_id !== without?.(),
      ),
      invitations: [],
    }),
    "/api/audit/export": (url) => exporter?.(url) ?? new Response("id,at\n1,2026\n", { status: 200, headers: { "Content-Type": "text/csv" } }),
    "/api/audit": (url) => pages(url),
  });
  return calls;
}

const saved: { name: string; blob: Blob | null }[] = [];

beforeEach(() => {
  saved.length = 0;
  const created: Blob[] = [];
  // jsdom has no object addresses for files; a test supplies them.
  Object.defineProperty(URL, "createObjectURL", { configurable: true, value: (blob: Blob) => (created.push(blob), `blob:test/${created.length}`) });
  Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: vi.fn() });
  vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
    saved.push({ name: this.download, blob: created.at(-1) ?? null });
  });
});

afterEach(() => {
  focusManager.setFocused(undefined); // a test that toggled it leaves it alone for the next, even when it fails
  setCsrfCookie(null);
  Reflect.deleteProperty(URL, "createObjectURL");
  Reflect.deleteProperty(URL, "revokeObjectURL");
});

const listCalls = (calls: string[]) => calls.filter((path) => path.startsWith("/api/audit?"));
const exportCalls = (calls: string[]) => calls.filter((path) => path.startsWith("/api/audit/export"));

describe("Audit log: who may see it", () => {
  it.each(["viewer", "developer"] as const)("gives a %s no nav entry and the 403 page, without asking for any event", async (role) => {
    const calls = stubAudit(role, () => ({ events: [], next_before: null }));
    renderApp("/audit");
    const alert = await screen.findByRole("alert");
    expect(within(alert).getByRole("heading", { level: 1 })).toHaveTextContent("403");
    expect(alert).toHaveTextContent("needs the Admin role or higher");
    expect(screen.queryByRole("link", { name: "Audit log" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /Export/ })).not.toBeInTheDocument();
    expect(calls.some((path) => path.startsWith("/api/audit"))).toBe(false);
  });

  it.each(["admin", "owner"] as const)("gives an %s the nav entry, marked while on the page", async (role) => {
    stubAudit(role, () => ({ events: [event(1)], next_before: null }));
    renderApp("/audit");
    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Audit log" })).toHaveAttribute("aria-current", "page");
    expect(await screen.findByRole("heading", { level: 1, name: "Audit log" })).toBeInTheDocument();
  });

  it("keeps everyone out in setup mode", async () => {
    stubApi(authRoutes("setup"));
    renderApp("/audit");
    expect(await screen.findByRole("alert")).toHaveTextContent("403");
  });
});

describe("Audit log: the table", () => {
  it("shows when, who, what, on what, the details and the source address", async () => {
    stubAudit("admin", () => ({
      events: [
        event(2),
        event(1, { action: "run.recorded", actor_user_id: null, actor_name: null, actor_email: null, target: null, detail: {}, source_ip: null }),
      ],
      next_before: null,
    }));
    renderApp("/audit");
    const table = await screen.findByRole("table", { name: "Audit events" });
    const changed = within(table).getByRole("row", { name: /member.role_changed/ });
    expect(within(changed).getByText("Priya Nair")).toBeInTheDocument();
    expect(within(changed).getByText("priya@acme.example")).toBeInTheDocument();
    expect(within(changed).getByText("marco@acme.example")).toBeInTheDocument();
    expect(within(changed).getByText("from: viewer")).toBeInTheDocument();
    expect(within(changed).getByText("to: developer")).toBeInTheDocument();
    expect(within(changed).getByText("203.0.113.9")).toBeInTheDocument();
    expect(within(changed).getByText(/Dec 2/).closest("time")).toHaveAttribute("datetime", "2026-12-02T09:42:31+00:00");
    const recorded = within(table).getByRole("row", { name: /run.recorded/ });
    expect(within(recorded).getByText("No person")).toBeInTheDocument();
    expect(within(recorded).getAllByText("None")).toHaveLength(3);
    expect(screen.getByText("Showing 2 events.")).toBeInTheDocument();
    expect(screen.getByText("That is every event.")).toBeInTheDocument();
  });

  it("shows a person's chosen name and detail as text, never as markup", async () => {
    stubAudit("owner", () => ({
      events: [event(1, { actor_name: "<img src=x onerror=alert(1)>", detail: { note: "<b>bold</b>", count: 3, nested: { a: 1 } } })],
      next_before: null,
    }));
    renderApp("/audit");
    const table = await screen.findByRole("table", { name: "Audit events" });
    expect(within(table).getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(table.querySelector("img, b")).toBeNull();
    expect(within(table).getByText("note: <b>bold</b>")).toBeInTheDocument();
    expect(within(table).getByText("count: 3")).toBeInTheDocument();
    expect(within(table).getByText('nested: {"a":1}')).toBeInTheDocument();
  });

  it("falls back to the id of a person with no name or address", async () => {
    stubAudit("admin", () => ({ events: [event(1, { actor_name: null, actor_email: null, actor_user_id: 9 })], next_before: null }));
    renderApp("/audit");
    expect(await screen.findByText("Person 9")).toBeInTheDocument();
  });

  it("says so when there are no events, and when the filters match none", async () => {
    stubAudit("admin", () => ({ events: [], next_before: null }));
    renderApp("/audit");
    expect(await screen.findByText("No events yet.")).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "Audit events" })).not.toBeInTheDocument();
    const user = userEvent.setup();
    await user.type(screen.getByLabelText("Action"), "run.recorded");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    expect(await screen.findByText("No events match these filters.")).toBeInTheDocument();
  });

  it("offers a retry when the log cannot be loaded", async () => {
    let fail = true;
    stubAudit("admin", () => (fail ? refused(500, null) : { events: [event(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    expect(await screen.findByText("Could not load the audit log.")).toBeInTheDocument();
    fail = false;
    await user.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("table", { name: "Audit events" })).toBeInTheDocument();
  });
});

describe("Audit log: pages", () => {
  const pages = (url: URL): Page => {
    const before = url.searchParams.get("before");
    return before === null
      ? { events: [event(30), event(29)], next_before: 29 }
      : { events: [event(28, { action: "invite.sent" })], next_before: null };
  };

  it("asks for 50 at a time, then for the page older than the last event, and appends it", async () => {
    const calls = stubAudit("admin", pages);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    expect(listCalls(calls)).toEqual(["/api/audit?limit=50"]);
    expect(screen.getByText("Showing 2 events, newest first.")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load older events" }));
    await screen.findByRole("row", { name: /invite.sent/ });
    expect(listCalls(calls)[1]).toBe("/api/audit?limit=50&before=29");
    expect(screen.getAllByRole("row")).toHaveLength(4); // header and three events
    expect(screen.queryByRole("button", { name: "Load older events" })).not.toBeInTheDocument();
    expect(screen.getByText("That is every event.")).toBeInTheDocument();
  });

  it("keeps what is shown and says so when an older page fails", async () => {
    stubAudit("admin", (url) => (url.searchParams.has("before") ? refused(500, null) : { events: [event(30)], next_before: 30 }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.click(screen.getByRole("button", { name: "Load older events" }));
    expect(await screen.findByText("Could not load older events. Try again.")).toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Audit events" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Load older events" })).toBeInTheDocument();
  });

  it("does not blame older events when a refresh of what is shown fails", async () => {
    let loads = 0;
    stubAudit("admin", () => (++loads === 1 ? { events: [event(30)], next_before: 30 } : refused(500, null)));
    renderApp("/audit");
    await screen.findByRole("table", { name: "Audit events" });
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true); // the tab regains focus: a refresh of what is shown
    });
    await waitFor(() => expect(loads).toBeGreaterThan(1));
    expect(screen.queryByText("Could not load older events. Try again.")).not.toBeInTheDocument();
    expect(screen.getByRole("table", { name: "Audit events" })).toBeInTheDocument();
  });
});

describe("Audit log: filters", () => {
  it("lists the people to pick from and sends the person, action and days", async () => {
    const calls = stubAudit("admin", () => ({ events: [event(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    const select = await screen.findByLabelText("Person");
    await waitFor(() => expect(within(select).getAllByRole("option").map((option) => option.textContent)).toEqual(["Anyone", "Dana Reyes", "Priya Nair", "marco@acme.example"]));
    await user.selectOptions(select, "Priya Nair");
    await user.type(screen.getByLabelText("Action"), "member.role_changed");
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-12-01" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-02" } });
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls)).toHaveLength(2));
    const query = new URL(listCalls(calls)[1] as string, "http://localhost").searchParams;
    expect(query.get("person")).toBe("2");
    expect(query.get("action")).toBe("member.role_changed");
    expect(query.get("since")).toBe(new Date("2026-12-01T00:00:00").toISOString());
    expect(query.get("until")).toBe(new Date("2026-12-02T23:59:59.999").toISOString());
    expect(query.has("before")).toBe(false);
  });

  it("suggests the known actions", async () => {
    stubAudit("admin", () => ({ events: [], next_before: null }));
    renderApp("/audit");
    await screen.findByLabelText("Action");
    const options = [...document.querySelectorAll("#audit-actions option")].map((option) => option.getAttribute("value"));
    expect(options).toContain("member.removed");
    expect(options).toContain("audit.exported");
    expect(screen.getByLabelText("Action")).toHaveAttribute("list", "audit-actions");
  });

  it("refuses an action the server would not take, without asking, and focuses the field", async () => {
    const calls = stubAudit("admin", () => ({ events: [], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByText("No events yet.");
    await user.type(screen.getByLabelText("Action"), "Member Removed!");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    const field = screen.getByLabelText("Action");
    expect(field).toHaveFocus();
    expect(field).toHaveAccessibleDescription(/lower-case letters, digits, dots and underscores/);
    expect(listCalls(calls)).toHaveLength(1);
  });

  it("refuses days in the wrong order, without asking", async () => {
    const calls = stubAudit("admin", () => ({ events: [], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByText("No events yet.");
    fireEvent.change(screen.getByLabelText("From"), { target: { value: "2026-12-05" } });
    fireEvent.change(screen.getByLabelText("To"), { target: { value: "2026-12-01" } });
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    expect(screen.getByRole("alert")).toHaveTextContent("The first day must not be after the last day.");
    expect(listCalls(calls)).toHaveLength(1);
  });

  it("clears every filter and asks for the whole log again", async () => {
    const calls = stubAudit("admin", () => ({ events: [event(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.type(screen.getByLabelText("Action"), "run.recorded");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls)).toContain("/api/audit?action=run.recorded&limit=50"));
    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.getByLabelText("Action")).toHaveValue("");
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?limit=50"));
  });
});

describe("Audit log: export", () => {
  it("downloads CSV from the export route with the filters in force, and says the export is itself logged", async () => {
    const calls = stubAudit("admin", () => ({ events: [event(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.type(screen.getByLabelText("Action"), "run.recorded");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls)).toHaveLength(2));
    await user.type(screen.getByLabelText("Action"), "x"); // typed but not applied: the export keeps the applied filters
    await user.click(screen.getByRole("button", { name: "Export CSV" }));
    expect(await screen.findByText(/Exported every event that matches the filters as CSV/)).toBeInTheDocument();
    expect(exportCalls(calls)).toEqual(["/api/audit/export?action=run.recorded&format=csv"]);
    expect(saved).toHaveLength(1);
    expect(saved[0]?.name).toBe("hermetic-audit.csv");
    expect(await saved[0]?.blob?.text()).toBe("id,at\n1,2026\n");
    expect(screen.getByRole("button", { name: "Export CSV" })).toBeEnabled();
  });

  it("downloads JSON, and disables both buttons while one export runs", async () => {
    let release: (() => void) | undefined;
    const gate = new Promise<void>((resolve) => (release = resolve));
    const calls = stubAudit("owner", () => ({ events: [event(1)], next_before: null }), () => new Response("[]", { status: 200 }));
    const original = globalThis.fetch;
    vi.stubGlobal("fetch", (input: RequestInfo | URL, init?: RequestInit) =>
      String(input).startsWith("/api/audit/export") ? gate.then(() => original(input, init)) : original(input, init),
    );
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.click(screen.getByRole("button", { name: "Export JSON" }));
    expect(screen.getByRole("button", { name: "Exporting…" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Export CSV" })).toBeDisabled();
    release?.();
    await screen.findByText(/as JSON/);
    expect(exportCalls(calls)).toEqual(["/api/audit/export?format=json"]);
    expect(saved[0]?.name).toBe("hermetic-audit.json");
  });

  it.each([
    ["a browser the server says is another origin", () => refused(403, "an export can only be started from the dashboard itself"), "The server refused the export."],
    ["a throttle", () => refused(429, "slow", { "Retry-After": "20" }), "Too many requests. Try again in 20 seconds."],
    ["a server error", () => refused(500, null), "Something went wrong (500). Try again."],
  ])("saves nothing and says why on %s", async (_name, answer, text) => {
    stubAudit("admin", () => ({ events: [event(1)], next_before: null }), answer);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.click(screen.getByRole("button", { name: "Export CSV" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(text);
    expect(saved).toHaveLength(0);
    expect(screen.getByRole("button", { name: "Export CSV" })).toBeEnabled();
  });

  it("says when the server cannot be reached", async () => {
    stubAudit("admin", () => ({ events: [event(1)], next_before: null }), () => {
      throw new TypeError("network");
    });
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.click(screen.getByRole("button", { name: "Export JSON" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not reach the server.");
  });

  it("sends the person's session and no secret in the address", async () => {
    const calls = stubAudit("admin", () => ({ events: [event(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.click(screen.getByRole("button", { name: "Export CSV" }));
    await screen.findByText(/as CSV/);
    expect(exportCalls(calls).every((path) => !/token|password|secret/i.test(path))).toBe(true);
  });
});

describe("Audit log: only this person", () => {
  // Person 99 left: the members list no longer has them, but their events remain.
  const former = (id: number, overrides: Partial<AuditEvent> = {}) =>
    event(id, { actor_user_id: 99, actor_name: "Sam Former", actor_email: "sam@acme.example", ...overrides });
  const log = (url: URL): Page => {
    const person = url.searchParams.get("person");
    const before = url.searchParams.get("before");
    if (person === "99") {
      return before === null ? { events: [former(30), former(29)], next_before: 29 } : { events: [former(28)], next_before: null };
    }
    return { events: [former(5), event(4), event(3, { actor_user_id: null, actor_name: null, actor_email: null })], next_before: null };
  };
  const first = (name: string) => screen.findAllByRole("button", { name }).then((all) => all[0] as HTMLElement);

  it.each(["admin", "owner"] as const)("lets an %s filter by a former member from a row, with a chip, and pages and exports with it", async (role) => {
    const calls = stubAudit(role, log);
    renderApp("/audit");
    const user = userEvent.setup();
    const table = await screen.findByRole("table", { name: "Audit events" });
    const select = screen.getByLabelText("Person");
    await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(4));
    expect(within(select).queryByRole("option", { name: "Sam Former" })).not.toBeInTheDocument();
    await user.click(within(table).getByRole("button", { name: "Only this person: Sam Former" }));
    // The chip names them, and the picker shows them selected (a disabled option) while it does.
    expect(await screen.findByRole("button", { name: "Remove the person filter Sam Former" })).toBeInTheDocument();
    expect(screen.getByText("Only Sam Former")).toBeInTheDocument();
    expect(select).toHaveDisplayValue("Sam Former");
    expect(within(select).getByRole("option", { name: "Sam Former" })).toBeDisabled();
    expect(within(select).getAllByRole("option")).toHaveLength(5);
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=99&limit=50"));
    // Paging keeps the person.
    await user.click(await screen.findByRole("button", { name: "Load older events" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=99&limit=50&before=29"));
    expect(screen.getByRole("button", { name: "Remove the person filter Sam Former" })).toBeInTheDocument();
    // The export carries it too.
    await user.click(screen.getByRole("button", { name: "Export CSV" }));
    await screen.findByText(/as CSV/);
    expect(exportCalls(calls)).toEqual(["/api/audit/export?person=99&format=csv"]);
  });

  it("keeps the other applied filters, and removes only the person when the chip is removed", async () => {
    const calls = stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await user.type(screen.getByLabelText("Action"), "run.recorded");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?action=run.recorded&limit=50"));
    await user.click(await first("Only this person: Sam Former"));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=99&action=run.recorded&limit=50"));
    await user.click(screen.getByRole("button", { name: "Remove the person filter Sam Former" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?action=run.recorded&limit=50"));
    expect(screen.queryByText("Only Sam Former")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Action")).toHaveValue("run.recorded");
    expect(screen.getByLabelText("Person")).toHaveValue("");
  });

  it("applies what is typed in the form with the person, and reports an unapplied edit that does not validate", async () => {
    const calls = stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    // A valid edit typed but not applied is applied with the person, so the form and the table agree.
    await user.type(screen.getByLabelText("Action"), "run.recorded");
    await user.click(await first("Only this person: Sam Former"));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=99&action=run.recorded&limit=50"));
    expect(screen.getByLabelText("Action")).toHaveValue("run.recorded");
    // One that does not validate is reported on its field, and nothing is asked: the filter stays as it was.
    const before = listCalls(calls).length;
    await user.clear(screen.getByLabelText("Action"));
    await user.type(screen.getByLabelText("Action"), "Not An Action!");
    await user.click(screen.getByRole("button", { name: "Remove the person filter Sam Former" }));
    expect(screen.getByLabelText("Action")).toHaveAccessibleDescription(/lower-case letters, digits, dots and underscores/);
    expect(listCalls(calls)).toHaveLength(before);
    expect(screen.getByText("Only Sam Former")).toBeInTheDocument();
  });

  it("drops the chip when Anyone replaces a former member, and clears the filter on Apply", async () => {
    const calls = stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    const table = await screen.findByRole("table", { name: "Audit events" });
    await user.click(within(table).getByRole("button", { name: "Only this person: Sam Former" }));
    await screen.findByText("Only Sam Former");
    await user.selectOptions(screen.getByLabelText("Person"), "Anyone");
    expect(screen.queryByText("Only Sam Former")).not.toBeInTheDocument();
    expect(screen.getByLabelText("Person")).toHaveDisplayValue("Anyone");
    expect(listCalls(calls).at(-1)).toBe("/api/audit?person=99&limit=50"); // not applied yet
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?limit=50"));
  });

  it("drops the chip when a member is picked from the list, or on Clear", async () => {
    const calls = stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await waitFor(() => expect(within(screen.getByLabelText("Person")).getAllByRole("option")).toHaveLength(4));
    await user.click(await first("Only this person: Sam Former"));
    await screen.findByText("Only Sam Former");
    await user.selectOptions(screen.getByLabelText("Person"), "Priya Nair");
    expect(screen.queryByText("Only Sam Former")).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=2&limit=50"));
    await user.click(await first("Only this person: Sam Former"));
    await screen.findByText("Only Sam Former");
    await user.click(screen.getByRole("button", { name: "Clear" }));
    expect(screen.queryByText("Only Sam Former")).not.toBeInTheDocument();
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?limit=50"));
  });

  it("shows a current member in the picker, not as a chip", async () => {
    const calls = stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    await waitFor(() => expect(within(screen.getByLabelText("Person")).getAllByRole("option")).toHaveLength(4));
    await user.click(await first("Only this person: Priya Nair"));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=2&limit=50"));
    expect(screen.getByLabelText("Person")).toHaveValue("2");
    expect(screen.queryByText("Only Priya Nair")).not.toBeInTheDocument();
  });

  it("keeps a picked member selected, not Anyone, when they are removed while the page is open", async () => {
    let removed: number | null = null;
    const calls = stubAudit("admin", log, undefined, () => removed);
    renderApp("/audit");
    const user = userEvent.setup();
    await screen.findByRole("table", { name: "Audit events" });
    const select = screen.getByLabelText("Person");
    await waitFor(() => expect(within(select).getAllByRole("option")).toHaveLength(4));
    await user.selectOptions(select, "Priya Nair");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?person=2&limit=50"));
    removed = 2;
    act(() => {
      focusManager.setFocused(false);
      focusManager.setFocused(true); // the tab regains focus: the members list is fetched again
    });
    // The refresh drops her from the members, so her option is now the disabled one (she is no longer a choice).
    await waitFor(() => expect(within(select).getByRole("option", { name: "Priya Nair" })).toBeDisabled());
    // They keep the name they were picked under, shown as that option and a chip, and never read "Anyone".
    expect(select).toHaveDisplayValue("Priya Nair");
    expect(within(select).getByRole("option", { name: "Anyone" })).not.toBeDisabled();
    expect(screen.getByText("Only Priya Nair")).toBeInTheDocument();
    // Choosing Anyone is a change that filters on Apply.
    await user.selectOptions(select, "Anyone");
    expect(select).toHaveDisplayValue("Anyone");
    await user.click(screen.getByRole("button", { name: "Apply filters" }));
    await waitFor(() => expect(listCalls(calls).at(-1)).toBe("/api/audit?limit=50"));
  });

  it("offers nothing on a row no person caused, and the action is keyboard reachable", async () => {
    stubAudit("admin", log);
    renderApp("/audit");
    const user = userEvent.setup();
    const table = await screen.findByRole("table", { name: "Audit events" });
    const rows = within(table).getAllByRole("row").slice(1);
    expect(rows).toHaveLength(3);
    expect(within(rows[2] as HTMLElement).queryByRole("button")).not.toBeInTheDocument();
    const button = within(rows[0] as HTMLElement).getByRole("button", { name: "Only this person: Sam Former" });
    expect(button).toHaveTextContent("Only this person");
    button.focus();
    await user.keyboard("{Enter}");
    expect(await screen.findByText("Only Sam Former")).toBeInTheDocument();
  });

  it("falls back to the id when the row has neither name nor address", async () => {
    stubAudit("admin", (url) => (url.searchParams.get("person") === "9" ? { events: [], next_before: null } : { events: [event(1, { actor_user_id: 9, actor_name: null, actor_email: null })], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Only this person: Person 9" }));
    expect(await screen.findByText("Only Person 9")).toBeInTheDocument();
    expect(await screen.findByText("No events match these filters.")).toBeInTheDocument();
  });

  it("keeps the chip and offers a retry when the filtered log cannot be loaded", async () => {
    stubAudit("admin", (url) => (url.searchParams.has("person") ? refused(500, null) : { events: [former(1)], next_before: null }));
    renderApp("/audit");
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Only this person: Sam Former" }));
    expect(await screen.findByText("Could not load the audit log.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Remove the person filter Sam Former" })).toBeInTheDocument();
  });
});
