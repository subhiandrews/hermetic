import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { atLeast, rank, ROLES, ROLE_LABEL } from "./roles";

describe("roles", () => {
  it("are ordered viewer < developer < admin < owner, as the server orders them", () => {
    expect(ROLES).toEqual(["viewer", "developer", "admin", "owner"]);
    expect(ROLES.map(rank)).toEqual([0, 1, 2, 3]);
  });

  it("match the Role enum of docs/api/openapi.json, in the same order", () => {
    // The server's `Role.rank` is the position in its enum, and the schema lists that enum in order.
    const document = JSON.parse(readFileSync(join(import.meta.dirname, "..", "..", "..", "docs", "api", "openapi.json"), "utf8"));
    expect(document.components.schemas.Role.enum).toEqual([...ROLES]);
  });

  it("each include the ones below", () => {
    for (const role of ROLES) {
      for (const least of ROLES) expect(atLeast(role, least)).toBe(rank(role) >= rank(least));
    }
    expect(atLeast("viewer", "developer")).toBe(false);
    expect(atLeast("developer", "developer")).toBe(true);
    expect(atLeast("owner", "admin")).toBe(true);
    expect(atLeast("admin", "owner")).toBe(false);
  });

  it("have a word each", () => {
    expect(ROLES.map((role) => ROLE_LABEL[role])).toEqual(["Viewer", "Developer", "Admin", "Owner"]);
  });
});
