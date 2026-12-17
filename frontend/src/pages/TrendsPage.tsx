import { useState } from "react";
import { useParams } from "react-router-dom";
import { ApiError, LOAD_LIMIT, RUN_LIMIT } from "../api/client";
import { useLoads, useRuns } from "../api/hooks";
import type { LoadSummary, RunSummary } from "../api/types";
import { Breadcrumb, ErrorNote, Loading } from "../components/Parts";
import { TrendGroup, type TrendChart, type TrendRun } from "../components/TrendGroup";
import { formatDay, formatWhen, plural } from "../lib/format";
import { formatNumber, kindWords, loadPath, stoppedWords } from "../lib/load";
import { useTitle } from "../lib/useTitle";
import { runPath } from "./HistoryPage";
import { versionLabel } from "./ServicesPage";

type Figure = number | null | undefined;

function line<T>(items: T[], name: string, tone: TrendChart["lines"][number]["tone"], pick: (item: T) => Figure) {
  return { name, tone, values: items.map((item) => pick(item) ?? null) };
}

function Functional({ runs }: { runs: RunSummary[] }) {
  const points: TrendRun[] = runs.map((run) => ({
    key: run.run_id,
    when: formatWhen(run.started_at),
    day: formatDay(run.started_at),
    note: run.service_version ? versionLabel(run.service_version) : "version not recorded",
    to: runPath(run),
  }));
  const charts: TrendChart[] = [
    {
      title: "Tests",
      unit: "",
      lines: [
        line(runs, "Passed", "good", (run) => run.passed),
        line(runs, "Failed or errored", "bad", (run) => run.failed + run.errors),
        line(runs, "Skipped", "warn", (run) => run.skipped),
      ],
    },
    {
      title: "Coverage",
      unit: "%",
      lines: [
        line(runs, "Operations", "s1", (run) => run.operations_percent),
        line(runs, "Responses", "s2", (run) => run.responses_percent),
        line(runs, "Code lines", "s3", (run) => run.lines_percent),
      ],
    },
  ];
  return <TrendGroup label="Functional test" runs={points} charts={charts} />;
}

/** What a load run was asked to do: runs that differ here are different tests. */
function asked(load: LoadSummary): string {
  if (!load.shape) return "profile not recorded";
  return `${load.shape} ${formatNumber(load.start_rps ?? 0)} to ${formatNumber(load.max_rps ?? 0)} req/s`;
}

const MB = 1024 * 1024;
const scaled = (value: Figure, by: number) => (value === null || value === undefined ? null : value * by);

function loadCharts(kind: string, loads: LoadSummary[]): TrendChart[] {
  const latency: TrendChart = {
    title: "p99 latency",
    unit: "ms",
    lines: [
      line(loads, "Typical second", "s1", (load) => load.p99_typical_ms),
      line(loads, "Worst second", "s2", (load) => load.p99_worst_ms),
    ],
  };
  const errors: TrendChart = {
    title: "Error rate",
    unit: "%",
    lines: [line(loads, "Errors", "bad", (load) => scaled(load.error_rate, 100))],
  };
  const findings: TrendChart = {
    title: "Findings",
    unit: "",
    lines: [line(loads, "Findings", "bad", (load) => load.findings)],
  };
  const memory: TrendChart = {
    title: "Memory",
    unit: "MB",
    lines: [
      line(loads, "At the start", "s1", (load) => scaled(load.memory_start_bytes, 1 / MB)),
      line(loads, "At the end", "s2", (load) => scaled(load.memory_end_bytes, 1 / MB)),
    ],
  };
  // A soak or a recovery run holds the rate it was asked for, and a volume or a concurrency run
  // asks for none, so its peak says nothing about the service.
  if (kind === "soak" || kind === "recovery" || kind === "volume" || kind === "concurrency")
    return [latency, errors, memory, findings];
  const rate: TrendChart = {
    title: "Peak rate without errors",
    unit: "req/s",
    lines: [
      line(loads, "Reached", "s1", (load) => load.peak_rps),
      line(loads, "Asked for", "asked", (load) => load.max_rps),
    ],
  };
  return [rate, latency, errors, memory, findings];
}

