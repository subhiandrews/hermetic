import { useRunCanary } from "../api/hooks";
import type { CanaryBreak, CanaryProbe, CanaryReport } from "../api/types";
import { plural } from "../lib/format";
import { ErrorNote } from "./Parts";

type Verdict = "break" | "healthy" | "not-run";

const TITLES: Record<CanaryProbe["kind"], string> = {
  strict: "Canary",
  tolerant: "Canary for a missing id",
};
const HINTS: Record<CanaryProbe["kind"], string> = {
  strict: "a read of data that exists; healthy on a documented 2xx",
  tolerant: "a read of an id that cannot exist; healthy on any answer below 500",
};

function isBroken(canary: CanaryProbe): boolean {
  return (canary.breaks?.length ?? 0) > 0 || (canary.breaks_omitted ?? 0) > 0;
}

function verdictOf(report: CanaryReport): Verdict {
  if (report.canaries.some(isBroken)) return "break";
  return report.canaries.some((canary) => canary.state === "watched") ? "healthy" : "not-run";
}

/** The break that came first: by the time it was sent, else by the order the run recorded. */
function firstBreak(report: CanaryReport): { canary: CanaryProbe; found: CanaryBreak } | null {
  let first: { canary: CanaryProbe; found: CanaryBreak } | null = null;
  for (const canary of report.canaries) {
    for (const found of canary.breaks ?? []) {
      const earlier = first?.found.at && found.at ? found.at < first.found.at : false;
      if (first === null || earlier) first = { canary, found };
    }
  }
  return first;
}

function answered(status: number | null | undefined, none: string): string {
  return status === null || status === undefined ? none : String(status);
}

function Break({ found }: { found: CanaryBreak }) {
  return (
    <li className="canary-break">
      <p>
        <span className="tag tag-fail">Break</span> Stopped answering after{" "}
        <span className="mono wrap">{found.test_id}</span>: it had answered {answered(found.before, "nothing healthy")},
        then {found.detail || answered(found.after, "no answer")}.
      </p>
      <p className="small muted">
        {plural(found.tests_after ?? 0, "test")} ran after it while it still failed
        {found.recovered_after ? (
          <>
            ; it answered again after <span className="mono wrap">{found.recovered_after}</span>
          </>
        ) : null}
        .
      </p>
    </li>
  );
}

function Probe({ canary }: { canary: CanaryProbe }) {
  const breaks = canary.breaks ?? [];
  const transient = canary.transient ?? 0;
  return (
    <li className="canary-row stack-6">
      <div className="cov-head">
        <span className="strong">{TITLES[canary.kind]}</span>
        {canary.operation ? <span className="mono wrap">{canary.operation}</span> : null}
        {canary.state === "watched" ? (
          <span className="tabular">{plural(canary.probes ?? 0, "request")} sent</span>
        ) : null}
        <span className="small muted">{HINTS[canary.kind]}</span>
      </div>
      {canary.state === "unavailable" ? (
        <p className="small muted">Not run: {canary.reason || "no reason was recorded"}</p>
      ) : null}
      {canary.state === "watched" && !isBroken(canary) ? (
        <p className="small c-pass">Answered after every test.</p>
      ) : null}
      {transient > 0 ? (
        <p className="small">
          <span className="tag tag-transient">Transient</span> {plural(transient, "failure")} answered again on the
          next request, sent moments later: not counted as a break, and no test is blamed.
        </p>
      ) : null}
      {breaks.length > 0 ? (
        <ul className="canary-breaks">
          {breaks.map((found, index) => (
            <Break key={`${found.test_id}-${index}`} found={found} />
          ))}
        </ul>
      ) : null}
      {(canary.breaks_omitted ?? 0) > 0 ? (
        <p className="small muted">and {plural(canary.breaks_omitted ?? 0, "more break")} not listed</p>
      ) : null}
      {(canary.tests_after_break ?? 0) > 0 ? (
        <p className="small muted">
          {plural(canary.tests_after_break ?? 0, "test")} ran while this canary was failing: their failures may be
          consequences of the break, not faults of their own.
        </p>
      ) : null}
      {canary.note ? <p className="small muted">Note: {canary.note}</p> : null}
    </li>
  );
}

function Verdicts({ report }: { report: CanaryReport }) {
  const verdict = verdictOf(report);
  const first = firstBreak(report);
  const transient = report.canaries.reduce((sum, canary) => sum + (canary.transient ?? 0), 0);
  return (
    <>
      <p>
        {verdict === "break" && first ? (
          <>
            <span className="pill pill-fail">Confirmed break</span> The service first stopped answering after{" "}
            <span className="mono wrap">{first.found.test_id}</span> (
            <span className="mono wrap">{first.canary.operation ?? TITLES[first.canary.kind]}</span>). That test is
            where it was noticed, not proof that it was the cause.
          </>
        ) : verdict === "break" ? (
          <>
            <span className="pill pill-fail">Confirmed break</span> The service stopped answering during the run.
          </>
        ) : verdict === "healthy" ? (
          <>
            <span className="pill pill-pass">Healthy</span> Every canary answered after every test
            {transient > 0 ? `, apart from ${plural(transient, "failure")} that answered again at once` : ""}.
          </>
        ) : (
          <>
            <span className="pill pill-skip">Not run</span> No canary could watch this service.
          </>
        )}
      </p>
      {report.fails_run ? <p className="strong c-fail">This run fails because of --fail-on-break.</p> : null}
    </>
  );
}

/** What the run's service canaries saw: whether they were on, the verdict, the test after which
 * the service first broke, and the failures that answered again at once (transient) apart from
 * the breaks. Shown only for a run that recorded a canary; informational, so a failed read says
 * so and leaves the rest of the page alone. Every value is shown as text. */
export function CanaryPanel({ service, runId }: { service: string; runId: string }) {
  const canary = useRunCanary(service, runId);
  if (canary.isPending) return null; // most runs have none: no flash of a loading note
  if (canary.isError) {
    return <ErrorNote error={canary.error} what="the service canary" onRetry={() => void canary.refetch()} />;
  }
  const report = canary.data?.canary;
  if (!report) return null;
  return (
    <section aria-label="Service canary" className="card cov stack-10">
      <div className="group-head">
        <h2>Service canary</h2>
        <span className="small muted">Reads the spec presents as safe, sent after every test</span>
      </div>
      {report.canaries.length === 0 ? (
        <p className="note">No canary was recorded for this run.</p>
      ) : (
        <>
          <Verdicts report={report} />
          <ul className="cov-list">
            {report.canaries.map((probe) => (
              <Probe key={probe.kind} canary={probe} />
            ))}
          </ul>
        </>
      )}
    </section>
  );
}
