// The shapes of src/hermetic/history/models.py as the API sends them. Only what the UI reads.

export type TestStatus = "passed" | "failed" | "error" | "skipped";
export type Cause = "unprotected" | "test" | "service" | "undocumented" | "schema" | "expectation";

export interface RunSummary {
  service: string;
  run_id: string;
  started_at: string;
  target: string;
  spec_hash: string | null;
  service_version: string | null;
  passed: number;
  failed: number;
  errors: number;
  skipped: number;
  added: number;
  modified: number;
  dropped: number;
}

export interface ServiceSummary {
  service: string;
  runs: number;
  latest: RunSummary;
  recent: RunSummary[]; // newest first, the first is `latest`
}

export interface ResultSummary {
  position: number;
  test_id: string;
  operation_id: string | null;
  status: TestStatus;
  duration_ms: number;
  message: string | null;
  cause: Cause | null;
  cause_detail: string | null;
  cause_operation: string | null;
  cause_status: number | null;
  cause_signature: string | null;
  trace_id: string | null;
  started_at: string | null;
  finished_at: string | null;
}

export interface StatusCounts {
  passed: number;
  failed: number;
  error: number;
  skipped: number;
}

export interface ResultsPage {
  items: ResultSummary[];
  total: number;
  offset: number;
  limit: number;
  counts: StatusCounts;
}

export interface FailedCurl {
  test_id: string;
  cause: Cause | null;
  curl: string;
}

export interface FailedCurls {
  items: FailedCurl[];
  total: number;
  truncated: boolean;
}

export interface Exchange {
  method: string;
  url: string;
  request_headers: Record<string, string>;
  request_body: string | null;
  request_body_complete?: boolean;
  anonymous?: boolean;
  identity?: string | null;
  status_code: number | null;
  response_headers: Record<string, string>;
  response_body: string | null;
  duration_ms: number;
  no_response?: string | null;
  sent_at?: string | null;
}

export interface LogExcerpt {
  source: string;
  text: string;
  truncated?: boolean;
  error?: string | null;
  marks?: { line: number; test_id: string }[];
}

export interface TestResult {
  test_id: string;
  operation_id: string | null;
  status: TestStatus;
  duration_ms: number;
  message: string | null;
  exchanges: Exchange[];
  curl: string | null;
  warnings?: string[];
  started_at?: string | null;
  finished_at?: string | null;
  logs?: LogExcerpt[];
  trace_id?: string | null;
  cause?: Cause | null;
  cause_detail?: string | null;
  cause_operation?: string | null;
  cause_status?: number | null;
  cause_signature?: string | null;
}
