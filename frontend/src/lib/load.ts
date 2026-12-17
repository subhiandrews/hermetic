import type { LoadBucket, ResourceSample } from "../api/types";

export function loadsPath(service: string): string {
  return `/services/${encodeURIComponent(service)}/loads`;
}

export function trendsPath(service: string): string {
  return `/services/${encodeURIComponent(service)}/trends`;
}

export function loadPath(load: { service: string; load_id: string }): string {
  return `${loadsPath(load.service)}/${encodeURIComponent(load.load_id)}`;
}

// A kind or stop reason the page does not know (a newer Hermetic) is shown as recorded.
const KINDS: Record<string, string> = {
  stress: "Stress",
  soak: "Soak",
  concurrency: "Concurrency",
  recovery: "Recovery",
  volume: "Volume",
};
const STOPPED: Record<string, string> = {
  completed: "Ran to the end",
  budget: "Time budget ran out",
  breakpoint_found: "Breaking point found",
  drift_confirmed: "Drift confirmed",
  outage: "Service stopped answering",
  interrupted: "Stopped by the user",
  generator_limit: "Load generator limit",
  recovered: "Recovered after the restart",
  unhealthy: "Over its limits before the kill",
};
const FINDINGS: Record<string, string> = {
  outage: "Outage",
  latency_knee: "Latency knee",
  error_spike: "Error spike",
  saturation: "Saturation",
  no_recovery: "No recovery",
  unconfirmed_breach: "Unconfirmed breach",
  drift: "Drift",
  still_down: "Container still down",
  page_error: "Page failed",
  paging_ignored: "Paging ignored",
  repeated_items: "Repeated items",
  oversized_page: "Oversized page",
  slow_deep_pages: "Slower with depth",
  slow_page: "Slow page",
  unpaged_list: "List without paging",
  burst_error: "Failed in a burst",
  duplicate_create: "Duplicate created",
  key_not_honoured: "Idempotency key not honoured",
  torn_update: "Mixed update",
};

const word = (words: Record<string, string>, key: string): string =>
  Object.hasOwn(words, key) ? (words[key] as string) : key;

export const kindWords = (kind: string) => word(KINDS, kind);
export const stoppedWords = (reason: string) => word(STOPPED, reason);
export const findingWords = (kind: string) => word(FINDINGS, kind);

/** "40s", "9m 20s", "1h 0m": a run's length. */
export function formatSpan(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  if (whole < 60) return `${whole}s`;
  if (whole < 3600) return whole % 60 ? `${Math.floor(whole / 60)}m ${whole % 60}s` : `${whole / 60}m`;
  return `${Math.floor(whole / 3600)}h ${Math.floor((whole % 3600) / 60)}m`;
}

/** "0:00", "9:20": an offset from the start of a run. */
export function formatAt(seconds: number): string {
  const whole = Math.max(0, Math.round(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

export function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return "–";
  const digits = Math.abs(value) >= 100 ? 0 : Math.abs(value) >= 10 ? 1 : 2;
  return value.toLocaleString("en-US", { maximumFractionDigits: digits });
}

/** The most points a chart draws; a longer series is merged into groups of equal length. */
export const MAX_POINTS = 600;

/** One group of seconds, holding the worst value seen in it: the fewest requests, the longest
 * latency, the most errors, so that a one-second spike or stall still shows. */
export interface Slot {
  second: number;
  asked: number;
  sent: number;
  completed: number;
  p50: number | null;
  p95: number | null;
  p99: number | null;
  errors: number;
  errorClasses: string;
  inFlight: number;
}

export interface Metric {
  key: string;
  name: string;
  source: string | null;
  values: Map<number, number>; // by the second its group starts
}

export interface Timeline {
  group: number; // seconds per point
  end: number; // the last second of the run's data
  slots: (Slot | null)[]; // one per group; null where nothing was recorded
  metrics: Metric[];
}

function worst(a: number | null, b: number | null): number | null {
  if (a === null) return b;
  return b === null ? a : Math.max(a, b);
}

export function timeline(series: LoadBucket[], samples: ResourceSample[]): Timeline {
  let end = 0;
  for (const item of series) end = Math.max(end, item.second);
  for (const item of samples) end = Math.max(end, item.second);
  // A record is bounded in length, not in the offsets it names: never size an array by them alone.
  end = Math.min(Math.max(end, 0), 7 * 24 * 3600);
  const group = Math.max(1, Math.ceil((end + 1) / MAX_POINTS));
  const slots: (Slot | null)[] = series.length ? new Array<Slot | null>(Math.floor(end / group) + 1).fill(null) : [];
  for (const bucket of series) {
    if (bucket.second < 0 || bucket.second > end) continue;
    const index = Math.floor(bucket.second / group);
    const errors = Object.values(bucket.errors).reduce((sum, count) => sum + count, 0);
    const classes = Object.entries(bucket.errors)
      .map(([name, count]) => `${name} × ${count}`)
      .join(", ");
    const held = slots[index];
    slots[index] = {
      second: index * group,
      asked: Math.max(held?.asked ?? 0, bucket.target_rps),
      sent: Math.min(held?.sent ?? Infinity, bucket.sent),
      completed: Math.min(held?.completed ?? Infinity, bucket.completed),
      p50: worst(held?.p50 ?? null, bucket.p50_ms),
      p95: worst(held?.p95 ?? null, bucket.p95_ms),
      p99: worst(held?.p99 ?? null, bucket.p99_ms),
      errors: Math.max(held?.errors ?? 0, errors),
      errorClasses: errors >= (held?.errors ?? 0) && errors > 0 ? classes : (held?.errorClasses ?? ""),
      inFlight: Math.max(held?.inFlight ?? 0, bucket.in_flight),
    };
  }
  const metrics = new Map<string, Metric>();
  for (const sample of samples) {
    if (sample.second < 0 || sample.second > end) continue;
    const key = JSON.stringify([sample.name, sample.source]);
    let metric = metrics.get(key);
    if (!metric) {
      metric = { key, name: sample.name, source: sample.source, values: new Map() };
      metrics.set(key, metric);
    }
    const second = Math.floor(sample.second / group) * group;
    metric.values.set(second, Math.max(metric.values.get(second) ?? -Infinity, sample.value));
  }
  return { group, end, slots, metrics: [...metrics.values()] };
}

/** A metric's title, unit and the factor its values are divided by. */
export function metricUnit(name: string): { title: string; unit: string; scale: number } {
  if (name === "memory_bytes") return { title: "Memory", unit: "MB", scale: 1024 * 1024 };
  if (name === "cpu_percent") return { title: "CPU", unit: "%", scale: 1 };
  return { title: name.charAt(0).toUpperCase() + name.slice(1), unit: "", scale: 1 };
}

/** Round axis steps from zero to at or above `max`: 0, 50, 100, 150. */
export function ticks(max: number, count = 4): number[] {
  // A tiny maximum would underflow the step to zero and never reach the top. A floor of 0.04 keeps
  // the four default steps at 0.01 or more, the finest a two-decimal label can tell apart.
  const top = max > 0 && Number.isFinite(max) ? Math.max(max, 0.04) : 1;
  const rough = top / count;
  const power = 10 ** Math.floor(Math.log10(rough));
  const step = ([1, 2, 5, 10].find((n) => n * power >= rough) ?? 10) * power;
  const result = [0];
  while ((result[result.length - 1] as number) < top) result.push(result.length * step);
  return result;
}
