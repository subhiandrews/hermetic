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

/** What each role can do, in one line, for the places that offer a choice. */
export const ROLE_ABILITY: Record<Role, string> = {
  viewer: "Can see the dashboard. Nothing else.",
  developer: "Everything a viewer can do, plus record runs.",
  admin: "Everything a developer can do, plus invite people and change roles.",
  owner: "Everything an admin can do, plus transfer ownership.",
};

/** The roles an invitation or a role change may carry, highest first. Owner is never among them:
 * only a transfer of ownership grants it, whoever asks. (An Admin and the Owner are offered the
 * same three: the server checks the rest.) */
export const GRANTABLE_ROLES = ["admin", "developer", "viewer"] as const satisfies readonly Role[];
