import { ApiError } from "../api/client";
import { failureText } from "./authForms";

/** The most open personal tokens one person may hold (the server's limit, answered with a 409). */
export const MAX_TOKENS = 50;

/** What to say about a failed request on the Account page or the audit log. Our words, never the
 * server's: a refusal says what the role or the state allows, anything else as the rest of the
 * dashboard says it. */
export function accountFailureText(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case "limit":
        return `You already hold ${MAX_TOKENS} open tokens, the most one person may. Revoke one you no longer use, then try again.`;
      case "forbidden":
      case "removed":
        return "Your role no longer allows this. Reload the page to see what you can do now.";
      case "not_found":
        return "That token is already gone. The list has been refreshed.";
      default:
        break;
    }
  }
  return failureText(error);
}

/** What to say when leaving the workspace failed, by the error's code (a wrong password is
 * answered on its field, not here). */
export function leaveFailureText(error: unknown): string {
  if (error instanceof ApiError) {
    switch (error.code) {
      case "owner_protected":
        return "The Owner cannot leave. Transfer ownership to an Admin first.";
      case "not_found":
      case "removed":
        return "You are no longer a member of this workspace. Reload the page.";
      default:
        break;
    }
  }
  return failureText(error);
}

/** Why an export failed, for the audit log. */
export function exportFailureText(error: unknown): string {
  if (error instanceof ApiError && error.code === "forbidden") {
    return "The server refused the export. Your role may have changed; reload the page and try again.";
  }
  return accountFailureText(error);
}
