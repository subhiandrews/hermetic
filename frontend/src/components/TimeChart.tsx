import { useEffect, useRef, useState } from "react";
import { formatAt, formatNumber, ticks } from "../lib/load";

export type Tone = "s1" | "s2" | "s3" | "asked" | "bad" | "good" | "warn";

export interface Line {
  name: string;
  tone: Tone;
  /** In order along the x axis (seconds, or a run's place); a null value is a gap in the line. */
  points: [x: number, value: number | null][];
}

interface Props {
  title: string;
  unit: string;
  lines: Line[];
  end: number;
  cursor: number | null;
  onCursor: (second: number | null) => void;
  /** Where findings began, drawn as numbered rules. */
  markers: { second: number; label: string }[];
  /** A limit the run was asked to stay within, drawn when it is near enough to the data. */
  limit?: number | null;
  /** What an x position is called; seconds from the start of a run unless given. */
  xLabel?: (x: number) => string;
  /** Mark every point: for points that are each a thing of their own, such as runs. */
  dots?: boolean;
  /** The values are counts, so the axis has no fractions. */
  whole?: boolean;
  /** Called when the chart is clicked, with the x position clicked. */
  onPick?: (x: number) => void;
}

const HEIGHT = 170;
const LEFT = 56;
const RIGHT = 12;
const TOP = 14;
const BOTTOM = 22;
const FALLBACK_WIDTH = 900;

function useWidth() {
  const ref = useRef<HTMLDivElement>(null);
  const [width, setWidth] = useState(FALLBACK_WIDTH);
  useEffect(() => {
    const node = ref.current;
    if (!node || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      if (entry && entry.contentRect.width > 0) setWidth(entry.contentRect.width);
    });
    observer.observe(node);
    return () => observer.disconnect();
  }, []);
  return { ref, width };
}

/** The value of the point at or nearest to `second`. */
function valueAt(points: Line["points"], second: number): number | null {
  let best: Line["points"][number] | null = null;
  for (const point of points) {
    if (best === null || Math.abs(point[0] - second) < Math.abs(best[0] - second)) best = point;
  }
  return best?.[1] ?? null;
}

export function TimeChart(props: Props) {
  const { title, unit, lines, end, cursor, onCursor, markers, limit, xLabel = formatAt, dots, whole, onPick } = props;
  const { ref, width } = useWidth();
  let max = 0;
  for (const line of lines) for (const [, value] of line.points) if (value !== null && value > max) max = value;
  // A limit far above the data would flatten it, so it is named instead of drawn.
  const drawLimit = typeof limit === "number" && limit <= max * 3;
  const all = ticks(drawLimit ? Math.max(max, limit) : max);
  const steps = whole ? all.filter((step) => Number.isInteger(step)) : all;
  const top = steps[steps.length - 1] as number;
  const inner = Math.max(width - LEFT - RIGHT, 1);
  const x = (second: number) => LEFT + (end > 0 ? (second / end) * inner : inner / 2);
  const y = (value: number) => TOP + (1 - Math.max(value, 0) / top) * (HEIGHT - TOP - BOTTOM);
  const wanted = width < 500 ? 3 : 6;
  // Only whole positions are named: a run's place is never a fraction.
  const times = end > 0 ? ticks(end, wanted).filter((at) => at <= end && Number.isInteger(at)) : [0];
  const under = (clientX: number, box: Element) => {
    const share = (clientX - box.getBoundingClientRect().left - LEFT) / inner;
    return Math.round(Math.min(1, Math.max(0, share)) * end);
  };
  const suffix = unit ? ` ${unit}` : "";

  const every = dots === true;
  const path = (points: Line["points"]): { line: string; dots: [number, number][] } => {
    let text = "";
    const dots: [number, number][] = [];
    points.forEach(([second, value], index) => {
      if (value === null) return;
      const joined = index > 0 && points[index - 1]?.[1] !== null;
      const goesOn = index + 1 < points.length && points[index + 1]?.[1] !== null;
      text += `${joined ? "L" : "M"}${x(second).toFixed(1)} ${y(value).toFixed(1)}`;
      if (every || (!joined && !goesOn)) dots.push([x(second), y(value)]);
    });
    return { line: text, dots };
  };

  return (
    <figure className="chart">
      <figcaption className="chart-head">
        <span className="strong">
          {title}
          {unit ? <span className="muted small"> ({unit})</span> : null}
        </span>
        <span className="chart-keys small">
          {lines.map((line) => {
            const value = cursor === null ? undefined : valueAt(line.points, cursor);
            return (
              <span key={line.name} className="chart-key">
                {lines.length > 1 ? <span className={`key-stroke tone-${line.tone}`} aria-hidden="true" /> : null}
                {lines.length > 1 || cursor !== null ? line.name : null}
                {value === undefined ? null : (
                  <b className="tabular">{value === null ? "–" : `${formatNumber(value)}${suffix}`}</b>
                )}
              </span>
            );
          })}
          {typeof limit === "number" ? (
            <span className="muted">
              Limit {formatNumber(limit)}
              {suffix}
              {drawLimit ? " (dashed)" : ", above this chart"}
            </span>
          ) : null}
        </span>
      </figcaption>
      <div ref={ref}>
        <svg
          width={width}
          height={HEIGHT}
          className="chart-svg"
          role="img"
          aria-label={`${title} over ${dots ? "runs" : "time"}, highest ${formatNumber(max)}${suffix}`}
          onPointerMove={(event) => onCursor(under(event.clientX, event.currentTarget))}
          onClick={onPick ? (event) => onPick(under(event.clientX, event.currentTarget)) : undefined}
          onPointerLeave={() => onCursor(null)}
        >
          {steps.map((step) => (
            <g key={step}>
              <line className="chart-grid" x1={LEFT} x2={width - RIGHT} y1={y(step)} y2={y(step)} />
              <text className="chart-tick" x={LEFT - 8} y={y(step) + 4} textAnchor="end">
                {formatNumber(step)}
              </text>
            </g>
          ))}
          {times.map((second) => (
            <text key={second} className="chart-tick" x={x(second)} y={HEIGHT - 6} textAnchor={second === end && end > 0 ? "end" : "middle"}>
              {xLabel(second)}
            </text>
          ))}
          {markers.map((marker) => (
            <g key={`${marker.label}-${marker.second}`}>
              <line className="chart-marker" x1={x(marker.second)} x2={x(marker.second)} y1={TOP} y2={HEIGHT - BOTTOM} />
              <text className="chart-tick" x={x(marker.second)} y={10} textAnchor="middle">
                {marker.label}
              </text>
            </g>
          ))}
          {drawLimit ? <line className="chart-limit" x1={LEFT} x2={width - RIGHT} y1={y(limit)} y2={y(limit)} /> : null}
          {lines.map((line) => {
            const drawn = path(line.points);
            return (
              <g key={line.name} className={`tone-${line.tone}`}>
                <path className="chart-line" d={drawn.line} />
                {drawn.dots.map(([cx, cy]) => (
                  <circle key={cx} className="chart-dot" cx={cx} cy={cy} r={3} />
                ))}
              </g>
            );
          })}
          {cursor === null ? null : (
            <line className="chart-cursor" x1={x(cursor)} x2={x(cursor)} y1={TOP} y2={HEIGHT - BOTTOM} />
          )}
        </svg>
      </div>
    </figure>
  );
}
