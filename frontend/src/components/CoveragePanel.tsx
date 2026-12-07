import { useRunCoverage } from "../api/hooks";
import type { CoverageAxis, SpecCoverage } from "../api/types";
import { axisCounts, axisPercent } from "../lib/format";
import { CodeCoverageSection } from "./CodeCoverageSection";
import { ErrorNote, Loading } from "./Parts";

interface AxisRow {
  key: string;
  label: string;
  hint: string;
  axis: CoverageAxis;
}

function axisRows(spec: SpecCoverage): AxisRow[] {
  const rows: AxisRow[] = [
    { key: "operations", label: "Operations", hint: "sent a request and answered", axis: spec.operations },
    { key: "responses", label: "Responses", hint: "documented statuses seen", axis: spec.responses },
    { key: "parameters", label: "Parameters", hint: "declared parameters sent", axis: spec.parameters },
  ];
  for (const [location, axis] of Object.entries(spec.parameters_by_location ?? {})) {
    rows.push({ key: `parameters-${location}`, label: `Parameters (${location})`, hint: "", axis });
  }
  rows.push(
    { key: "body_fields", label: "Body fields", hint: "top-level JSON request fields", axis: spec.body_fields },
    { key: "security", label: "Security", hint: "schemes tried without a credential", axis: spec.security },
  );
  return rows;
}

function Uncovered({ items, omitted: stored, label }: { items: string[]; omitted: number; label: string }) {
  const omitted = Math.max(stored, 0); // a stored count can be out of range
  if (items.length === 0 && omitted === 0) return null;
  return (
    <details className="cov-uncovered">
      <summary className="small">
        {label} ({items.length + omitted})
      </summary>
      <ul className="mono small">
        {items.map((item) => (
          <li key={item} className="wrap">
            {item}
          </li>
        ))}
      </ul>
      {omitted > 0 ? <p className="small muted">and {omitted} more not listed</p> : null}
    </details>
  );
}

function AxisLine({ row }: { row: AxisRow }) {
  const { axis } = row;
  const percent = axisPercent(axis);
  const counts = axisCounts(axis);
  const unknown = Math.min(axis.unknown ?? 0, counts.total - counts.covered);
  return (
    <li className="cov-row">
      <div className="cov-head">
        <span className="strong">{row.label}</span>
        <span className="tabular">
          {counts.covered} of {counts.total}
        </span>
        <span className="tabular strong">{percent === null ? "none declared" : `${percent}%`}</span>
        {row.hint ? <span className="small muted">{row.hint}</span> : null}
        {unknown > 0 ? <span className="small muted">{unknown} could not be told</span> : null}
      </div>
      <Uncovered items={axis.uncovered ?? []} omitted={axis.uncovered_omitted ?? 0} label="Not covered" />
    </li>
  );
}

function isAxis(value: unknown): boolean {
  const axis = value as { covered?: unknown; total?: unknown; uncovered?: unknown } | null;
  return (
    typeof axis?.covered === "number" &&
    typeof axis.total === "number" &&
    (axis.uncovered === undefined || Array.isArray(axis.uncovered))
  );
}

/** Whether a reply has every axis the panel draws; anything else is shown as unreadable. */
function readable(spec: SpecCoverage): boolean {
  const axes = [spec.operations, spec.responses, spec.parameters, spec.body_fields, spec.security];
  return (
    axes.every(isAxis) &&
    (spec.undocumented === undefined || Array.isArray(spec.undocumented)) &&
    Object.values(spec.parameters_by_location ?? {}).every(isAxis)
  );
}

function SpecSection({ spec }: { spec: SpecCoverage | null | undefined }) {
  if (!spec) {
    return <p className="note">This run recorded no spec coverage (it ran without a spec, or before coverage was recorded).</p>;
  }
  if (!readable(spec)) {
    return <p className="note">The coverage of this run could not be read.</p>;
  }
  return (
    <section aria-label="Spec coverage" className="card cov stack-10">
      <div className="group-head">
        <h2>Spec coverage</h2>
        <span className="small muted">What this run exercised of the spec, from the requests it recorded</span>
      </div>
      <ul className="cov-list">
        {axisRows(spec).map((row) => (
          <AxisLine key={row.key} row={row} />
        ))}
      </ul>
      <Uncovered
        items={spec.undocumented ?? []}
        omitted={spec.undocumented_omitted ?? 0}
        label="Answered with a status the spec does not declare"
      />
    </section>
  );
}

/** What one run exercised of the spec and of the service's own code. Informational: a failed read
 * says so and never touches the results below it. Every value is shown as text. */
export function CoveragePanel({ service, runId }: { service: string; runId: string }) {
  const coverage = useRunCoverage(service, runId);
  if (coverage.isPending) return <Loading what="coverage" />;
  if (coverage.isError) {
    return <ErrorNote error={coverage.error} what="the coverage" onRetry={() => void coverage.refetch()} />;
  }
  const code = coverage.data?.code;
  return (
    <>
      <SpecSection spec={coverage.data?.spec} />
      {code ? <CodeCoverageSection code={code} /> : null}
    </>
  );
}
