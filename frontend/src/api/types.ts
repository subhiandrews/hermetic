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
  /** Share of the spec's operations the run sent a request to, 0 to 100; null or absent when
   * the run has no spec coverage (older runs, no spec). */
  operations_percent?: number | null;
  /** The same for the spec's documented (operation, status) pairs. */
  responses_percent?: number | null;
  /** Share of the service's code lines the run executed, 0 to 100, from the report the run was
   * given; null or absent without one (older runs, no --coverage, an unreadable report). */
  lines_percent?: number | null;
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

/** One kind of thing the spec declares, and how much of it the run exercised. `covered` +
 * `unknown` + the uncovered items (listed and omitted) make up `total`. */
export interface CoverageAxis {
  covered: number;
  total: number;
  unknown?: number;
  uncovered?: string[];
  uncovered_omitted?: number;
}

export interface SpecCoverage {
  operations: CoverageAxis;
  responses: CoverageAxis;
  parameters: CoverageAxis;
  parameters_by_location?: Record<string, CoverageAxis>;
  body_fields: CoverageAxis;
  security: CoverageAxis;
  undocumented?: string[];
  undocumented_omitted?: number;
}

/** The lines of one source file the run executed, as the service's own report counts them. */
export interface FileCoverage {
  path: string;
  lines_covered: number;
  lines_total: number;
}

/** How much of the service's own code ran, read from a report the service wrote. It shows that
 * code ran, not that a test checked what it did. `error` is why the report could not be read; the
 * counts are then zero. */
export interface CodeCoverage {
  source: string;
  tool?: string | null;
  lines_covered: number;
  lines_total: number;
  branches_covered?: number | null;
  branches_total?: number | null;
  files?: FileCoverage[];
  files_omitted?: number;
  error?: string | null;
}

/** What a run covered, one field per kind; a field is null when the run recorded none of it. */
export interface RunCoverage {
  spec: SpecCoverage | null;
  /** Absent from an older server's reply. */
  code?: CodeCoverage | null;
}

/** The test after which a canary first stopped answering. Attribution is by timing: the service
 * was healthy before this test and not after it, which is not proof that the test did it. */
export interface CanaryBreak {
  test_id: string;
  /** What the canary answered before it; null when it never answered healthy. */
  before: number | null;
  /** The first failing answer; null when none came. */
  after: number | null;
  detail: string;
  at?: string | null;
  tests_after?: number;
  recovered_after?: string | null;
}

/** What one canary saw: `strict` reads data that exists, `tolerant` asks for an id that cannot
 * exist and is healthy on any answer below 500. */
export interface CanaryProbe {
  kind: "strict" | "tolerant";
  state: "watched" | "unavailable";
  operation?: string | null;
  reason?: string | null;
  probes?: number;
  breaks?: CanaryBreak[];
  breaks_omitted?: number;
  tests_after_break?: number;
  /** Failures that answered again on the confirming request: not breaks, no test blamed. */
  transient?: number;
  note?: string | null;
}

export interface CanaryReport {
  canaries: CanaryProbe[];
  fails_run?: boolean;
}

/** `canary` is null when the run recorded none (`--no-canary`, or an older run). */
export interface RunCanary {
  canary: CanaryReport | null;
}
