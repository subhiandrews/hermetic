import type { components } from "./schema.gen";

/** The server's `code` on every error answer: a closed set, from the OpenAPI document. */
export type ApiErrorCode = components["schemas"]["ErrorCode"];

/** How the dashboard treats each code the server can send. `handled`: some page or text table says
 * something specific for it. `generic`: nothing special, the page's general failure text applies.
 * Written as a record over the schema's enum, so a code added to the server fails the type check
 * here until it is listed (and `errorCodes.test.ts` compares the list with the OpenAPI document). */
export const ERROR_CODES: Record<ApiErrorCode, "handled" | "generic"> = {
  unauthenticated: "generic", // the session layer reacts to the 401 status itself
  forbidden: "handled",
  not_found: "handled",
  conflict: "handled",
  too_large: "generic",
  validation: "handled",
  throttled: "handled",
  unavailable: "generic",
  error: "generic",
  wrong_credentials: "handled",
  csrf: "handled",
  unverified: "handled",
  removed: "handled",
  setup_code: "handled",
  registration_closed: "handled",
  ingest_off: "generic", // only the run upload meets it, never the dashboard
  no_accounts: "handled",
  bad_link: "handled",
  busy: "handled",
  no_mail: "handled",
  wrong_password: "handled",
  owner_protected: "handled",
  not_an_admin: "handled",
  already_member: "handled",
  limit: "handled",
};

/** The generic code of a status, for an answer that carries no (known) code: an older server or a
 * proxy's page. The same table the server uses for a status it has nothing more specific for. */
export function codeOfStatus(status: number): ApiErrorCode {
  switch (status) {
    case 401:
      return "unauthenticated";
    case 403:
      return "forbidden";
    case 404:
      return "not_found";
    case 409:
      return "conflict";
    case 413:
      return "too_large";
    case 422:
      return "validation";
    case 429:
      return "throttled";
    case 503:
      return "unavailable";
    default:
      return "error";
  }
}
