import { describe, expect, it } from "vitest";
import { ApiError } from "../api/client";
import { timeUntil } from "./format";
import { isRefusal, memberFailureText, refusalText } from "./memberText";
import { NAV_ITEMS } from "./nav";
import { GRANTABLE_ROLES, ROLES } from "./roles";

describe("how a member request's failure is named", () => {
  it.each([
    [403, "the Owner cannot be changed or removed: transfer ownership first", "owner_protected"],
    [403, "Owner is granted only by transferring ownership", "owner_protected"],
    [403, "the current password is wrong", "wrong_password"],
    [403, "only an Admin or the Owner can do this", "forbidden"],
    [404, "there is no such member", "not_found"],
    [409, "ownership can only go to an Admin: make them one first", "not_an_admin"],
    [409, "marco@acme.example is already a member", "already_member"],
    [409, "a person may hold 20 open tokens: revoke one first", "conflict"],
  ])("%i %s is %s", (status, detail, code) => {
    expect(new ApiError(status, detail).code).toBe(code);
  });

  it("calls the rules' answers refusals, and a throttle, a busy server or a lost connection not", () => {
    expect(isRefusal(new ApiError(403, "the Owner cannot be changed or removed: x"))).toBe(true);
    expect(isRefusal(new ApiError(409, "something"))).toBe(true);
    expect(isRefusal(new ApiError(429, "slow down"))).toBe(false);
    expect(isRefusal(new ApiError(503, "the server is busy checking passwords"))).toBe(false);
    expect(isRefusal(new TypeError("Failed to fetch"))).toBe(false);
  });

  it("words a refusal in ours and the rest as the dashboard always does, never quoting the server", () => {
    expect(refusalText(new ApiError(403, "the Owner cannot be changed or removed: transfer ownership first"))).toMatch(
      /^The Owner cannot be changed or removed\./,
    );
    expect(memberFailureText(new ApiError(409, "marco@acme.example is already a member"))).toBe("That person is already in the workspace.");
    expect(memberFailureText(new ApiError(429, "x", 90))).toBe("Too many requests. Try again in 2 minutes.");
    expect(memberFailureText(new TypeError("Failed to fetch"))).toMatch(/Could not reach the server/);
  });
});

describe("what a role may be given", () => {
  it("never includes Owner, whoever asks, and is every other role", () => {
    expect([...GRANTABLE_ROLES].sort()).toEqual(ROLES.filter((role) => role !== "owner").sort());
  });
});

describe("the nav", () => {
  it("lists Services for everyone, and Members and the Audit log for Admin and up", () => {
    expect(NAV_ITEMS.map((item) => [item.label, item.least])).toEqual([
      ["Services", null],
      ["Members", "admin"],
      ["Audit log", "admin"],
    ]);
  });
});

describe("timeUntil", () => {
  const now = new Date("2026-12-01T12:00:00Z");
  const at = (ms: number) => new Date(now.getTime() + ms).toISOString();
  it("says how long is left, or that it expired", () => {
    expect(timeUntil(at(-1), now)).toBe("expired");
    expect(timeUntil(at(10 * 60_000), now)).toBe("in a few minutes");
    expect(timeUntil(at(3 * 3_600_000), now)).toBe("in 3 hours");
    expect(timeUntil(at(5 * 86_400_000), now)).toBe("in 5 days");
    expect(timeUntil("bad", now)).toBe("bad");
  });
});
