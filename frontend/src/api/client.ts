import type {
  AuthStatus,
  Cause,
  FailedCurls,
  Me,
  Message,
  GrantableRole,
  ResultsPage,
  RunCanary,
  RunCoverage,
  RunSummary,
  ServiceSummary,
  AuditPage,
  Invitation,
  InvitationPreview,
  LegacyToken,
  TokenCreated,
  TokenList,
  Member,
  MembersList,
  TestResult,
  TestStatus,
} from "./types";

/** What went wrong, named by us from the status and the server's wording. The server sends only a
 * status and a `detail` text, no machine code; `codeOf` is the one place that reads the wording. */
export type ApiErrorCode =
  | "unauthorized"
  | "csrf"
  | "forbidden"
  | "unverified"
  | "removed"
  | "setup_code"
  | "registration_closed"
  | "no_accounts"
  | "not_found"
  | "bad_link"
  | "validation"
  | "throttled"
  | "busy"
  | "no_mail"
  | "owner_protected"
  | "wrong_password"
  | "not_an_admin"
  | "already_member"
  | "conflict"
  | "unknown";

/** One problem of a 422: the field it is about (the last place in the server's `loc`) and why. */
export interface FieldProblem {
  field: string;
  message: string;
}

const DETAIL_CODES: [string, ApiErrorCode][] = [
  ["missing or wrong CSRF token", "csrf"],
  ["verify your email first", "unverified"],
  ["this account is no longer a member", "removed"],
  ["the setup code is wrong", "setup_code"],
  ["registration is closed", "registration_closed"],
  ["accounts are not configured", "no_accounts"],
  ["the server is busy", "busy"],
  ["this server cannot send email", "no_mail"],
  ["the Owner cannot be changed or removed", "owner_protected"],
  ["Owner is granted only by", "owner_protected"],
  ["the current password is wrong", "wrong_password"],
  ["ownership can only go to an Admin", "not_an_admin"],
];

function codeOf(status: number, detail: string | null): ApiErrorCode {
  const named = DETAIL_CODES.find(([start]) => detail?.startsWith(start));
  if (named) return named[1];
  if (status === 409 && detail?.endsWith(" is already a member")) return "already_member";
  if (status === 409) return "conflict";
  if (status === 401) return "unauthorized";
  if (status === 400) return "bad_link";
  if (status === 403) return "forbidden";
  if (status === 404) return "not_found";
  if (status === 422) return "validation";
  if (status === 429) return "throttled";
  return "unknown";
}

function problemsOf(detail: unknown[]): FieldProblem[] {
  return detail.flatMap((item) => {
    if (typeof item !== "object" || item === null) return [];
    const { loc, msg } = item as { loc?: unknown; msg?: unknown };
    const field = Array.isArray(loc) ? loc[loc.length - 1] : undefined;
    return typeof field === "string" && typeof msg === "string" ? [{ field, message: msg }] : [];
  });
}

/** The server answered, but not with success. `status` is the HTTP status; the message is ours. */
export class ApiError extends Error {
  readonly status: number;
  /** The server's `detail` text when it is a string (a reason written for the person, never data). */
  readonly detail: string | null;
  readonly code: ApiErrorCode;
  /** The problems of a 422, by field. */
  readonly problems: FieldProblem[];
  /** Seconds the server asked the client to wait (`Retry-After`), if it did. */
  readonly retryAfter: number | null;

