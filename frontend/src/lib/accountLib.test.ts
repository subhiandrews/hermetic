import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError, audit } from "../api/client";
import { accountFailureText, exportFailureText } from "./accountText";
import { actorOf, detailPairs, filterOf, NO_DRAFT } from "./auditFilter";
import { saveBlob } from "./download";

afterEach(() => {
  Reflect.deleteProperty(URL, "createObjectURL");
  Reflect.deleteProperty(URL, "revokeObjectURL");
});

describe("filterOf", () => {
  it("sends nothing for an empty form", () => {
    expect(filterOf(NO_DRAFT)).toEqual({ filter: {} });
  });

  it("turns the person into an id and trims the action", () => {
    expect(filterOf({ ...NO_DRAFT, person: "4", action: " run.recorded " })).toEqual({ filter: { person: 4, action: "run.recorded" } });
  });

  it("makes the first day start at midnight and the last day end at its last millisecond, in the viewer's zone", () => {
    expect(filterOf({ ...NO_DRAFT, from: "2026-12-01", to: "2026-12-01" })).toEqual({
      filter: { since: new Date("2026-12-01T00:00:00").toISOString(), until: new Date("2026-12-01T23:59:59.999").toISOString() },
    });
  });

  it("accepts one end alone", () => {
    expect(filterOf({ ...NO_DRAFT, from: "2026-12-01" })).toEqual({ filter: { since: new Date("2026-12-01T00:00:00").toISOString() } });
    expect(filterOf({ ...NO_DRAFT, to: "2026-12-01" })).toEqual({ filter: { until: new Date("2026-12-01T23:59:59.999").toISOString() } });
  });

  it.each(["Member Removed", "a".repeat(65), "x;y", "UPPER"])("refuses the action %j", (action) => {
    expect(filterOf({ ...NO_DRAFT, action })).toMatchObject({ field: "action" });
  });

  it("refuses days in the wrong order and days that are no dates", () => {
    expect(filterOf({ ...NO_DRAFT, from: "2026-12-05", to: "2026-12-01" })).toMatchObject({ field: "dates" });
    expect(filterOf({ ...NO_DRAFT, from: "2026-13-45" })).toMatchObject({ field: "dates" });
    expect(filterOf({ ...NO_DRAFT, to: "not a day" })).toMatchObject({ field: "dates" });
  });
});

describe("actorOf and detailPairs", () => {
  const base = { id: 1, at: "x", action: "a", actor_user_id: 3, actor_name: null, actor_email: null, target: null, detail: {}, source_ip: null };
  it("prefers the name, then the address, then says no person did it", () => {
    expect(actorOf({ ...base, actor_name: " Priya ", actor_email: "p@x.example" })).toBe("Priya");
    expect(actorOf({ ...base, actor_name: "  ", actor_email: "p@x.example" })).toBe("p@x.example");
    expect(actorOf({ ...base, actor_user_id: null })).toBe("No person");
    expect(actorOf(base)).toBe("Person 3");
  });

  it("writes each fact as key and value", () => {
    expect(detailPairs({ a: "x", b: 2, c: true, d: null, e: [1] })).toEqual(["a: x", "b: 2", "c: true", "d: null", "e: [1]"]);
  });
});

describe("what to say about a failure", () => {
  it.each([
    [new ApiError(409, "you hold 50"), /50 open tokens/],
    [new ApiError(403, "no"), /Your role no longer allows this/],
    [new ApiError(403, "this account is no longer a member"), /Your role no longer allows this/],
    [new ApiError(404, "no such token"), /already gone/],
    [new ApiError(500, null), "Something went wrong (500). Try again."],
    [new TypeError("offline"), "Could not reach the server. Check your connection and try again."],
  ])("explains %#", (error, text) => {
    expect(accountFailureText(error)).toMatch(text);
  });

  it("explains a refused export on its own, and the rest as any failure", () => {
    expect(exportFailureText(new ApiError(403, "another origin"))).toMatch(/refused the export/);
    expect(exportFailureText(new ApiError(429, "slow", 10))).toBe("Too many requests. Try again in 10 seconds.");
  });
});

describe("saveBlob", () => {
  it("clicks a hidden link to the file, names it, and lets go of the address a moment later", () => {
    vi.useFakeTimers();
    const create = vi.fn(() => "blob:test/1");
    const revoke = vi.fn();
    Object.defineProperty(URL, "createObjectURL", { configurable: true, value: create });
    Object.defineProperty(URL, "revokeObjectURL", { configurable: true, value: revoke });
    const seen: { href: string; download: string; inDocument: boolean }[] = [];
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      seen.push({ href: this.getAttribute("href") ?? "", download: this.download, inDocument: this.isConnected });
    });
    saveBlob(new Blob(["x"]), "hermetic-audit.csv");
    expect(seen).toEqual([{ href: "blob:test/1", download: "hermetic-audit.csv", inDocument: true }]);
    expect(document.querySelector("a[download]")).toBeNull();
    expect(revoke).not.toHaveBeenCalled();
    vi.advanceTimersByTime(1000);
    expect(revoke).toHaveBeenCalledWith("blob:test/1");
    vi.useRealTimers();
  });
});

describe("the audit client", () => {
  it("builds the query from the filters and leaves out what is empty", async () => {
    const fetchMock = vi.fn(() => Promise.resolve(new Response('{"events":[],"next_before":null}', { status: 200 })));
    vi.stubGlobal("fetch", fetchMock);
    await audit.list({ person: 0, action: "", since: "2026-12-01T00:00:00.000Z" }, 5, 10);
    const [path] = fetchMock.mock.calls[0] as unknown as [string];
    expect(new URL(path, "http://localhost").searchParams.toString()).toBe("person=0&since=2026-12-01T00%3A00%3A00.000Z&limit=10&before=5");
  });
});
