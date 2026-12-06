import type { TestStatus } from "../api/types";
import { causeTag } from "../lib/causes";
import { ROLE_LABEL, type Role } from "../lib/roles";
import { CheckIcon, CrossIcon, DashIcon } from "./Icons";

/** A run's or service's state as a pill: icon and word, so colour is never the only signal. */
export function StatePill({ failing, words }: { failing: boolean; words: [string, string] }) {
  return failing ? (
    <span className="pill pill-fail">
      <CrossIcon />
      {words[0]}
    </span>
  ) : (
    <span className="pill pill-pass">
      <CheckIcon />
      {words[1]}
    </span>
  );
}

export const SERVICE_WORDS: [string, string] = ["Failing", "Passing"];
export const RUN_WORDS: [string, string] = ["Failed", "Passed"];

const STATUS_LABEL: Record<TestStatus, string> = {
  passed: "Passed",
  failed: "Failed",
  error: "Error",
  skipped: "Skipped",
};

/** The round status mark on a result row; the label is read by screen readers. */
export function StatusDot({ status }: { status: TestStatus }) {
  const kind = status === "passed" ? "pass" : status === "skipped" ? "skip" : "fail";
  return (
    <span className={`dot dot-${kind}`} role="img" aria-label={STATUS_LABEL[status]}>
      {kind === "pass" ? <CheckIcon size={13} /> : kind === "skip" ? <DashIcon size={13} /> : <CrossIcon size={13} />}
    </span>
  );
}

export function statusLabel(status: TestStatus): string {
  return STATUS_LABEL[status];
}

export function CauseTag({ cause }: { cause: string | null | undefined }) {
  return cause ? <span className="tag">{causeTag(cause)}</span> : null;
}

const ROLE_CLASS: Record<Role, string> = {
  owner: "badge-owner",
  admin: "badge-admin",
  developer: "badge-dev",
  viewer: "badge-viewer",
};

/** A role as a word in a badge: never colour alone. */
export function RoleBadge({ role }: { role: Role }) {
  return <span className={`badge ${ROLE_CLASS[role]}`}>{ROLE_LABEL[role]}</span>;
}
