import { render } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { vi } from "vitest";
import { codeOfStatus, type ApiErrorCode } from "../api/errorCodes";
import { App, makeQueryClient } from "../App";
import type { Role } from "../lib/roles";
import type {
  AuthStatus,
  CanaryProbe,
  CanaryReport,
  CoverageAxis,
  FailedCurls,
  Me,
  RunCoverage,
  SpecCoverage,
  ResultSummary,
  ResultsPage,
  RunSummary,
  ServiceSummary,
  StatusCounts,
  TestResult,
} from "../api/types";

export function run(overrides: Partial<RunSummary> = {}): RunSummary {
  return {
    service: "petclinic",
    run_id: "20261202T094210Z-a3f9c1",
    started_at: "2026-12-02T09:42:10+00:00",
    target: "http://petclinic:8080",
    spec_hash: null,
    service_version: "3.2.1",
    passed: 84,
    failed: 6,
    errors: 0,
    skipped: 2,
    added: 0,
    modified: 0,
    dropped: 0,
    ...overrides,
  };
}

export function service(name: string, runs: RunSummary[]): ServiceSummary {
  const first = runs[0] as RunSummary;
  return { service: name, runs: runs.length, latest: first, recent: runs };
}

export function result(overrides: Partial<ResultSummary> = {}): ResultSummary {
  return {
    position: 0,
    test_id: "test_api.py::test_one",
    operation_id: "getOwner",
    status: "failed",
    duration_ms: 182,
    message: "assert 500 == 200",
    cause: "service",
    cause_detail: null,
    cause_operation: null,
    cause_status: null,
    cause_signature: null,
    trace_id: null,
    started_at: null,
    finished_at: null,
    ...overrides,
  };
}

export function page(
  items: ResultSummary[],
  counts: Partial<StatusCounts> = {},
  extra: Partial<ResultsPage> = {},
): ResultsPage {
  return {
    items,
    total: items.length,
    offset: 0,
    limit: 100,
    counts: { passed: 0, failed: 0, error: 0, skipped: 0, ...counts },
    ...extra,
  };
}

export function detail(overrides: Partial<TestResult> = {}): TestResult {
  return {
    test_id: "test_api.py::test_one",
    operation_id: "getOwner",
    status: "failed",
    duration_ms: 182,
    message: "assert 500 == 200",
    exchanges: [
      {
        method: "GET",
        url: "http://petclinic:8080/owners/7",
        request_headers: { Accept: "application/json" },
        request_body: null,
        status_code: 500,
        response_headers: { "Content-Type": "text/html" },
        response_body: "<b>boom</b>",
        duration_ms: 182,
      },
    ],
    curl: "curl -X GET 'http://petclinic:8080/owners/7'",
    ...overrides,
  };
}

export const curls = (items: { test_id: string; curl: string; cause?: ResultSummary["cause"] }[], truncated = false): FailedCurls => ({
  items: items.map((item) => ({ cause: null, ...item })),
  total: items.length,
  truncated,
});

export function axis(overrides: Partial<CoverageAxis> = {}): CoverageAxis {
  return { covered: 0, total: 0, ...overrides };
}

/** A run's coverage with every axis empty unless overridden. */
export function coverage(spec: Partial<SpecCoverage> | null = {}): RunCoverage {
  if (spec === null) return { spec: null };
  return {
    spec: {
      operations: axis(),
      responses: axis(),
      parameters: axis(),
      body_fields: axis(),
      security: axis(),
      ...spec,
    },
  };
}

/** A canary that watched and never failed, unless overridden. */
export function probe(overrides: Partial<CanaryProbe> = {}): CanaryProbe {
  return { kind: "strict", state: "watched", operation: "GET /owners", probes: 12, ...overrides };
}

export function canary(report: Partial<CanaryReport> | null = {}): { canary: CanaryReport | null } {
  return { canary: report === null ? null : { canaries: [probe()], ...report } };
}

type Handler = (url: URL, init?: RequestInit) => unknown;

