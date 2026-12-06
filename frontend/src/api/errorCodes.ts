import type { components } from "./schema.gen";

/** The server's `code` on every error answer: a closed set, from the OpenAPI document. */
export type ApiErrorCode = components["schemas"]["ErrorCode"];

/** The codes the dashboard knows, as a record over the schema's enum: a code added to the server
 * fails the type check here until it is listed, and `errorCodes.test.ts` compares the list with the
 * OpenAPI document. A code with nothing specific to say falls to the page's general failure text. */
export const ERROR_CODES: Record<ApiErrorCode, true> = {
  unauthenticated: true, // the session layer reacts to the 401 status itself
  forbidden: true,
  not_found: true,
  conflict: true,
  too_large: true,
  validation: true,
  throttled: true,
  unavailable: true,
  error: true,
  wrong_credentials: true,
  csrf: true,
  unverified: true,
  removed: true,
  setup_code: true,
  registration_closed: true,
  ingest_off: true, // only the run upload meets it, never the dashboard
  no_accounts: true,
  bad_link: true,
  busy: true,
  no_mail: true,
  wrong_password: true,
  owner_protected: true,
  not_an_admin: true,
  already_member: true,
  limit: true,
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
