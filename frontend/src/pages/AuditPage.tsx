import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { useRef, useState, type FormEvent } from "react";
import { audit, members, type AuditFilter, type ExportFormat } from "../api/client";
import { Alert, TextField, useFocusFirstError } from "../components/Form";
import { personName } from "../components/MemberDialogs";
import { ErrorNote, Loading } from "../components/Parts";
import { exportFailureText } from "../lib/accountText";
import { actorOf, detailPairs, filterOf, KNOWN_ACTIONS, NO_DRAFT, personOf, type AuditDraft } from "../lib/auditFilter";
import { saveBlob } from "../lib/download";
import { formatStarted, plural } from "../lib/format";
import { useTitle } from "../lib/useTitle";

/** Events per page; the server's default. "Load older events" asks for the next page. */
const PAGE = 50;

export function AuditPage() {
  useTitle("Audit log");
  const people = useQuery({ queryKey: ["members"], queryFn: ({ signal }) => members.list(signal) });
  const [draft, setDraft] = useState<AuditDraft>(NO_DRAFT);
  const [applied, setApplied] = useState<AuditFilter>({});
  const [problem, setProblem] = useState<{ field: "action" | "dates"; message: string } | null>(null);
  // A person picked from a row. A former member is not in the members list, so their name comes from the row.
  const [only, setOnly] = useState<{ id: number; label: string } | null>(null);
  const [attempt, setAttempt] = useState(0);
  const [exporting, setExporting] = useState<ExportFormat | null>(null);
  const [exportProblem, setExportProblem] = useState<string | null>(null);
  const [exported, setExported] = useState<string | null>(null);
  const form = useRef<HTMLFormElement>(null);
  useFocusFirstError(form, attempt);

  const events = useInfiniteQuery({
    queryKey: ["audit", applied],
    queryFn: ({ pageParam, signal }) => audit.list(applied, pageParam, PAGE, signal),
    initialPageParam: null as number | null,
    getNextPageParam: (last) => last.next_before,
  });

  function apply(event: FormEvent) {
    event.preventDefault();
    const result = filterOf(draft);
    if ("problem" in result) {
      setProblem({ field: result.field, message: result.problem });
      return setAttempt((count) => count + 1);
    }
    setProblem(null);
    setExported(null);
    setExportProblem(null);
    setApplied(result.filter);
  }

  /** Apply the form with its person set to `who` (or removed), as pressing Apply would: the table
   * and the form always agree, and an unapplied edit that does not validate is reported, not dropped. */
  function applyWith(person: { id: number; label: string } | null) {
    const next = { ...draft, person: person ? String(person.id) : "" };
    const result = filterOf(next);
    if ("problem" in result) {
      setProblem({ field: result.field, message: result.problem });
      return setAttempt((count) => count + 1);
    }
    setOnly(person);
    setDraft(next);
    setProblem(null);
    setExported(null);
    setExportProblem(null);
    setApplied(result.filter);
  }

  const removePerson = () => applyWith(null);

  function clear() {
    setOnly(null);
    setDraft(NO_DRAFT);
    setProblem(null);
    setExported(null);
    setExportProblem(null);
    setApplied({});
  }

  async function download(format: ExportFormat) {
    if (exporting) return;
    setExporting(format);
    setExported(null);
    setExportProblem(null);
    try {
      saveBlob(await audit.export(applied, format), `hermetic-audit.${format}`);
      setExported(`Exported every event that matches the filters as ${format.toUpperCase()}. The export is itself in the log.`);
    } catch (failure) {
      setExportProblem(exportFailureText(failure));
    } finally {
      setExporting(null);
    }
  }

  const rows = events.data?.pages.flatMap((page) => page.events) ?? [];
  const filtered = Object.keys(applied).length > 0;
  const set = (field: keyof AuditDraft) => (event: { target: { value: string } }) => setDraft({ ...draft, [field]: event.target.value });
  const isMember = (id: string) => (people.data?.members ?? []).some((person) => String(person.user_id) === id);
  // Shown beside the picker while the chosen person is not one of its options.
  const chip = only && draft.person === String(only.id) && !isMember(draft.person) ? only : null;

  return (
    <>
      <div className="head-row">
        <div className="stack-6">
          <h1>Audit log</h1>
          <p className="muted">Everything that changed, newest first. Nobody can edit or delete an entry.</p>
        </div>
        <div className="head-actions">
          <button type="button" className="btn" disabled={exporting !== null} onClick={() => void download("csv")}>
            {exporting === "csv" ? "Exporting…" : "Export CSV"}
          </button>
          <button type="button" className="btn" disabled={exporting !== null} onClick={() => void download("json")}>
            {exporting === "json" ? "Exporting…" : "Export JSON"}
          </button>
        </div>
      </div>
      <div role="status">{exported ? <Alert kind="ok">{exported}</Alert> : null}</div>
      {exportProblem ? <Alert kind="bad">{exportProblem}</Alert> : null}

      <form ref={form} className="card filters" onSubmit={apply} noValidate aria-label="Filters">
        <div className="field">
          <label htmlFor="audit-person">Person</label>
          <select
            id="audit-person"
            className="input"
            value={draft.person}
            onChange={(event) => {
              // Keep a picked member's name, so they still have one if they are removed while this page is open.
              const picked = (people.data?.members ?? []).find((person) => String(person.user_id) === event.target.value);
              setOnly(picked ? { id: picked.user_id, label: personName(picked) } : null);
              set("person")(event);
            }}
          >
            <option value="">Anyone</option>
            {/* Whoever is selected but not a member (a former member from a row, or a picked member removed since)
                is a disabled option, so the picker never reads "Anyone" while the filter holds an id. Choosing
                "Anyone" is then a change; like any pick, it filters on Apply. */}
            {draft.person !== "" && !isMember(draft.person) ? (
              <option value={draft.person} disabled>
                {only && String(only.id) === draft.person ? only.label : `Person ${draft.person}`}
              </option>
            ) : null}
            {(people.data?.members ?? []).map((person) => (
              <option key={person.user_id} value={person.user_id}>
                {personName(person)}
              </option>
            ))}
          </select>
          {chip ? (
            <div className="filter-chip">
              <span className="wrap">Only {chip.label}</span>
              <button type="button" className="btn" aria-label={`Remove the person filter ${chip.label}`} onClick={removePerson}>
                Remove
              </button>
            </div>
          ) : null}
        </div>
        <TextField
          id="audit-action"
          label="Action"
          list="audit-actions"
          autoComplete="off"
          spellCheck={false}
          value={draft.action}
          onChange={set("action")}
          error={problem?.field === "action" ? problem.message : null}
        />
        <datalist id="audit-actions">
          {KNOWN_ACTIONS.map((action) => (
            <option key={action} value={action} />
          ))}
        </datalist>
        <TextField id="audit-from" label="From" type="date" value={draft.from} onChange={set("from")} />
        <TextField id="audit-to" label="To" type="date" value={draft.to} onChange={set("to")} />
        <div className="filters-actions">
          <button type="submit" className="btn btn-primary">
            Apply filters
          </button>
          <button type="button" className="btn" onClick={clear}>
            Clear
          </button>
        </div>
        {problem?.field === "dates" ? <Alert kind="bad">{problem.message}</Alert> : null}
      </form>

      {events.isPending ? <Loading what="the audit log" /> : null}
      {events.isError && !events.isFetchingNextPage && rows.length === 0 ? (
        <ErrorNote error={events.error} what="the audit log" onRetry={() => void events.refetch()} />
      ) : null}

      {events.data ? (
        rows.length === 0 ? (
          <p className="muted">{filtered ? "No events match these filters." : "No events yet."}</p>
        ) : (
          <>
            <p className="muted" role="status">
              Showing {plural(rows.length, "event")}
              {events.hasNextPage ? ", newest first" : ""}.
            </p>
            <div className="card table-wrap">
              <table className="grid table-audit" aria-label="Audit events">
                <thead>
                  <tr>
                    <th scope="col">When</th>
                    <th scope="col">Person</th>
                    <th scope="col">Action</th>
                    <th scope="col">Target</th>
                    <th scope="col">Details</th>
                    <th scope="col">Source IP</th>
                  </tr>
                </thead>
                <tbody>
                  {rows.map((event) => {
                    const who = personOf(event);
                    return (
                    <tr key={event.id}>
                      <td className="nowrap">
                        <time dateTime={event.at} title={event.at}>
                          {formatStarted(event.at)}
                        </time>
                      </td>
                      <td>
                        <span className="wrap">{actorOf(event)}</span>
                        {event.actor_name && event.actor_email ? <span className="small muted wrap d-block">{event.actor_email}</span> : null}
                        {who ? (
                          <button
                            type="button"
                            className="btn btn-only"
                            aria-label={`Only this person: ${actorOf(event)}`}
                            onClick={() => applyWith(who)}
                          >
                            Only this person
                          </button>
                        ) : null}
                      </td>
                      <td>
                        <code>{event.action}</code>
                      </td>
                      <td className="wrap">{event.target ?? <span className="muted">None</span>}</td>
                      <td>
                        {Object.keys(event.detail).length === 0 ? (
                          <span className="muted">None</span>
                        ) : (
                          <ul className="detail-list small">
                            {detailPairs(event.detail).map((pair) => (
                              <li key={pair} className="wrap">
                                {pair}
                              </li>
                            ))}
                          </ul>
                        )}
                      </td>
                      <td className="muted wrap">{event.source_ip ?? "None"}</td>
                    </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
            {events.isFetchNextPageError ? (
              <Alert kind="bad">Could not load older events. Try again.</Alert>
            ) : null}
            {events.hasNextPage ? (
              <div>
                <button type="button" className="btn" disabled={events.isFetchingNextPage} onClick={() => void events.fetchNextPage()}>
                  {events.isFetchingNextPage ? "Loading…" : "Load older events"}
                </button>
              </div>
            ) : (
              <p className="small muted">That is every event{filtered ? " that matches" : ""}.</p>
            )}
          </>
        )
      ) : null}
    </>
  );
}
