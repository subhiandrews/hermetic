import { Link, useParams, useSearchParams } from "react-router-dom";
import { useResult, useRuns } from "../api/hooks";
import type { Exchange, LogExcerpt, TestResult } from "../api/types";
import { CauseTag, StatePill, statusLabel } from "../components/Badges";
import { CopyButton } from "../components/CopyButton";
import { ChevronLeft } from "../components/Icons";
import { Breadcrumb, ErrorNote, Loading } from "../components/Parts";
import { causeWords } from "../lib/causes";
import { formatMs, formatStarted, formatWhen, plural } from "../lib/format";
import { useTitle } from "../lib/useTitle";
import { runPath } from "./HistoryPage";
import { versionLabel } from "./ServicesPage";

function headerLines(headers: Record<string, string>): string[] {
  return Object.entries(headers).map(([name, value]) => `${name}: ${value}`);
}

export function requestText(exchange: Exchange): string {
  const lines = [`${exchange.method} ${exchange.url}`, ...headerLines(exchange.request_headers)];
  if (exchange.request_body !== null && exchange.request_body !== "") {
    lines.push("", exchange.request_body);
    if (exchange.request_body_complete === false) lines.push("(the body above is not complete)");
  } else if (exchange.request_body_dropped) {
    lines.push("", "(the body was not kept)");
  }
  return lines.join("\n");
}

export function responseText(exchange: Exchange): string {
  if (exchange.status_code === null) {
    return `No response (${exchange.no_response ?? "none arrived"}).`;
  }
  const lines = headerLines(exchange.response_headers);
  if (exchange.response_body !== null && exchange.response_body !== "") {
    lines.push("", exchange.response_body);
  } else if (exchange.response_body_dropped) {
    lines.push("", "(the body was not kept)");
  }
  return lines.join("\n");
}

function Code({ children }: { children: string }) {
  return (
    <div className="code" tabIndex={0} role="region" aria-label="Code, scrollable">
      <pre>{children}</pre>
    </div>
  );
}

function ExchangeView({ exchange, index, count }: { exchange: Exchange; index: number; count: number }) {
  const answer =
    exchange.status_code === null ? "No response" : `Response · ${exchange.status_code}`;
  return (
    <div className="stack-16">
      {count > 1 ? (
        <h3 className="exchange-title">
          Request {index + 1} of {count}
          {exchange.anonymous ? " · sent without a credential" : ""}
          {exchange.identity ? ` · as ${exchange.identity}` : ""}
        </h3>
      ) : null}
      <div className="stack-8">
        <span className="eyebrow">Request</span>
        <Code>{requestText(exchange)}</Code>
      </div>
      <div className="stack-8">
        <span className="eyebrow">
          {answer} · {formatMs(exchange.duration_ms)}
        </span>
        <Code>{responseText(exchange)}</Code>
      </div>
    </div>
  );
}

