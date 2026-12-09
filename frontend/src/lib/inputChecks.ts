import type { ResultSummary } from "../api/types";

// The generated input check tests, one per bad request (see input_checks.py).
const BAD_REQUEST = /(^|\/)test_input_check_[^/]*\.py::test_input_bad_request\[/;

export interface Bundle {
  key: string;
  label: string;
  operation: string | null;
  items: ResultSummary[];
}

export type Entry = { item: ResultSummary } | { bundle: Bundle };

// What the generated test says when it fails, or the client's error when no answer came.
const ANSWERED = /: the service answered (\d{3})/;
const ACCEPTED = /the bad request was accepted with (\d{3})/;
const NO_ANSWER = /^httpx\.\w+/;

/** What happened to a bad request, in the words a bundle of them is headed with; null when the
 * failure does not say (a login that failed before anything was sent, say). */
function outcome(item: ResultSummary): string | null {
  const message = item.message ?? "";
  const answered = ANSWERED.exec(message);
  if (answered) return `answered ${answered[1]}`;
  const accepted = ACCEPTED.exec(message);
  if (accepted) return `accepted with ${accepted[1]}`;
  return NO_ANSWER.test(message) ? "got no answer" : null;
}

/**
 * Failed input checks of one operation that ended the same way, put together: one fault often
 * refuses many bad requests alike. Ones with another cause, or another error in the service's
 * logs, stay apart. Everything else stays as it is, and the order is kept (a bundle stands where
 * its first result was). A lone input check is not bundled. `partial` says more results are
 * still to be loaded, so a count is only what has been seen.
 */
export function bundleInputChecks(items: ResultSummary[], partial = false): Entry[] {
  const keyOf = (item: ResultSummary): string | null => {
    const failed = item.status === "failed" || item.status === "error";
    if (!failed || !BAD_REQUEST.test(item.test_id)) return null;
    const ended = outcome(item);
    if (ended === null) return null;
    return JSON.stringify([item.operation_id, ended, item.cause, item.cause_signature]);
  };
  const alike = new Map<string, ResultSummary[]>();
  for (const item of items) {
    const key = keyOf(item);
    if (key === null) continue;
    const list = alike.get(key);
    if (list) list.push(item);
    else alike.set(key, [item]);
  }
  return items.flatMap((item): Entry[] => {
    const key = keyOf(item);
    const list = key === null ? undefined : alike.get(key);
    if (key === null || list === undefined || list.length < 2) return [{ item }];
    if (list[0] !== item) return [];
    const label = `${list.length} bad requests ${outcome(item)}${partial ? " so far" : ""}`;
    return [{ bundle: { key, label, operation: item.operation_id, items: list } }];
  });
}
