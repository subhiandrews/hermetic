import { Link, useParams, useSearchParams } from "react-router-dom";
import { api } from "../api/client";
import { useResultPages, useRunCounts, useRuns } from "../api/hooks";
import type { Cause, ResultSummary, StatusCounts, TestStatus } from "../api/types";
import { CauseTag, RUN_WORDS, StatePill, StatusDot } from "../components/Badges";
import { CopyButton, type CopyPayload } from "../components/CopyButton";
import { CanaryPanel } from "../components/CanaryPanel";
import { CoveragePanel } from "../components/CoveragePanel";
import { ChevronRight } from "../components/Icons";
import { Breadcrumb, ErrorNote, Loading } from "../components/Parts";
import { groupByCause, isKnownCause } from "../lib/causes";
import { type Bundle, bundleInputChecks } from "../lib/inputChecks";
import { formatMs, formatWhen, plural } from "../lib/format";
import { useTitle } from "../lib/useTitle";
import { versionLabel } from "./ServicesPage";

export type Tab = "failed" | "skipped" | "passed" | "all";
const TABS: Tab[] = ["failed", "skipped", "passed", "all"];
const FAILED: TestStatus[] = ["failed", "error"];

export function testPath(service: string, runId: string, testId: string): string {
  const base = `/services/${encodeURIComponent(service)}/runs/${encodeURIComponent(runId)}/test`;
  return `${base}?id=${encodeURIComponent(testId)}`;
}

function ResultRow({ item, service, runId }: { item: ResultSummary; service: string; runId: string }) {
  return (
    <li className="result row">
      <StatusDot status={item.status} />
      <span className="result-main">
        <Link className="row-link mono strong wrap" to={testPath(service, runId, item.test_id)}>
          {item.test_id}
        </Link>
        <span className="small muted-2">
          {item.operation_id ? <b className="strong-2">{item.operation_id}</b> : null}
          {item.operation_id && item.message ? " · " : null}
          {item.message ? <span className="clip">{firstLine(item.message)}</span> : null}
        </span>
      </span>
      <CauseTag cause={item.cause} />
      <span className="small muted tabular ms">{formatMs(item.duration_ms)}</span>
      <span className="chev">
        <ChevronRight />
      </span>
    </li>
  );
}

function firstLine(text: string): string {
  const line = text.split("\n").find((part) => part.trim() !== "") ?? "";
  return line.length > 200 ? `${line.slice(0, 200)}…` : line;
}

/** Input checks that ended alike, closed until asked for. */
function BundleRow({ bundle, service, runId }: { bundle: Bundle; service: string; runId: string }) {
  return (
    <li className="bundle">
      <details>
        <summary className="result">
          <StatusDot status="failed" />
          <span className="result-main">
            <span className="strong wrap">{bundle.label}</span>
            <span className="small muted-2">
              {bundle.operation ? <b className="strong-2">{bundle.operation}</b> : null}
              {bundle.operation ? " · " : null}
              Input checks that ended the same way, often from one fault
            </span>
          </span>
          <CauseTag cause={bundle.items[0]?.cause ?? null} />
          <span className="ms" />
          <span className="chev turns">
            <ChevronRight />
          </span>
        </summary>
        <ul>
          {bundle.items.map((item) => (
            <ResultRow key={item.position} item={item} service={service} runId={runId} />
          ))}
        </ul>
      </details>
    </li>
  );
}

function ResultList({
  items,
  service,
  runId,
  partial,
}: {
  items: ResultSummary[];
  service: string;
  runId: string;
  partial?: boolean;
}) {
  return (
    <div className="card list">
      <ul>
        {bundleInputChecks(items, partial).map((entry) =>
          "item" in entry ? (
            <ResultRow key={entry.item.position} item={entry.item} service={service} runId={runId} />
          ) : (
            <BundleRow key={entry.bundle.key} bundle={entry.bundle} service={service} runId={runId} />
          ),
        )}
      </ul>
    </div>
  );
}