/** What one stubbed request carried: the method, the path, its headers (names lower-cased) and its JSON body. */
export interface Sent {
  method: string;
  path: string;
  headers: Record<string, string>;
  body: unknown;
}

/** Stub `fetch`: the longest matching route answers with JSON, else a 404. A key matches as a
 * path prefix, or exactly when it ends with "$". */
export function stubApi(routes: Record<string, Handler>) {
  const calls: string[] & { sent: Sent[] } = Object.assign([] as string[], { sent: [] as Sent[] });
  const fetchMock = vi.fn((input: RequestInfo | URL, init?: RequestInit) => {
    const url = new URL(String(input), "http://localhost");
    calls.push(url.pathname + url.search);
    const headers = Object.fromEntries(Object.entries((init?.headers ?? {}) as Record<string, string>).map(([k, v]) => [k.toLowerCase(), v]));
    calls.sent.push({
      method: init?.method ?? "GET",
      path: url.pathname + url.search,
      headers,
      body: typeof init?.body === "string" ? JSON.parse(init.body) : undefined,
    });
    const key = Object.keys(routes)
      .sort((a, b) => b.length - a.length)
      .find((route) => (route.endsWith("$") ? url.pathname === route.slice(0, -1) : url.pathname.startsWith(route)));
    if (!key) return Promise.resolve(new Response("{}", { status: 404 }));
    const body = (routes[key] as Handler)(url, init);
    if (body instanceof Response) return Promise.resolve(body);
    return Promise.resolve(new Response(JSON.stringify(body), { status: 200 }));
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

export function renderApp(path: string) {
  const client = makeQueryClient();
  client.setDefaultOptions({ queries: { retry: false, staleTime: 0 } });
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App client={client} />
    </MemoryRouter>,
  );
}

/** The server's answer to a refused request: a status, the detail it sends and the `code` beside it.
 * Without a code of its own the answer carries the generic code of its status, as the server's does;
 * pass `null` as the code for an answer without one (an older server, a proxy's page). The third
 * argument is the response headers, or the code when there are none. */
export function refused(
  status: number,
  detail: unknown,
  headers: Record<string, string> | ApiErrorCode = {},
  code?: ApiErrorCode | null,
): Response {
  if (typeof headers === "string" && code !== undefined) throw new Error("refused(): pass the code once, as the third or the fourth argument");
  const [sentHeaders, named] = typeof headers === "string" ? [{}, headers] : [headers, code];
  const body = named === null ? { detail } : { detail, code: named ?? codeOfStatus(status) };
  return new Response(JSON.stringify(body), { status, headers: sentHeaders });
}

export function me(role: Role, overrides: Partial<Me["user"]> = {}): Me {
  return {
    user: { id: 7, email: "dana@acme.example", name: "Dana Reyes", ...overrides },
    workspace: { id: 1, name: "Acme Payments" },
    role,
  };
}

/** What the server says about accounts, for each state a page can meet. */
export type Mode = Role | "signed-out" | "setup" | "no-accounts";

export function authRoutes(mode: Mode, status: Partial<AuthStatus> = {}): Record<string, Handler> {
  const base: AuthStatus = { accounts: true, setup: false, registration_open: false, email: true, signed_in: false };
  if (mode === "no-accounts") Object.assign(base, { accounts: false });
  else if (mode === "setup") Object.assign(base, { setup: true, registration_open: true });
  else if (mode !== "signed-out") Object.assign(base, { signed_in: true });
  const routes: Record<string, Handler> = { "/api/auth/status$": () => ({ ...base, ...status }) };
  if (mode !== "signed-out" && mode !== "setup" && mode !== "no-accounts") routes["/api/auth/session$"] = () => me(mode);
  return routes;
}

/** Set (or with null, remove) the CSRF cookie the server would have handed out. */
export function setCsrfCookie(value: string | null): void {
  document.cookie = value === null ? "hermetic_csrf=; Max-Age=0; path=/" : `hermetic_csrf=${value}; path=/`;
}
