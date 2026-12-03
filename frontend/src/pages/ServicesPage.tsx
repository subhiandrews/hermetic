import { useState } from "react";
import { Link } from "react-router-dom";
import { useServices } from "../api/hooks";
import type { RunSummary, ServiceSummary } from "../api/types";
import { SERVICE_WORDS, StatePill } from "../components/Badges";
import { ChevronRight, SearchIcon } from "../components/Icons";
import { ErrorNote, Loading } from "../components/Parts";
import { isFailing, plural, timeAgo } from "../lib/format";
import { useTitle } from "../lib/useTitle";

type Filter = "all" | "failing" | "passing";

function trendKind(run: RunSummary): "fail" | "skip" | "pass" {
  if (isFailing(run)) return "fail";
  return run.passed === 0 && run.skipped > 0 ? "skip" : "pass";
}

/** The newest runs as bars, oldest on the left: tall red failed, medium green passed, short amber skipped only. */
export function Trend({ recent }: { recent: RunSummary[] }) {
  const runs = [...recent].reverse();
  const failed = runs.filter((run) => isFailing(run)).length;
  const label = `Last ${plural(runs.length, "run")}: ${runs.length - failed} passed, ${failed} failed`;
  return (
    <span className="trend" role="img" aria-label={label}>
      {runs.map((run) => (
        <span key={run.run_id} className={`bar bar-${trendKind(run)}`} />
      ))}
    </span>
  );
}

export function ResultsBar({ run }: { run: RunSummary }) {
  const failed = run.failed + run.errors;
  return (
    <span className="results">
      <span className="stack" aria-hidden="true">
        <span className="seg seg-pass" style={{ flexGrow: run.passed }} />
        <span className="seg seg-fail" style={{ flexGrow: failed }} />
        <span className="seg seg-skip" style={{ flexGrow: run.skipped }} />
      </span>
      <span className="tabular">
        <b className="c-pass">{run.passed}</b> passed · <b className="c-fail">{failed}</b> failed ·{" "}
        <b className="c-skip">{run.skipped}</b> skipped
      </span>
    </span>
  );
}

export function versionLabel(version: string | null): string {
  return version ? `v${version}` : "–";
}

function ServiceRow({ item }: { item: ServiceSummary }) {
  const latest = item.latest;
  return (
    <tr className="row">
      <th scope="row" className="cell-name">
        <Link className="row-link" to={`/services/${encodeURIComponent(item.service)}`}>
          {item.service}
        </Link>
      </th>
      <td className="tabular muted-2">{versionLabel(latest.service_version)}</td>
      <td>
        <span className="stacked">
          <StatePill failing={isFailing(latest)} words={SERVICE_WORDS} />
          <span className="muted">{timeAgo(latest.started_at)}</span>
        </span>
      </td>
      <td>
        <ResultsBar run={latest} />
      </td>
      <td>
        <Trend recent={item.recent.length ? item.recent : [latest]} />
      </td>
      <td className="chev">
        <ChevronRight />
      </td>
    </tr>
  );
}

export function ServicesPage() {
  useTitle("Services");
  const services = useServices();
  const [filter, setFilter] = useState<Filter>("all");
  const [search, setSearch] = useState("");

  const all = services.data ?? [];
  const failing = all.filter((item) => isFailing(item.latest));
  const counts: Record<Filter, number> = {
    all: all.length,
    failing: failing.length,
    passing: all.length - failing.length,
  };
  const needle = search.trim().toLowerCase();
  const shown = all.filter(
    (item) =>
      (filter === "all" || (filter === "failing") === isFailing(item.latest)) &&
      item.service.toLowerCase().includes(needle),
  );

  return (
    <>
      <div className="page-head">
        <div>
          <h1>Services</h1>
          <p className="lead">Latest test run for every service. Select a row to see its history.</p>
        </div>
        <div className="controls">
          <div role="group" aria-label="Filter by status" className="segmented">
            {(["all", "failing", "passing"] as const).map((key) => (
              <button
                key={key}
                type="button"
                aria-pressed={filter === key}
                onClick={() => setFilter(key)}
              >
                {key[0]?.toUpperCase()}
                {key.slice(1)} {counts[key]}
              </button>
            ))}
          </div>
          <label className="search">
            <SearchIcon />
            <span className="sr-only">Search services</span>
            <input
              type="search"
              placeholder="Search services"
              value={search}
              onChange={(event) => setSearch(event.target.value)}
            />
          </label>
        </div>
      </div>

      {services.isPending ? <Loading what="services" /> : null}
      {services.isError ? (
        <ErrorNote error={services.error} what="the services" onRetry={() => void services.refetch()} />
      ) : null}
      {services.isSuccess && all.length === 0 ? (
        <div className="card notice">
          <p>No runs have been recorded yet.</p>
          <p className="muted">
            Run a suite with <code>hermetic run --history-dir &lt;this server&gt;</code> or load existing history
            with <code>hermetic db import</code>.
          </p>
        </div>
      ) : null}
      {services.isSuccess && all.length > 0 ? (
        <div className="card table-wrap">
          <table className="grid grid-services">
            <thead>
              <tr>
                <th scope="col">Service</th>
                <th scope="col">Version</th>
                <th scope="col">Latest run</th>
                <th scope="col">Results</th>
                <th scope="col">Last 20 runs</th>
                <th scope="col">
                  <span className="sr-only">Open</span>
                </th>
              </tr>
            </thead>
            <tbody>
              {shown.map((item) => (
                <ServiceRow key={item.service} item={item} />
              ))}
            </tbody>
          </table>
          {shown.length === 0 ? <p className="note pad">No service matches.</p> : null}
        </div>
      ) : null}
      {all.length > 0 ? (
        <p className="foot">
          Trend bars: tall red = failing run, medium green = passing run, short amber = only skips. Oldest on the
          left.
        </p>
      ) : null}
    </>
  );
}
