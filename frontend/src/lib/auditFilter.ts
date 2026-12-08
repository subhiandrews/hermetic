import type { AuditFilter } from "../api/client";
import type { AuditEvent } from "../api/types";

/** What the filter form holds: the person's id as text ("" for anyone) and two days (YYYY-MM-DD). */
export interface AuditDraft {
  person: string;
  action: string;
  from: string;
  to: string;
}

export const NO_DRAFT: AuditDraft = { person: "", action: "", from: "", to: "" };

/** The audit actions the server writes, to suggest in the action field (which takes any of them). */
export const KNOWN_ACTIONS = [
  "account.created",
  "account.registration_started",
  "audit.exported",
  "audit.purged",
  "auth.sign_in",
  "auth.sign_in_throttled",
  "auth.sign_out",
  "invite.accepted",
  "invite.resent",
  "invite.revoked",
  "invite.sent",
  "legacy_token.changed",
  "load.recorded",
  "member.left",
  "member.removed",
  "member.role_changed",
  "ownership.transferred",
  "password.changed",
  "password.reset",
  "password.reset_requested",
  "run.recorded",
  "token.created",
  "token.revoked",
] as const;

/** The server takes lower-case letters, digits, dots and underscores, 1 to 64 of them. */
const ACTION = /^[a-z0-9_.]{1,64}$/;

export type DraftResult = { filter: AuditFilter } | { problem: string; field: "action" | "dates" };

/** The days are the viewer's own: "from" starts at midnight and "to" ends at the last millisecond of
 * its day, in their time zone, sent as an exact moment. */
export function filterOf(draft: AuditDraft): DraftResult {
  const filter: AuditFilter = {};
  if (draft.person) filter.person = Number(draft.person);
  const action = draft.action.trim();
  if (action) {
    if (!ACTION.test(action)) return { field: "action", problem: "An action uses lower-case letters, digits, dots and underscores, like member.removed." };
    filter.action = action;
  }
  const since = draft.from ? new Date(`${draft.from}T00:00:00`) : null;
  const until = draft.to ? new Date(`${draft.to}T23:59:59.999`) : null;
  if ((since && Number.isNaN(since.getTime())) || (until && Number.isNaN(until.getTime()))) {
    return { field: "dates", problem: "Enter the dates as day, month and year." };
  }
  if (since && until && since > until) return { field: "dates", problem: "The first day must not be after the last day." };
  if (since) filter.since = since.toISOString();
  if (until) filter.until = until.toISOString();
  return { filter };
}

/** Who did it, in words: the person, or that no person did. */
export function actorOf(event: AuditEvent): string {
  return event.actor_name?.trim() || event.actor_email || (event.actor_user_id === null ? "No person" : `Person ${event.actor_user_id}`);
}

/** The person a row's "Only this person" action filters by: null when no person did the event (the
 * shared token, an unknown sign-in), which has no such action. The label is what the row shows, kept
 * because a former member is not in the members list to look it up in. */
export function personOf(event: AuditEvent): { id: number; label: string } | null {
  return event.actor_user_id === null ? null : { id: event.actor_user_id, label: actorOf(event) };
}

/** The small facts of an event as `key: value` pairs, in the order the server sent them. Values that
 * are not text are shown as compact JSON. Text only: React escapes it. */
export function detailPairs(detail: AuditEvent["detail"]): string[] {
  return Object.entries(detail).map(([key, value]) => `${key}: ${typeof value === "string" ? value : JSON.stringify(value)}`);
}
