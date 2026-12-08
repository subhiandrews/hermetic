import { useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { formatNumber } from "../lib/load";
import { TimeChart, type Line, type Tone } from "./TimeChart";

/** One run on a trend, in the order drawn: oldest first. */
export interface TrendRun {
  key: string;
  when: string; // the full name, for the readout and the table
  day: string; // short, for the axis
  note: string; // what tells it apart: a version, or what a load run was asked to do
  to: string;
}

export interface TrendChart {
  title: string;
  unit: string;
  lines: { name: string; tone: Tone; values: (number | null)[] }[];
}

/** Charts that share an x axis of runs, with the same figures as a table. */
export function TrendGroup({ label, runs, charts }: { label: string; runs: TrendRun[]; charts: TrendChart[] }) {
  const navigate = useNavigate();
  const [cursor, setCursor] = useState<number | null>(null);
  const [table, setTable] = useState(false);
  const end = runs.length - 1;
  const at = cursor === null || cursor > end ? null : cursor;
  const here = at === null ? undefined : runs[at];
  // A chart with no figure at all says nothing, so it is left out.
  const shown = charts
    .map((chart) => ({ ...chart, lines: chart.lines.filter((line) => line.values.some((value) => value !== null)) }))
    .filter((chart) => chart.lines.length > 0);
  const open = (index: number) => {
    const run = runs[index];
    if (run) void navigate(run.to);
  };
  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.key === "Enter" && at !== null) return open(at);
    const next: Record<string, number | null> = {
      ArrowLeft: at === null ? end : Math.max(0, at - 1),
      ArrowRight: at === null ? 0 : Math.min(end, at + 1),
      Home: 0,
      End: end,
      Escape: null,
    };
    if (!(event.key in next)) return;
    event.preventDefault();
    setCursor(next[event.key] ?? null);
  };

  return (
    <div className="stack-16">
      <p className="small muted" role="status">
        {here
          ? `${here.when} · ${here.note}. Click, or press Enter, to open it.`
          : "Oldest on the left. Point at a chart, or focus them and use the arrow keys, to read one run."}
      </p>
      <div
        className="charts trend-charts"
        tabIndex={0}
        role="group"
        aria-label={`${label} charts; arrow keys move between runs, Enter opens one`}
        onKeyDown={onKeyDown}
      >
        {shown.map((chart) => (
          <TimeChart
            key={chart.title}
            title={chart.title}
            unit={chart.unit}
            lines={chart.lines.map(
              (line): Line => ({ ...line, points: line.values.map((value, index) => [index, value]) }),
            )}
            end={end}
            cursor={at}
            onCursor={setCursor}
            onPick={open}
            markers={[]}
            whole={chart.unit === ""}
            xLabel={(index) => runs[index]?.day ?? ""}
            dots
          />
        ))}
      </div>
      <details className="numbers" onToggle={(event) => setTable(event.currentTarget.open)}>
        <summary>The same numbers as a table</summary>
        {table ? (
          <div className="table-wrap numbers-wrap" tabIndex={0} role="region" aria-label={`${label} numbers`}>
            <table className="grid grid-numbers">
              <thead>
                <tr>
                  <th scope="col">Run</th>
                  <th scope="col">What it was</th>
                  {shown.flatMap((chart) =>
                    chart.lines.map((line) => (
                      <th key={`${chart.title}-${line.name}`} scope="col">
                        {chart.title}: {line.name} {chart.unit}
                      </th>
                    )),
                  )}
                </tr>
              </thead>
              <tbody>
                {runs
                  .map((run, index) => (
                    <tr key={run.key} className="tabular">
                      <th scope="row">
                        <Link className="c-link" to={run.to}>
                          {run.when}
                        </Link>
                      </th>
                      <td>{run.note}</td>
                      {shown.flatMap((chart) =>
                        chart.lines.map((line) => {
                          const value = line.values[index];
                          return (
                            <td key={`${chart.title}-${line.name}`}>
                              {value === null || value === undefined ? "–" : formatNumber(value)}
                            </td>
                          );
                        }),
                      )}
                    </tr>
                  ))
                  .reverse()}
              </tbody>
            </table>
          </div>
        ) : null}
      </details>
    </div>
  );
}
