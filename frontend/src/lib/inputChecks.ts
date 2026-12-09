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

/** What happened to a bad request, in the words a bundle of them is headed with. */
function outcome(item: ResultSummary): string {
  if (item.cause_status === null) return "got no answer";
  const accepted = item.message?.includes("the bad request was accepted") ?? false;
  return `${accepted ? "accepted with" : "answered"} ${item.cause_status}`;
}

/**
 * Failed input checks of one operation that ended the same way, put together: one fault often
 * refuses many bad requests alike. Everything else stays as it is, and the order is kept (a
 * bundle stands where its first result was). A lone input check is not bundled.
 */
export function bundleInputChecks(items: ResultSummary[]): Entry[] {
  const keyOf = (item: ResultSummary): string | null => {
    const failed = item.status === "failed" || item.status === "error";
    if (!failed || !BAD_REQUEST.test(item.test_id)) return null;
    return JSON.stringify([item.operation_id, outcome(item)]);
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
    const label = `${list.length} bad requests ${outcome(item)}`;
    return [{ bundle: { key, label, operation: item.operation_id, items: list } }];
  });
}
