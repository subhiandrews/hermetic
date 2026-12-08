// The shapes the API sends, derived from schema.gen.ts (generated from docs/api/openapi.json by
// `npm run gen:api`, never edited). Only what the UI reads is named here; where the UI wants a
// field present that the schema marks optional (it has a default server-side), the alias says so.
import type { components } from "./schema.gen";

type Schemas = components["schemas"];

/** The server always sends fields that have a default (it never leaves them out), so the UI reads
 * them as present; the schema marks them optional because a record may omit them on the way in. */
type Present<T, K extends keyof T> = Omit<T, K> & { [P in K]-?: Exclude<T[P], undefined> };

export type TestStatus = Schemas["ResultSummary"]["status"];
export type Cause = NonNullable<Schemas["ResultSummary"]["cause"]>;

export type RunSummary = Present<Schemas["RunSummary"], "service" | "service_version">;

export interface ServiceSummary extends Omit<Schemas["ServiceSummary"], "latest" | "recent"> {
  latest: RunSummary;
  recent: RunSummary[]; // newest first, the first is `latest`
}

export type ResultSummary = Present<
  Schemas["ResultSummary"],
  | "cause"
  | "cause_detail"
  | "cause_operation"
  | "cause_status"
  | "cause_signature"
  | "trace_id"
  | "started_at"
  | "finished_at"
>;
export type StatusCounts = Required<Schemas["StatusCounts"]>;
export interface ResultsPage extends Omit<Schemas["ResultsPage"], "items" | "counts"> {
  items: ResultSummary[];
  counts: StatusCounts;
}
export type FailedCurl = Schemas["FailedCurl"];
export type FailedCurls = Schemas["FailedCurls"];
export type Exchange = Schemas["Exchange"];
export type LogExcerpt = Schemas["LogExcerpt"];
export type TestResult = Schemas["TestResult"];

/** One kind of thing the spec declares, and how much of it the run exercised. `covered` +
 * `unknown` + the uncovered items (listed and omitted) make up `total`. */
export type CoverageAxis = Schemas["Axis"];
export type SpecCoverage = Schemas["SpecCoverage"];
export type FileCoverage = Schemas["FileCoverage"];
export type CodeCoverage = Present<Schemas["CodeCoverage"], "lines_covered" | "lines_total">;

/** What a run covered, one field per kind; a field is null when the run recorded none of it, and
 * `code` is absent from an older server's reply. */
export interface RunCoverage {
  spec: SpecCoverage | null;
  code?: CodeCoverage | null;
}

export type CanaryBreak = Schemas["CanaryBreak"];
export type CanaryProbe = Schemas["CanaryProbeReport"];
export type CanaryReport = Present<Schemas["CanaryReport"], "canaries">;
/** `canary` is null when the run recorded none (`--no-canary`, or an older run). */
export interface RunCanary {
  canary: CanaryReport | null;
}

// Accounts (the routes under /api/auth).
export type AuthStatus = Schemas["AuthStatus"];
export type Me = Schemas["Me"];
export type Message = Schemas["Message"];

// Members and invitations (the routes under /api/members and /api/invitations).
export type Member = Schemas["MemberOut"];
export type Invitation = Schemas["InvitationOut"];
export type MembersList = Schemas["MembersOut"];
export type InvitationPreview = Schemas["InvitationPreviewOut"];
/** The roles an invitation or a role change may carry: never Owner, which only a transfer grants. */
export type GrantableRole = Invitation["role"];

// Account page and audit trail.
export type AuditEvent = Schemas["AuditEventOut"];
export type AuditPage = Schemas["AuditPageOut"];
export type Token = Schemas["TokenOut"];
export type TokenList = Schemas["TokensOut"];
export type TokenCreated = Schemas["TokenCreatedOut"];
export type LegacyToken = Schemas["LegacyTokenOut"];

// Load runs (the records of `hermetic load`). The server sends every field that has a default.
export type LoadSummary = Schemas["LoadSummary"];
export type LoadBucket = Required<Schemas["LoadBucket"]>;
export type LoadFinding = Required<Schemas["LoadFinding"]>;
export type LoadExemplar = Required<Schemas["LoadExemplar"]>;
export type ResourceSample = Required<Schemas["ResourceSample"]>;
export type LoadProfile = Required<Omit<Schemas["LoadProfile"], "slo">> & { slo: Required<Schemas["LoadSLO"]> };
export interface LoadRun
  extends Required<Omit<Schemas["LoadRun"], "profile" | "series" | "samples" | "findings" | "exemplars">> {
  profile: LoadProfile;
  series: LoadBucket[];
  samples: ResourceSample[];
  findings: LoadFinding[];
  exemplars: LoadExemplar[];
}