function LogView({ excerpt, testId }: { excerpt: LogExcerpt; testId: string }) {
  const marks = new Map<number, string>();
  for (const mark of excerpt.marks ?? []) marks.set(mark.line, mark.test_id);
  const lines = excerpt.text.split("\n");
  return (
    <div className="stack-8">
      <span className="eyebrow">
        {excerpt.source}
        {excerpt.truncated ? " · cut short" : ""}
      </span>
      {excerpt.error ? <p className="small muted">Could not be read: {excerpt.error}</p> : null}
      {excerpt.text ? (
        <div className="code" tabIndex={0} role="region" aria-label={`Log from ${excerpt.source}, scrollable`}>
          {lines.map((line, index) => {
            const owner = marks.get(index);
            return (
              <pre key={index} className={owner === undefined ? undefined : "mark"}>
                {line}
                {owner !== undefined && owner !== testId ? `  ← trace id of ${owner}` : ""}
              </pre>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

function Detail({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  );
}

function Details({ result, runLink, runLabel }: { result: TestResult; runLink: string; runLabel: string }) {
  return (
    <aside aria-label="Test details" className="card side">
      <h2>Details</h2>
      <dl>
        {result.operation_id ? <Detail label="Operation">{result.operation_id}</Detail> : null}
        {result.cause ? <Detail label="Cause">{causeWords(result.cause).title}</Detail> : null}
        {result.cause_status !== null && result.cause_status !== undefined ? (
          <Detail label="Status code">{result.cause_status}</Detail>
        ) : null}
        <Detail label="Duration">{formatMs(result.duration_ms)}</Detail>
        {result.started_at ? <Detail label="Started">{formatStarted(result.started_at)}</Detail> : null}
        {result.trace_id ? (
          <Detail label="Trace id">
            <span className="mono small wrap">{result.trace_id}</span>
          </Detail>
        ) : null}
        <Detail label="Run">
          <Link className="c-link strong run-link" to={runLink}>
            {runLabel}
          </Link>
        </Detail>
      </dl>
    </aside>
  );
}

export function TestPage() {
  const { service = "", runId = "" } = useParams();
  const [params] = useSearchParams();
  const testId = params.get("id") ?? "";
  const runs = useRuns(service);
  const result = useResult(service, runId, testId);
  const run = runs.data?.find((item) => item.run_id === runId);
  const when = run ? formatWhen(run.started_at) : runId;
  useTitle(testId);

  const data = result.data;
  const failed = data ? data.status === "failed" || data.status === "error" : false;
  const backTab = failed ? "failed" : "all";
  const logs = (data?.logs ?? []).filter((excerpt) => excerpt.text || excerpt.error);
  const runLabel = `${service}${run?.service_version ? ` ${versionLabel(run.service_version)}` : ""}, ${when.toLowerCase()}`;

  return (
    <>
      <Breadcrumb
        items={[
          { label: "Services", to: "/" },
          { label: service, to: `/services/${encodeURIComponent(service)}` },
          { label: when, to: runPath({ service, run_id: runId }) },
          { label: testId },
        ]}
      />
      {result.isPending ? <Loading what="the test" /> : null}
      {result.isError ? (
        <ErrorNote error={result.error} what="this test" onRetry={() => void result.refetch()} />
      ) : null}
      {data ? (
        <>
          <div className="stack-10">
            <div className="title-row">
              <h1 className="mono title-test">{data.test_id}</h1>
              {data.status === "passed" || failed ? (
                <StatePill failing={failed} words={["Failed", "Passed"]} />
              ) : (
                <span className="pill pill-skip">{statusLabel(data.status)}</span>
              )}
              <CauseTag cause={data.cause} />
            </div>
            <Link className="back" to={runPath({ service, run_id: runId }, backTab)}>
              <ChevronLeft />
              {failed ? "Back to all failures in this run" : "Back to this run"}
            </Link>
          </div>

          <div className="split">
            <div className="main-col">
              {data.message || data.cause_detail ? (
                <section aria-label="What went wrong" className={`card callout ${failed ? "callout-fail" : ""}`}>
                  <h2 className={failed ? "c-fail" : undefined}>{failed ? "What went wrong" : "Message"}</h2>
                  {data.cause_detail ? <p>{data.cause_detail}</p> : null}
                  {data.message ? <pre className="message">{data.message}</pre> : null}
                </section>
              ) : null}

              {data.curl ? (
                <section aria-label="Reproduce with curl" className="card block">
                  <div className="block-head">
                    <h2>Reproduce with curl</h2>
                    <CopyButton
                      label="Copy"
                      payload={() => ({ text: data.curl ?? "", done: "Copied" })}
                    />
                  </div>
                  <Code>{data.curl}</Code>
                </section>
              ) : null}

              {(data.warnings ?? []).length > 0 ? (
                <section aria-label="Warnings" className="card block">
                  <h2>Warnings</h2>
                  <ul className="plain">
                    {(data.warnings ?? []).map((warning, index) => (
                      <li key={index}>{warning}</li>
                    ))}
                  </ul>
                </section>
              ) : null}

              <section aria-label="Request and response" className="card block">
                <div className="block-head">
                  <h2>Request and response</h2>
                </div>
                {data.exchanges.length === 0 ? (
                  <p className="note">This test sent no request.</p>
                ) : (
                  data.exchanges.map((exchange, index) => (
                    <ExchangeView key={index} exchange={exchange} index={index} count={data.exchanges.length} />
                  ))
                )}
              </section>

              {logs.length > 0 ? (
                <section aria-label="Service logs" className="card block">
                  <div className="block-head">
                    <h2>Service logs around this request</h2>
                    <span className="small muted">
                      {data.trace_id ? "Lines with its trace id are marked" : plural(logs.length, "source")}
                    </span>
                  </div>
                  {logs.map((excerpt, index) => (
                    <LogView key={index} excerpt={excerpt} testId={data.test_id} />
                  ))}
                </section>
              ) : null}
            </div>
            <Details result={data} runLink={runPath({ service, run_id: runId })} runLabel={runLabel} />
          </div>
        </>
      ) : null}
    </>
  );
}
