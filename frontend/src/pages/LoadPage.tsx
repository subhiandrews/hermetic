import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useLoad } from "../api/hooks";
import type { LoadExemplar, LoadFinding, LoadRun } from "../api/types";
import { CopyButton } from "../components/CopyButton";
import { LoadCharts } from "../components/LoadCharts";
import { Breadcrumb, Code, ErrorNote, Loading } from "../components/Parts";
import { formatMs, formatStarted, formatWhen, plural } from "../lib/format";
import { findingWords, formatAt, formatNumber, formatSpan, kindWords, loadsPath, stoppedWords } from "../lib/load";
import { useTitle } from "../lib/useTitle";
import { runPath } from "./HistoryPage";
import { LogView, requestText, responseText } from "./TestPage";

/** A command with a copy button. */
function Command({ title, text }: { title: string; text: string }) {
  return (
    <div className="stack-8">
      <div className="block-head">
        <span className="eyebrow">{title}</span>
        <CopyButton label="Copy" payload={() => ({ text, done: "Copied" })} />
      </div>
      <Code>{text}</Code>
    </div>
  );
}

/** What to know before trusting the figures: shown above them. */
function Notes({ run }: { run: LoadRun }) {
  const notes: string[] = [];
  if (run.partial) notes.push("This run was cut short, so the record is incomplete.");
  if (run.stopped_because === "generator_limit") {
    notes.push("The load could not be sent as fast as asked, so rates above what was sent were not tested.");
  }
  notes.push(...run.notes);
  if (run.series_omitted > 0) notes.push(`${plural(run.series_omitted, "second")} of the series were left out of the record.`);
  if (run.samples_omitted > 0) notes.push(`${plural(run.samples_omitted, "sample")} were left out of the record.`);
  if (run.findings_omitted > 0) notes.push(`${plural(run.findings_omitted, "finding")} were left out of the record.`);
  if (notes.length === 0) return null;
  return (
    <section aria-label="Notes" className="alert alert-warn notes">
      <h2>Before reading the figures</h2>
      <ul className="plain">
        {notes.map((note, index) => (
          <li key={index} className="wrap">
            {note}
          </li>
        ))}
      </ul>
    </section>
  );
}

