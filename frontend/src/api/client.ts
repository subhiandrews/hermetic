import type { Cause, FailedCurls, ResultsPage, RunCanary, RunCoverage, RunSummary, ServiceSummary, TestResult, TestStatus } from "./types";

/** The server answered, but not with success. `status` is the HTTP status; the message is ours. */
export class ApiError extends Error {
  readonly status: number;

  constructor(status: number) {
    super(status === 404 ? "not found" : `the server answered ${status}`);
    this.name = "ApiError";
    this.status = status;
  }
}

/** Page size of a results request: the server's default is 100, its largest 500. */
export const RESULT_LIMIT = 100;

const seg = encodeURIComponent;

async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(path, { headers: { Accept: "application/json" }, signal });
  if (!response.ok) throw new ApiError(response.status);
  return (await response.json()) as T;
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
