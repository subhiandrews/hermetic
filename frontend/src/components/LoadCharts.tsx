import { useMemo, useState } from "react";
import type { LoadRun } from "../api/types";
import { formatAt, formatNumber, metricUnit, timeline, type Slot, type Timeline } from "../lib/load";
import { plural } from "../lib/format";
import { TimeChart, type Line } from "./TimeChart";

function column(data: Timeline, pick: (slot: Slot) => number | null): Line["points"] {
  return data.slots.map((slot, index) => [index * data.group, slot ? pick(slot) : null]);
}

function NumbersTable({ data }: { data: Timeline }) {
  const [open, setOpen] = useState(false);
  const seconds = [
    ...new Set([
      ...data.slots.flatMap((slot) => (slot ? [slot.second] : [])),
      ...data.metrics.flatMap((metric) => [...metric.values.keys()]),
    ]),
  ].sort((a, b) => a - b);
  const cell = (value: number | null | undefined) =>
    value === null || value === undefined ? "–" : formatNumber(value);
  return (
    <details className="numbers" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary>The same numbers as a table</summary>
      {open ? (
        <div className="table-wrap numbers-wrap" tabIndex={0} role="region" aria-label="Numbers, scrollable">
          <table className="grid grid-numbers">
            <thead>
              <tr>
                {["Time", "Asked/s", "Sent/s", "Completed/s", "p50 ms", "p95 ms", "p99 ms", "Errors", "In flight"].map(
                  (name) => (
                    <th key={name} scope="col">
                      {name}
                    </th>
                  ),
                )}
                {data.metrics.map((metric) => {
                  const { title, unit } = metricUnit(metric.name);
                  return (
                    <th key={metric.key} scope="col">
                      {title} {unit}
                    </th>
                  );
                })}
              </tr>
            </thead>
            <tbody>
              {seconds.map((second) => {
                const slot = data.slots[second / data.group];
                return (
                  <tr key={second} className="tabular">
                    <th scope="row">{formatAt(second)}</th>
                    <td>{cell(slot?.asked)}</td>
                    <td>{cell(slot?.sent)}</td>
                    <td>{cell(slot?.completed)}</td>
                    <td>{cell(slot?.p50)}</td>
                    <td>{cell(slot?.p95)}</td>
                    <td>{cell(slot?.p99)}</td>
                    <td>{slot?.errorClasses || cell(slot?.errors)}</td>
                    <td>{cell(slot?.inFlight)}</td>
                    {data.metrics.map((metric) => {
                      const value = metric.values.get(second);
                      return <td key={metric.key}>{cell(value === undefined ? null : value / metricUnit(metric.name).scale)}</td>;
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : null}
    </details>
  );
}

/** A run over time: rate, latency, errors and whatever the run sampled, on one time axis. */
export function LoadCharts({ run }: { run: LoadRun }) {
  const data = useMemo(() => timeline(run.series, run.samples), [run]);
  const [cursor, setCursor] = useState<number | null>(null);
  const markers = run.findings.flatMap((finding, index) =>
    finding.at_second === null || finding.at_second < 0 || finding.at_second > data.end
      ? []
      : [{ second: finding.at_second, label: String(index + 1) }],
  );
  // The cursor rests on a point that was recorded: the group the pointer or key is in.
  const at = cursor === null ? null : Math.floor(cursor / data.group) * data.group;
  const shared = { end: data.end, cursor: at, onCursor: setCursor, markers };

  const onKeyDown = (event: React.KeyboardEvent) => {
    const now = at ?? 0;
    const next: Record<string, number | null> = {
      ArrowLeft: Math.max(0, now - data.group),
      ArrowRight: at === null ? 0 : Math.min(data.end, now + data.group),
      Home: 0,
      End: data.end,
      Escape: null,
    };
    if (!(event.key in next)) return;
    event.preventDefault();
    setCursor(next[event.key] ?? null);
  };

  if (data.slots.length === 0 && data.metrics.length === 0) {
    return <p className="note">This run recorded no measurements over time.</p>;
  }
  return (
    <div className="stack-16">
      <p className="small muted" role="status">
        {at === null ? "Point at a chart, or focus them and use the arrow keys, to read one moment." : `At ${formatAt(at)}.`}
        {data.group > 1 ? ` Each point covers ${data.group} seconds and shows the worst of them.` : ""}
        {markers.length ? ` Numbered lines mark where ${plural(markers.length, "finding")} began.` : ""}
      </p>
      <div
        className="charts"
        tabIndex={0}
        role="group"
        aria-label="Charts over time; arrow keys move the time cursor"
        onKeyDown={onKeyDown}
      >
        {data.slots.length ? (
          <>
            <TimeChart
              {...shared}
              title="Request rate"
              unit="req/s"
              lines={[
                // Drawn last, dashed, so it stays visible where the two are equal.
                { name: "Completed", tone: "s1", points: column(data, (slot) => slot.completed) },
                { name: "Asked", tone: "asked", points: column(data, (slot) => slot.asked) },
              ]}
            />
            <TimeChart
              {...shared}
              title="Latency"
              unit="ms"
              limit={run.profile.slo.p99_ms}
              lines={[
                { name: "p50", tone: "s1", points: column(data, (slot) => slot.p50) },
                { name: "p95", tone: "s2", points: column(data, (slot) => slot.p95) },
                { name: "p99", tone: "s3", points: column(data, (slot) => slot.p99) },
              ]}
            />
            {data.slots.some((slot) => slot && slot.errors > 0) ? (
              <TimeChart
                {...shared}
                title="Errors"
                unit="per second"
                lines={[{ name: "Errors", tone: "bad", points: column(data, (slot) => slot.errors) }]}
              />
            ) : (
              <p>
                <span className="strong">Errors</span> <span className="muted">none recorded</span>
              </p>
            )}
          </>
        ) : null}
        {data.metrics.map((metric) => {
          const { title, unit, scale } = metricUnit(metric.name);
          const points: Line["points"] = [...metric.values]
            .sort(([a], [b]) => a - b)
            .map(([second, value]) => [second, value / scale]);
          const shown = metric.source ? `${title} · ${metric.source}` : title;
          return <TimeChart {...shared} key={metric.key} title={shown} unit={unit} lines={[{ name: title, tone: "s1", points }]} />;
        })}
      </div>
      <NumbersTable data={data} />
    </div>
  );
}