function Facts({ label, items }: { label: string; items: string[] }) {
  if (items.length === 0) return null;
  return (
    <div className="stack-6">
      <span className="eyebrow">{label}</span>
      <ul className="plain">
        {items.map((item, index) => (
          <li key={index} className="wrap">
            {item}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Finding({
  finding,
  number,
  hasExample,
  onExample,
}: {
  finding: LoadFinding;
  number: number;
  hasExample: boolean;
  onExample: () => void;
}) {
  return (
    <article className="card block finding">
      <div className="group-head">
        <span className="tag tag-fail">
          {number}. {findingWords(finding.kind)}
        </span>
        <h3 className="wrap">{finding.title}</h3>
        {finding.at_second === null ? null : <span className="small muted">at {formatAt(finding.at_second)}</span>}
        {finding.confidence ? <span className="small muted">Confidence: {finding.confidence}</span> : null}
      </div>
      {finding.detail ? <p className="wrap">{finding.detail}</p> : null}
      <Facts label="Evidence" items={finding.evidence} />
      <Facts label="Probable causes (ideas, not conclusions)" items={finding.probable_causes} />
      {finding.repro ? <Command title="Reproduce" text={finding.repro} /> : null}
      {hasExample ? (
        <button type="button" className="link-btn self-start" onClick={onExample}>
          See the example request
        </button>
      ) : null}
    </article>
  );
}

function Example({
  example,
  index,
  open,
  onToggle,
}: {
  example: LoadExemplar;
  index: number;
  open: boolean;
  onToggle: (open: boolean) => void;
}) {
  const exchange = example.exchange;
  const status = exchange.status_code === null ? "No response" : String(exchange.status_code);
  return (
    <details
      id={`example-${index}`}
      className="card example"
      open={open}
      onToggle={(event) => onToggle(event.currentTarget.open)}
    >
      <summary>
        <span className="strong">{example.reason}</span>{" "}
        <span className="mono wrap">
          {exchange.method} {exchange.url}
        </span>{" "}
        <span className="muted small">
          {status} · {formatMs(exchange.duration_ms)}
          {example.at_second === null ? "" : ` · at ${formatAt(example.at_second)}`}
        </span>
      </summary>
      {open ? (
        <div className="stack-16 example-body">
          {example.curl ? <Command title="curl" text={example.curl} /> : <p className="note">No curl was kept.</p>}
          <div className="stack-8">
            <span className="eyebrow">Request</span>
            <Code>{requestText(exchange)}</Code>
          </div>
          <div className="stack-8">
            <span className="eyebrow">Response · {status}</span>
            <Code>{responseText(exchange)}</Code>
          </div>
          {example.trace_id ? <p className="small muted wrap">Trace id {example.trace_id}</p> : null}
        </div>
      ) : null}
    </details>
  );
}

function Asked({ run }: { run: LoadRun }) {
  const profile = run.profile;
  const percent = profile.slo.error_rate === null ? null : `${formatNumber(profile.slo.error_rate * 100)}%`;
  const facts: [string, string][] = [
    ["Target", run.target],
    ["Profile", profile.shape],
    ["Rate", `${formatNumber(profile.start_rps)} to ${formatNumber(profile.max_rps)} req/s`],
    ["Step", profile.step_seconds > 0 ? formatSpan(profile.step_seconds) : "–"],
    ["Hold", profile.hold_seconds > 0 ? formatSpan(profile.hold_seconds) : "–"],
    ["Most in flight", profile.max_concurrency > 0 ? String(profile.max_concurrency) : "–"],
    ["p99 limit", profile.slo.p99_ms === null ? "Not checked" : `${formatNumber(profile.slo.p99_ms)} ms`],
    ["Error limit", percent ?? "Not checked"],
    ["Writes", profile.writes ? "The mix could change data" : "Reads only"],
    ["Time budget", formatSpan(run.budget_s)],
    ["Hermetic", run.tool_version || "–"],
  ];
  return (
    <section aria-label="What was asked" className="card block">
      <h2>What was asked</h2>
      <dl className="facts">
        {facts.map(([name, value]) => (
          <div key={name}>
            <dt>{name}</dt>
            <dd className="wrap">{value}</dd>
          </div>
        ))}
      </dl>
      <Facts label="Operations loaded" items={profile.operations} />
      {profile.command ? <Command title="Run it again" text={profile.command} /> : null}
    </section>
  );
}

function LoadView({ run }: { run: LoadRun }) {
  const [open, setOpen] = useState<ReadonlySet<number>>(new Set());
  const toggle = (index: number, now: boolean) =>
    setOpen((before) => {
      if (before.has(index) === now) return before;
      const after = new Set(before);
      if (now) after.add(index);
      else after.delete(index);
      return after;
    });
  const show = (index: number) => {
    toggle(index, true);
    document.getElementById(`example-${index}`)?.scrollIntoView?.({ block: "start" });
  };
  const logs = run.log_excerpts.filter((excerpt) => excerpt.text || excerpt.error);

  return (
    <>
      <div className="stack-6">
        <div className="title-row">
          <h1>{kindWords(run.kind)} run</h1>
          {run.partial ? <span className="pill pill-skip">Partial</span> : null}
        </div>
        <p className="lead">
          {formatStarted(run.started_at)} · {formatSpan(run.elapsed_s)} of {formatSpan(run.budget_s)} ·{" "}
          {stoppedWords(run.stopped_because)}
        </p>
        {run.parent_run_id ? (
          <Link className="back" to={runPath({ service: run.service, run_id: run.parent_run_id })}>
            The test run it came with →
          </Link>
        ) : null}
      </div>

      <Notes run={run} />

      <section aria-labelledby="findings-h" className="stack-12">
        <h2 id="findings-h">Findings</h2>
        {run.findings.length === 0 ? (
          <p className="note">No findings.</p>
        ) : (
          run.findings.map((finding, index) => (
            <Finding
              key={index}
              finding={finding}
              number={index + 1}
              hasExample={finding.exemplar !== null && run.exemplars[finding.exemplar] !== undefined}
              onExample={() => show(finding.exemplar as number)}
            />
          ))
        )}
      </section>

      <section aria-labelledby="time-h" className="card block">
        <h2 id="time-h">Over time</h2>
        <LoadCharts run={run} />
      </section>

      <Asked run={run} />

      {run.exemplars.length > 0 ? (
        <section aria-labelledby="examples-h" className="stack-12">
          <h2 id="examples-h">Example requests</h2>
          {run.exemplars.map((example, index) => (
            <Example
              key={index}
              example={example}
              index={index}
              open={open.has(index)}
              onToggle={(now) => toggle(index, now)}
            />
          ))}
        </section>
      ) : null}

      {logs.length > 0 ? (
        <section aria-label="Service logs" className="card block">
          <h2>Service logs</h2>
          {logs.map((excerpt, index) => (
            <LogView key={index} excerpt={excerpt} testId="" />
          ))}
        </section>
      ) : null}
    </>
  );
}

export function LoadPage() {
  const { service = "", loadId = "" } = useParams();
  const load = useLoad(service, loadId);
  const when = load.data ? formatWhen(load.data.started_at) : loadId;
  useTitle(`${service} load run`);

  return (
    <>
      <Breadcrumb
        items={[
          { label: "Services", to: "/" },
          { label: service, to: `/services/${encodeURIComponent(service)}` },
          { label: "Load runs", to: loadsPath(service) },
          { label: when },
        ]}
      />
      {load.isPending ? <Loading what="the load run" /> : null}
      {load.isError ? <ErrorNote error={load.error} what="this load run" onRetry={() => void load.refetch()} /> : null}
      {load.data ? <LoadView key={load.data.load_id} run={load.data} /> : null}
    </>
  );
}