interface PagedProps {
  service: string;
  runId: string;
  statuses: TestStatus[];
}

function MoreBar({ shown, total, busy, onMore }: { shown: number; total: number; busy: boolean; onMore: () => void }) {
  return (
    <div className="more">
      <span className="small muted">
        Showing {shown} of {total}
      </span>
      <button type="button" className="btn" onClick={onMore} disabled={busy}>
        {busy ? "Loading…" : "Load more"}
      </button>
    </div>
  );
}

/** One titled list of results (skipped, passed, or failed on the All tab), loaded a page at a time. */
function Section({
  title,
  description,
  ...paged
}: PagedProps & { title: string; description: string }) {
  const results = useResultPages(paged.service, paged.runId, paged.statuses);
  if (results.isPending) return <Loading what={title.toLowerCase()} />;
  if (results.isError) return <ErrorNote error={results.error} what={`the ${title.toLowerCase()} results`} onRetry={() => void results.refetch()} />;
  if (results.total === 0) return null;
  return (
    <section className="stack-10" aria-label={title}>
      <div className="group-head">
        <h2>
          {title} <span className="muted tabular">· {results.total}</span>
        </h2>
        <span className="small muted">{description}</span>
      </div>
      <ListWithMore results={results} service={paged.service} runId={paged.runId} />
    </section>
  );
}

function ListWithMore({
  results,
  service,
  runId,
}: {
  results: ReturnType<typeof useResultPages>;
  service: string;
  runId: string;
}) {
  return (
    <div>
      <ResultList items={results.items} service={service} runId={runId} partial={results.hasNextPage} />
      {results.hasNextPage ? (
        <MoreBar
          shown={results.items.length}
          total={results.total}
          busy={results.isFetchingNextPage}
          onMore={() => void results.fetchNextPage()}
        />
      ) : null}
    </div>
  );
}

function curlsPayload(service: string, runId: string, cause?: Cause) {
  return async (): Promise<CopyPayload | null> => {
    const curls = await api.curls(service, runId, cause);
    if (curls.items.length === 0) return null;
    const text = curls.items.map((item) => item.curl).join("\n\n");
    const done = curls.truncated
      ? `Copied the first ${curls.items.length} of ${curls.total} curls`
      : `Copied ${plural(curls.items.length, "curl")}`;
    return { text, done };
  };
}

/** The failed tab: failures under the reason they most likely failed for. */
function FailedGroups({ service, runId }: { service: string; runId: string }) {
  const results = useResultPages(service, runId, FAILED);
  if (results.isPending) return <Loading what="failures" />;
  if (results.isError) return <ErrorNote error={results.error} what="the failures" onRetry={() => void results.refetch()} />;
  if (results.total === 0) return <p className="note">No failures in this run.</p>;
  const groups = groupByCause(results.items);
  return (
    <>
      {groups.map((group) => (
        <section key={group.cause ?? "none"} className="stack-10" aria-label={group.words.title}>
          <div className="group-head">
            <h2>
              {group.words.title}{" "}
              <span className="muted tabular">
                · {group.items.length}
                {results.hasNextPage ? " so far" : ""}
              </span>
            </h2>
            <span className="small muted">{group.words.description}</span>
            {group.cause && isKnownCause(group.cause) ? (
              <span className="push-right">
                <CopyButton
                  variant="link"
                  label="Copy curls"
                  payload={curlsPayload(service, runId, group.cause)}
                />
              </span>
            ) : null}
          </div>
          <ResultList items={group.items} service={service} runId={runId} partial={results.hasNextPage} />
        </section>
      ))}
      {results.hasNextPage ? (
        <MoreBar
          shown={results.items.length}
          total={results.total}
          busy={results.isFetchingNextPage}
          onMore={() => void results.fetchNextPage()}
        />
      ) : null}
    </>
  );
}