function LoadKind({ kind, loads }: { kind: string; loads: LoadSummary[] }) {
  const [wanted, setWanted] = useState("");
  const profiles = [...new Set(loads.map(asked))];
  const filter = profiles.includes(wanted) ? wanted : "";
  const kept = filter ? loads.filter((load) => asked(load) === filter) : loads;
  const points: TrendRun[] = kept.map((load) => ({
    key: load.load_id,
    when: formatWhen(load.started_at),
    day: formatDay(load.started_at),
    note: `${asked(load)}, ${stoppedWords(load.stopped_because).toLowerCase()}${load.partial ? ", partial" : ""}`,
    to: loadPath(load),
  }));
  const id = `trend-${kind}-h`;
  return (
    <section aria-labelledby={id} className="card block">
      <div className="block-head">
        <h2 id={id}>{kindWords(kind)} runs</h2>
        {profiles.length > 1 ? (
          <label className="small filter-inline">
            Profile
            <select className="input" value={filter} onChange={(event) => setWanted(event.target.value)}>
              <option value="">All {plural(profiles.length, "profile")}</option>
              {profiles.map((profile) => (
                <option key={profile} value={profile}>
                  {profile}
                </option>
              ))}
            </select>
          </label>
        ) : null}
      </div>
      {profiles.length > 1 && !filter ? (
        <p className="small muted">
          These runs asked for different loads, so their figures are not all comparable. Pick a profile to compare
          like with like.
        </p>
      ) : null}
      <TrendGroup key={filter} label={kindWords(kind)} runs={points} charts={loadCharts(kind, kept)} />
    </section>
  );
}

export function TrendsPage() {
  const { service = "" } = useParams();
  useTitle(`${service} trends`);
  const runs = useRuns(service);
  const loads = useLoads(service);
  const tests = [...(runs.data ?? [])].reverse();
  const loaded = [...(loads.data ?? [])].reverse();
  const kinds = [...new Set(loaded.map((load) => load.kind))].sort().reverse(); // stress before soak
  // A server without load storage answers 404 to the load list; that is no error here.
  const loadsFailed = loads.isError && !(loads.error instanceof ApiError && loads.error.status === 404);
  const settled = !runs.isPending && !loads.isPending;

  return (
    <>
      <Breadcrumb
        items={[
          { label: "Services", to: "/" },
          { label: service, to: `/services/${encodeURIComponent(service)}` },
          { label: "Trends" },
        ]}
      />
      <div>
        <h1>Trends</h1>
        <p className="lead">How the test and load runs of {service} have changed, one point per run.</p>
      </div>
      {!settled ? <Loading what="the history" /> : null}
      {runs.isError ? <ErrorNote error={runs.error} what="the test runs" onRetry={() => void runs.refetch()} /> : null}
      {loadsFailed ? <ErrorNote error={loads.error} what="the load runs" onRetry={() => void loads.refetch()} /> : null}
      {settled && runs.isSuccess && !loadsFailed && tests.length === 0 && loaded.length === 0 ? (
        <div className="card notice">
          <p>There is nothing to chart yet.</p>
        </div>
      ) : null}
      {tests.length > 0 ? (
        <section aria-labelledby="trend-tests-h" className="card block">
          <h2 id="trend-tests-h">Functional tests</h2>
          <Functional runs={tests} />
        </section>
      ) : null}
      {kinds.map((kind) => (
        <LoadKind key={kind} kind={kind} loads={loaded.filter((load) => load.kind === kind)} />
      ))}
      {tests.length > 0 || loaded.length > 0 ? (
        <p className="foot">
          Records the server has removed as older than its retention period are not here.
          {tests.length >= RUN_LIMIT ? ` Only the newest ${RUN_LIMIT} test runs are shown.` : ""}
          {loaded.length >= LOAD_LIMIT ? ` Only the newest ${LOAD_LIMIT} load runs are shown.` : ""}
        </p>
      ) : null}
    </>
  );
}