  constructor(status: number, detail: unknown = null, retryAfter: number | null = null) {
    super(status === 404 ? "not found" : `the server answered ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.detail = typeof detail === "string" ? detail : null;
    this.problems = Array.isArray(detail) ? problemsOf(detail) : [];
    this.retryAfter = retryAfter;
    this.code = codeOf(status, this.detail);
  }
}

/** Page size of a results request: the server's default is 100, its largest 500. */
export const RESULT_LIMIT = 100;

const seg = encodeURIComponent;

export const CSRF_COOKIE = "hermetic_csrf";
export const CSRF_HEADER = "X-CSRF-Token";
const SIGN_IN_PATH = "/api/auth/sign-in";

/** The CSRF token the server put in its (script-readable) cookie, to be sent back in a header. */
export function csrfToken(): string | null {
  for (const part of document.cookie.split(";")) {
    const [name, ...value] = part.trim().split("=");
    if (name === CSRF_COOKIE && value.length > 0) {
      try {
        return decodeURIComponent(value.join("="));
      } catch {
        return null; // a malformed value (not one the server set): send no token rather than throw
      }
    }
  }
  return null;
}

let onUnauthorized: (() => void) | null = null;

/** Called when a request other than a sign-in attempt is answered 401. The session layer sets it. */
export function setUnauthorizedHandler(handler: (() => void) | null): void {
  onUnauthorized = handler;
}

async function failure(response: Response): Promise<ApiError> {
  let detail: unknown = null;
  try {
    detail = ((await response.json()) as { detail?: unknown }).detail ?? null;
  } catch {
    // Not JSON (a proxy's page): the status alone says what happened.
  }
  const wait = Number(response.headers.get("Retry-After"));
  return new ApiError(response.status, detail, Number.isFinite(wait) && wait > 0 ? wait : null);
}

/** The status route hands out the CSRF cookie when the browser has none. */
async function refreshCsrf(): Promise<void> {
  try {
    await fetch("/api/auth/status", { credentials: "same-origin", headers: { Accept: "application/json" } });
  } catch {
    // The request that needed the token fails by itself, with its own error.
  }
}

/** Expire the CSRF cookie so the status route hands out a new one: it sets the cookie only when the
 * browser has none, so a refresh alone never replaces a value the server will not accept. */
function forgetCsrf(): void {
  document.cookie = `${CSRF_COOKIE}=; Max-Age=0; Path=/`;
}

async function send(method: string, path: string, body: unknown, signal?: AbortSignal): Promise<Response> {
  const unsafe = method !== "GET";
  const attempt = (): Promise<Response> => {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (body !== undefined) headers["Content-Type"] = "application/json";
    const token = unsafe ? csrfToken() : null;
    if (token) headers[CSRF_HEADER] = token;
    return fetch(path, {
      method,
      headers,
      credentials: "same-origin",
      body: body === undefined ? undefined : JSON.stringify(body),
      signal,
    });
  };
  if (unsafe && !csrfToken()) await refreshCsrf();
  let response = await attempt();
  if (unsafe && response.status === 403 && (await failure(response.clone())).code === "csrf") {
    // A missing or unusable double-submit token: drop the cookie, get a fresh one and try once more.
    // Any other 403 is answered as it is.
    forgetCsrf();
    await refreshCsrf();
    response = await attempt();
  }
  if (!response.ok) {
    const error = await failure(response);
    if (response.status === 401 && path !== SIGN_IN_PATH) onUnauthorized?.();
    throw error;
  }
  return response;
}

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return (await (await send("GET", path, undefined, signal)).json()) as T;
}

async function post<T>(path: string, body: unknown = {}): Promise<T> {
  return (await (await send("POST", path, body)).json()) as T;
}

async function patch<T>(path: string, body: unknown): Promise<T> {
  return (await (await send("PATCH", path, body)).json()) as T;
}

async function put<T>(path: string, body: unknown): Promise<T> {
  return (await (await send("PUT", path, body)).json()) as T;
}

async function del<T>(path: string): Promise<T> {
  return (await (await send("DELETE", path, undefined)).json()) as T;
}

export interface ResultsQuery {
  statuses?: TestStatus[];
  cause?: Cause;
  limit?: number;
  offset?: number;
}

export function resultsUrl(service: string, runId: string, query: ResultsQuery): string {
  const params = new URLSearchParams();
  for (const status of query.statuses ?? []) params.append("status", status);
  if (query.cause) params.set("cause", query.cause);
  params.set("limit", String(query.limit ?? RESULT_LIMIT));
  params.set("offset", String(query.offset ?? 0));
  return `/api/services/${seg(service)}/runs/${seg(runId)}/results?${params}`;
}

export const api = {
  services: (signal?: AbortSignal) => get<ServiceSummary[]>("/api/services", signal),
  runs: (service: string, signal?: AbortSignal) =>
    get<RunSummary[]>(`/api/services/${seg(service)}/runs`, signal),
  results: (service: string, runId: string, query: ResultsQuery, signal?: AbortSignal) =>
    get<ResultsPage>(resultsUrl(service, runId, query), signal),
  result: (service: string, runId: string, testId: string, signal?: AbortSignal) =>
    get<TestResult>(`/api/services/${seg(service)}/runs/${seg(runId)}/results/${seg(testId)}`, signal),
  coverage: (service: string, runId: string, signal?: AbortSignal) =>
    get<RunCoverage>(`/api/services/${seg(service)}/runs/${seg(runId)}/coverage`, signal),
  canary: (service: string, runId: string, signal?: AbortSignal) =>
    get<RunCanary>(`/api/services/${seg(service)}/runs/${seg(runId)}/canary`, signal),
  curls: (service: string, runId: string, cause?: Cause, signal?: AbortSignal) =>
    get<FailedCurls>(
      `/api/services/${seg(service)}/runs/${seg(runId)}/curls${cause ? `?cause=${cause}` : ""}`,
      signal,
    ),
};

export interface RegisterBody {
  email: string;
  password: string;
  workspace: string;
  setup_code: string;
}

/** The account routes. Passwords travel only in a JSON body, never in a URL. */
export const auth = {
  status: (signal?: AbortSignal) => get<AuthStatus>("/api/auth/status", signal),
  session: (signal?: AbortSignal) => get<Me>("/api/auth/session", signal),
  register: (body: RegisterBody) => post<Message>("/api/auth/register", body),
  verifyEmail: (token: string) => post<Message>("/api/auth/verify-email", { token }),
  resendVerification: (email: string) => post<Message>("/api/auth/resend-verification", { email }),
  signIn: (email: string, password: string) => post<Me>(SIGN_IN_PATH, { email, password }),
  signOut: () => post<Message>("/api/auth/sign-out"),
  requestReset: (email: string) => post<Message>("/api/auth/password-reset", { email }),
  confirmReset: (token: string, password: string) =>
    post<Message>("/api/auth/password-reset/confirm", { token, password }),
};

/** The routes under /api/members and /api/invitations. The people routes need Admin or Owner; the
 * invitation preview and acceptance are public (the token travels in the body, never in a URL). */
export const members = {
  list: (signal?: AbortSignal) => get<MembersList>("/api/members", signal),
  changeRole: (userId: number, role: GrantableRole) => patch<Member>(`/api/members/${userId}`, { role }),
  remove: (userId: number) => del<Message>(`/api/members/${userId}`),
  transferOwnership: (userId: number, password: string) =>
    post<Message>("/api/members/transfer-ownership", { user_id: userId, password }),
  invite: (emails: string[], role: GrantableRole) =>
    post<{ invitations: Invitation[] }>("/api/invitations", { emails, role }),
  resend: (id: number) => post<Invitation>(`/api/invitations/${id}/resend`),
  revoke: (id: number) => del<Message>(`/api/invitations/${id}`),
  previewInvitation: (token: string) => post<InvitationPreview>("/api/invitations/preview", { token }),
  acceptInvitation: (token: string, name: string, password: string) =>
    post<Me>("/api/invitations/accept", { token, name, password }),
};

/** What the audit list and export filter by. Dates are ISO date-times; empty fields are left out. */
export interface AuditFilter {
  person?: number;
  action?: string;
  since?: string;
  until?: string;
}

function auditQuery(filter: AuditFilter, extra: Record<string, string> = {}): string {
  const params = new URLSearchParams();
  if (filter.person !== undefined) params.set("person", String(filter.person));
  if (filter.action) params.set("action", filter.action);
  if (filter.since) params.set("since", filter.since);
  if (filter.until) params.set("until", filter.until);
  for (const [name, value] of Object.entries(extra)) params.set(name, value);
  const text = params.toString();
  return text ? `?${text}` : "";
}

export type ExportFormat = "csv" | "json";

/** The audit trail (Admin and Owner). The export is fetched from the page itself, so the server sees a
 * same-origin request (it refuses one a browser says comes from another site), and the file is built
 * from the reply: a failure is shown in words instead of being saved as a file. */
export const audit = {
  list: (filter: AuditFilter, before: number | null, limit: number, signal?: AbortSignal) =>
    get<AuditPage>(
      `/api/audit${auditQuery(filter, { limit: String(limit), ...(before === null ? {} : { before: String(before) }) })}`,
      signal,
    ),
  export: async (filter: AuditFilter, format: ExportFormat): Promise<Blob> =>
    (await send("GET", `/api/audit/export${auditQuery(filter, { format })}`, undefined)).blob(),
};

/** The signed-in person's own account: password and personal API tokens. Secrets travel only in
 * a JSON body (a password) or a reply (a token's secret, once), never in a URL. */
export const account = {
  changePassword: (currentPassword: string, newPassword: string) =>
    post<Message>("/api/account/password", { current_password: currentPassword, new_password: newPassword }),
  tokens: (signal?: AbortSignal) => get<TokenList>("/api/tokens", signal),
  createToken: (name: string) => post<TokenCreated>("/api/tokens", { name }),
  revokeToken: (id: number) => del<Message>(`/api/tokens/${id}`),
  legacyToken: (signal?: AbortSignal) => get<LegacyToken>("/api/settings/legacy-token", signal),
  setLegacyToken: (enabled: boolean) => put<LegacyToken>("/api/settings/legacy-token", { enabled }),
};
