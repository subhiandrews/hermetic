import type { CodeCoverage } from "../api/types";
import { axisPercent } from "../lib/format";

function isCount(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value >= 0;
}

/** Whether a reply has what the section draws; anything else is shown as unreadable. */
function readable(code: CodeCoverage): boolean {
  const files = code.files ?? [];
  return (
    typeof code.source === "string" &&
    isCount(code.lines_covered) &&
    isCount(code.lines_total) &&
    (code.error === undefined || code.error === null || typeof code.error === "string") &&
    (code.files_omitted == null || isCount(code.files_omitted)) &&
    (code.branches_covered == null) === (code.branches_total == null) &&
    (code.branches_covered == null || (isCount(code.branches_covered) && isCount(code.branches_total))) &&
    Array.isArray(files) &&
    files.every((file) => typeof file?.path === "string" && isCount(file.lines_covered) && isCount(file.lines_total))
  );
}

/** How much of the service's own code ran, from the report the run was given. It is not a verdict
 * on the tests: it shows that code ran, not that anything checked what it did. Every value,
 * the report's file names included, is shown as text. */
export function CodeCoverageSection({ code }: { code: CodeCoverage }) {
  if (!readable(code)) {
    return <p className="note">The code coverage of this run could not be read.</p>;
  }
  const files = code.files ?? [];
  if (code.error) {
    return (
      <section aria-label="Code coverage" className="card cov stack-10">
        <div className="group-head">
          <h2>Code coverage</h2>
          <span className="small muted mono wrap">{code.source}</span>
        </div>
        <p className="note">The report could not be read, so this run has no code coverage: {code.error}</p>
      </section>
    );
  }
  const lines = axisPercent({ covered: code.lines_covered, total: code.lines_total });
  const hasBranches = code.branches_covered != null && code.branches_total != null;
  const branches = hasBranches
    ? axisPercent({ covered: code.branches_covered as number, total: code.branches_total as number })
    : null;
  return (
    <section aria-label="Code coverage" className="card cov stack-10">
      <div className="group-head">
        <h2>Code coverage</h2>
        <span className="small muted">
          Lines the service ran during this run, from <span className="mono wrap">{code.source}</span>
          {code.tool ? ` (${code.tool})` : ""}. It shows that code ran, not that a test checked what it did.
        </span>
      </div>
      <ul className="cov-list">
        <li className="cov-row">
          <div className="cov-head">
            <span className="strong">Lines</span>
            <span className="tabular">
              {code.lines_covered} of {code.lines_total}
            </span>
            <span className="tabular strong">{lines === null ? "none counted" : `${lines}%`}</span>
          </div>
        </li>
        {hasBranches ? (
          <li className="cov-row">
            <div className="cov-head">
              <span className="strong">Branches</span>
              <span className="tabular">
                {code.branches_covered} of {code.branches_total}
              </span>
              <span className="tabular strong">{branches === null ? "none counted" : `${branches}%`}</span>
            </div>
          </li>
        ) : null}
      </ul>
      {files.length > 0 ? (
        <details className="cov-uncovered">
          <summary className="small">Files with the most lines not run ({files.length + (code.files_omitted ?? 0)})</summary>
          <ul className="mono small">
            {files.map((file, index) => (
              <li key={`${index}:${file.path}`} className="wrap">
                {file.path}: {file.lines_covered} of {file.lines_total} lines
              </li>
            ))}
          </ul>
          {(code.files_omitted ?? 0) > 0 ? <p className="small muted">and {code.files_omitted} more not listed</p> : null}
        </details>
      ) : null}
    </section>
  );
}
