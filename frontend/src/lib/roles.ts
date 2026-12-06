import type { components } from "../api/schema.gen";

/** A person's role in the workspace, as the API names it. */
export type Role = components["schemas"]["Role"];

/**
 * Lowest to highest: each role includes the ones before it. This is the order of `Role` in
 * `src/hermetic/history/accounts.py` (`Role.rank`) and of the `Role` enum in
 * `docs/api/openapi.json`; `roles.test.ts` fails when the two disagree.
 */
export const ROLES: readonly Role[] = ["viewer", "developer", "admin", "owner"];

export const ROLE_LABEL: Record<Role, string> = {
  viewer: "Viewer",
  developer: "Developer",
  admin: "Admin",
  owner: "Owner",
};

export function rank(role: Role): number {
  return ROLES.indexOf(role);
}

/** Whether `role` is `least` or a higher one (the backend's `Role.at_least`). */
export function atLeast(role: Role, least: Role): boolean {
  return rank(role) >= rank(least);
}
