import { Link, useParams } from "react-router-dom";
import { LOAD_LIMIT } from "../api/client";
import { useLoads, useRuns } from "../api/hooks";
import type { RunSummary } from "../api/types";
import { RUN_WORDS, SERVICE_WORDS, StatePill } from "../components/Badges";
import { ChevronRight } from "../components/Icons";
import { Breadcrumb, ErrorNote, Loading } from "../components/Parts";
import { formatWhen, headlinePercent, isFailing, passRate, plural, total } from "../lib/format";
import { useTitle } from "../lib/useTitle";
import { loadsPath, trendsPath } from "../lib/load";
import { versionLabel } from "./ServicesPage";

export function runPath(run: Pick<RunSummary, "service" | "run_id">, tab?: string): string {
  const base = `/services/${encodeURIComponent(run.service)}/runs/${encodeURIComponent(run.run_id)}`;
  return tab ? `${base}?tab=${tab}` : base;
}

function RunRow({ run }: { run: RunSummary }) {
  const failing = isFailing(run);
  return (
    <tr className="row">
      <th scope="row" className="cell-name">
        <Link className="row-link" to={runPath(run)}>
          {formatWhen(run.started_at)}
        </Link>
        <span className="mono muted small d-block">{run.run_id}</span>
      </th>
      <td className="tabular muted-2">{versionLabel(run.service_version)}</td>
      <td>
        <StatePill failing={failing} words={RUN_WORDS} />
      </td>
      <td className="tabular c-pass strong">{run.passed}</td>
      <td className={`tabular ${run.failed > 0 ? "c-fail strong" : "muted-2"}`}>{run.failed}</td>
      <td className={`tabular ${run.errors > 0 ? "c-fail strong" : "muted-2"}`}>{run.errors}</td>
      <td className="tabular c-skip">{run.skipped}</td>
      <td className="tabular muted-2">{headlinePercent(run.operations_percent)}</td>
      <td className="tabular muted-2">{headlinePercent(run.responses_percent)}</td>
      <td className="tabular muted-2">{headlinePercent(run.lines_percent)}</td>
      <td className="action">
        {failing ? "View failures" : "View results"}
        <ChevronRight size={14} />
      </td>
    </tr>
  );
}

export function HistoryPage() {
  const { service = "" } = useParams();
  useTitle(`${service} history`);
  const runs = useRuns(service);
  const loads = useLoads(service).data ?? [];
  const list = runs.data ?? [];
  const latest = list[0];
  const passing = list.filter((run) => !isFailing(run)).length;
  const rate = latest ? passRate(latest) : null;
  const open = latest ? latest.failed + latest.errors : 0;

  return (
    <>
      <Breadcrumb items={[{ label: "Services", to: "/" }, { label: service }]} />
      <div className="title-row">
        <h1>{service}</h1>
        {latest?.service_version ? <span className="chip tabular">{versionLabel(latest.service_version)}</span> : null}
        {latest ? <StatePill failing={isFailing(latest)} words={SERVICE_WORDS} /> : null}
        <span className="head-actions">
          {latest || loads.length > 0 ? (
            <Link className="back" to={trendsPath(service)}>
              Trends →
            </Link>
          ) : null}
          {loads.length > 0 ? (
            <Link className="back" to={loadsPath(service)}>
              Load runs ({loads.length >= LOAD_LIMIT ? `${LOAD_LIMIT}+` : loads.length}) →
            </Link>
          ) : null}
        </span>
      </div>

      {runs.isPending ? <Loading what="the history" /> : null}
      {runs.isError ? (
        <ErrorNote error={runs.error} what="this service" onRetry={() => void runs.refetch()} />
      ) : null}
      {runs.isSuccess && !latest ? (
        <div className="card notice">
          <p>This service has no runs.</p>
        </div>
      ) : null}

      {latest ? (
        <>
          <div className="tiles">
            <section aria-label="Latest pass rate" className="card tile">
              <span className="tile-label">Latest pass rate</span>
              <span className="tile-value tabular">{rate === null ? "–" : `${rate}%`}</span>
              <span className="muted small">{plural(total(latest), "test")} in the latest run</span>
            </section>
            <section aria-label="Passing runs" className="card tile">
              <span className="tile-label">Passing runs</span>
              <span className="tile-value tabular">
                {passing} of {list.length}
              </span>
              <span className="muted small">Across the runs listed below</span>
            </section>
            <section aria-label="Latest spec coverage" className="card tile">
              <span className="tile-label">Spec coverage in latest run</span>
              <span className="tile-value tabular">{headlinePercent(latest.operations_percent)}</span>
              <span className="muted small">
                of operations · {headlinePercent(latest.responses_percent)} of documented responses
              </span>
            </section>
            {typeof latest.lines_percent === "number" ? (
              <section aria-label="Latest code coverage" className="card tile">
                <span className="tile-label">Code lines run in latest run</span>
                <span className="tile-value tabular">{headlinePercent(latest.lines_percent)}</span>
                <span className="muted small">of the service's lines, from its own report</span>
              </section>
            ) : null}
            <Link
              to={runPath(latest, open > 0 ? "failed" : "all")}
              className={`card tile tile-link ${open > 0 ? "tile-fail" : ""}`}
              aria-label={open > 0 ? "Open failures in the latest run" : "Open the latest run"}
            >
              <span className={`tile-label ${open > 0 ? "c-fail" : ""}`}>Open failures in latest run</span>
              <span className={`tile-value tabular ${open > 0 ? "c-fail" : ""}`}>{open}</span>
              <span className="small muted-2">
                <span className="c-link strong">{open > 0 ? "View failures" : "View results"} →</span>
              </span>
            </Link>
          </div>

          <section aria-labelledby="history-h" className="stack-12">
            <h2 id="history-h">Run history</h2>
            <div className="card table-wrap">
              <table className="grid grid-runs">
                <thead>
                  <tr>
                    <th scope="col">Run</th>
                    <th scope="col">Version</th>
                    <th scope="col">Status</th>
                    <th scope="col">Passed</th>
                    <th scope="col">Failed</th>
                    <th scope="col">Errors</th>
                    <th scope="col">Skipped</th>
                    <th scope="col">Operations covered</th>
                    <th scope="col">Responses covered</th>
                    <th scope="col">Code lines run</th>
                    <th scope="col">
                      <span className="sr-only">Open</span>
                    </th>
                  </tr>
                </thead>
                <tbody>
                  {list.map((run) => (
                    <RunRow key={run.run_id} run={run} />
                  ))}
                </tbody>
              </table>
            </div>
          </section>
        </>
      ) : null}
    </>
  );
}
