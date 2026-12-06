import { ApiError } from "../api/client";
import { failureText } from "./authForms";

const REFUSALS = ["forbidden", "owner_protected", "not_found", "not_an_admin", "conflict", "already_member", "removed"];

/** A refusal the server made for a rule of the roles: the change is not allowed, however often it
 * is tried. A throttle, a busy server or a lost connection is not one, and can be retried. */
export function isRefusal(error: unknown): error is ApiError {
  return error instanceof ApiError && REFUSALS.includes(error.code);
}

/** Why a change was refused, in our words. Never the server's text. */
export function refusalText(error: ApiError): string {
  switch (error.code) {
    case "owner_protected":
      return "The Owner cannot be changed or removed. Transfer ownership first, then try again.";
    case "not_an_admin":
      return "Ownership can only go to an Admin. Make that person an Admin first, then try again.";
    case "not_found":
      return "That person or invitation is no longer in the workspace. The list has been refreshed.";
    case "forbidden":
    case "removed":
      return "Your role no longer allows this. Reload the page to see what you can do now.";
    case "already_member":
      return "That person is already in the workspace.";
    default:
      return "The workspace rules do not allow this change right now. Reload the page and try again.";
  }
}

/** What to say about any failed member request: a refusal in its own words, anything else as the
 * rest of the dashboard says it. */
export function memberFailureText(error: unknown): string {
  return isRefusal(error) ? refusalText(error) : failureText(error);
}