function tabCount(tab: Tab, counts: StatusCounts): number {
  switch (tab) {
    case "failed":
      return counts.failed + counts.error;
    case "skipped":
      return counts.skipped;
    case "passed":
      return counts.passed;
    case "all":
      return counts.failed + counts.error + counts.skipped + counts.passed;
  }
}

const TAB_LABEL: Record<Tab, string> = { failed: "Failed", skipped: "Skipped", passed: "Passed", all: "All results" };

function isTab(value: string | null): value is Tab {
  return TABS.includes(value as Tab);
}

export function RunPage() {
  const { service = "", runId = "" } = useParams();
  const [params, setParams] = useSearchParams();
  const runs = useRuns(service);
  const counts = useRunCounts(service, runId);
  const run = runs.data?.find((item) => item.run_id === runId);
  const when = run ? formatWhen(run.started_at) : runId;
  useTitle(`${service} run ${when}`);

  const failures = counts.data ? counts.data.failed + counts.data.error : 0;
  const requested = params.get("tab");
  const tab: Tab = isTab(requested) ? requested : failures > 0 ? "failed" : "all";
  const failing = failures > 0;

  return (
    <>
      <Breadcrumb
        items={[
          { label: "Services", to: "/" },
          { label: service, to: `/services/${encodeURIComponent(service)}` },
          { label: when },
        ]}
      />
      <div className="stack-6">
        <div className="title-row">
          <h1>Run: {when}</h1>
          {counts.isSuccess ? <StatePill failing={failing} words={RUN_WORDS} /> : null}
        </div>
        <span className="muted small">
          {service}
          {run?.service_version ? ` ${versionLabel(run.service_version)}` : ""} ·{" "}
          <span className="mono">{runId}</span>
        </span>
      </div>

      {counts.isPending ? <Loading what="the run" /> : null}
      {counts.isError ? (
        <ErrorNote error={counts.error} what="this run" onRetry={() => void counts.refetch()} />
      ) : null}

      {counts.isSuccess ? <CanaryPanel service={service} runId={runId} /> : null}

      {counts.isSuccess ? <CoveragePanel service={service} runId={runId} /> : null}

      {counts.isSuccess ? (
        <>
          <div className="tabs-row">
            <div role="group" aria-label="Show results" className="tabs">
              {TABS.map((key) => (
                <button
                  key={key}
                  type="button"
                  aria-pressed={tab === key}
                  className={`tab ${key === "failed" ? "tab-fail" : ""}`}
                  onClick={() => setParams({ tab: key }, { replace: true })}
                >
                  {TAB_LABEL[key]}{" "}
                  <span className="count tabular">{tabCount(key, counts.data)}</span>
                </button>
              ))}
            </div>
            {(tab === "failed" || tab === "all") && failures > 0 ? (
              <CopyButton
                label={`Copy ${plural(failures, "failed curl")}`}
                payload={curlsPayload(service, runId)}
              />
            ) : null}
          </div>

          <div className="stack-20">
            {tab === "failed" ? <FailedGroups service={service} runId={runId} /> : null}
            {tab === "skipped" ? (
              <Section service={service} runId={runId} statuses={["skipped"]} title="Skipped" description="Not run in this suite" />
            ) : null}
            {tab === "passed" ? (
              <Section service={service} runId={runId} statuses={["passed"]} title="Passed" description="Everything that behaved as documented" />
            ) : null}
            {tab === "all" ? (
              tabCount("all", counts.data) === 0 ? (
                <p className="note">This run recorded no results.</p>
              ) : (
                <>
                  <Section service={service} runId={runId} statuses={FAILED} title="Failed" description="Start here" />
                  <Section service={service} runId={runId} statuses={["skipped"]} title="Skipped" description="Not run in this suite" />
                  <Section service={service} runId={runId} statuses={["passed"]} title="Passed" description="Everything that behaved as documented" />
                </>
              )
            ) : null}
          </div>
        </>
      ) : null}
    </>
  );
}
