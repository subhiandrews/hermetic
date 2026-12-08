import { useState } from "react";
import { Link } from "react-router-dom";
import { LOAD_LIMIT } from "../api/client";
import { useAllLoads, useServices } from "../api/hooks";
import type { LoadSummary, RunSummary, ServiceSummary } from "../api/types";
import { SERVICE_WORDS, StatePill } from "../components/Badges";
import { ChevronRight, SearchIcon } from "../components/Icons";
import { ErrorNote, Loading } from "../components/Parts";
import { isFailing, plural, timeAgo } from "../lib/format";
import { useTitle } from "../lib/useTitle";
import { loadsPath } from "../lib/load";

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

/** Services with load runs and no test run: the table above cannot list them. */
function LoadOnly({ loads }: { loads: LoadSummary[] }) {
  const byService = new Map<string, LoadSummary[]>();
  for (const load of loads) byService.set(load.service, [...(byService.get(load.service) ?? []), load]);
  return (
    <section aria-labelledby="load-only-h" className="stack-12">
      <h2 id="load-only-h">Services with load runs only</h2>
      <ul className="card plain-list">
        {[...byService].map(([name, runs]) => (
          <li key={name} className="result">
            <Link className="c-link strong" to={loadsPath(name)}>
              {name}
            </Link>
            <span className="muted">
              {plural(runs.length, "load run")}, latest {timeAgo(runs[0]?.started_at ?? "").toLowerCase()}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

export function ServicesPage() {
  useTitle("Services");
  const services = useServices();
  const loads = useAllLoads();
  const [filter, setFilter] = useState<Filter>("all");
  const [search, setSearch] = useState("");

  const all = services.data ?? [];
  const tested = new Set(all.map((item) => item.service));
  const loadOnly = services.isSuccess ? (loads.data ?? []).filter((load) => !tested.has(load.service)) : [];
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
      {services.isSuccess && !loads.isPending && all.length === 0 && loadOnly.length === 0 ? (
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
      {loadOnly.length > 0 ? <LoadOnly loads={loadOnly} /> : null}
      {services.isSuccess && (loads.data?.length ?? 0) >= LOAD_LIMIT ? (
        <p className="foot">
          Only the newest {LOAD_LIMIT} load runs were checked for services with load runs only: one with older runs
          may be missing, and its count may be low.
        </p>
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
