import type { Cause, ResultSummary } from "../api/types";

export interface CauseWords {
  title: string;
  description: string;
}

/** Why a test did not pass, in words: the heading of a group on the run page. */
export const CAUSES: Record<Cause, CauseWords> = {
  unprotected: {
    title: "Security findings",
    description: "A protected operation answered without the run's credential",
  },
  service: {
    title: "Service errors",
    description: "The service itself misbehaved, for example a 5xx or a dropped connection",
  },
  test: {
    title: "Tests that could not set up",
    description: "A setup request the test depends on was refused",
  },
  undocumented: {
    title: "Undocumented statuses",
    description: "The service answered with a status the spec does not declare",
  },
  schema: {
    title: "Schema mismatches",
    description: "A response body broke its declared schema",
  },
  expectation: {
    title: "Unmet expectations",
    description: "The response differed from what the spec promises",
  },
};

export const UNKNOWN_CAUSE: CauseWords = {
  title: "Other failures",
  description: "No cause could be told from the requests",
};

/** The short word a row carries ("schema"), as in the design. */
export const CAUSE_TAG: Record<Cause, string> = {
  unprotected: "security",
  service: "service",
  test: "setup",
  undocumented: "undocumented",
  schema: "schema",
  expectation: "expectation",
};

// Listed first whatever its size, as FIRST_CAUSE in history/models.py: a security finding.
const FIRST_CAUSE: Cause = "unprotected";

export interface CauseGroup {
  cause: Cause | null;
  words: CauseWords;
  items: ResultSummary[];
}

/** Results grouped by cause: the security finding first, then the largest group, none last. */
export function groupByCause(items: ResultSummary[]): CauseGroup[] {
  const byCause = new Map<Cause | null, ResultSummary[]>();
  for (const item of items) {
    const list = byCause.get(item.cause);
    if (list) list.push(item);
    else byCause.set(item.cause, [item]);
  }
  const rank = (cause: Cause | null) => (cause === FIRST_CAUSE ? 0 : cause === null ? 2 : 1);
  return [...byCause.entries()]
    .map(([cause, list]) => ({ cause, words: cause ? CAUSES[cause] : UNKNOWN_CAUSE, items: list }))
    .sort((a, b) => rank(a.cause) - rank(b.cause) || b.items.length - a.items.length);
}
