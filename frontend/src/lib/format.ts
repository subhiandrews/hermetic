import type { RunSummary } from "../api/types";

const MINUTE = 60_000;
const HOUR = 60 * MINUTE;
const DAY = 24 * HOUR;

const clock = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit", hour12: false });
const clockSeconds = new Intl.DateTimeFormat(undefined, {
  hour: "2-digit",
  minute: "2-digit",
  second: "2-digit",
  hour12: false,
});
const monthDay = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric" });

function startOfDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

/** "Today, 09:42", "Yesterday, 17:20" or "Nov 30, 16:48", in the viewer's time zone. */
export function formatWhen(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const days = Math.round((startOfDay(now) - startOfDay(date)) / DAY);
  const time = clock.format(date);
  if (days === 0) return `Today, ${time}`;
  if (days === 1) return `Yesterday, ${time}`;
  return `${monthDay.format(date)}, ${time}`;
}

/** "Dec 2": a place on an axis of runs. */
export function formatDay(iso: string): string {
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? iso : monthDay.format(date);
}

/** "Dec 2, 09:42:31": a test's start. */
export function formatStarted(iso: string): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  return `${monthDay.format(date)}, ${clockSeconds.format(date)}`;
}

/** "12 minutes ago", "Yesterday", "2 days ago". */
export function timeAgo(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const elapsed = Math.max(0, now.getTime() - date.getTime());
  const plural = (n: number, unit: string) => `${n} ${unit}${n === 1 ? "" : "s"} ago`;
  if (elapsed < MINUTE) return "Just now";
  if (elapsed < HOUR) return plural(Math.floor(elapsed / MINUTE), "minute");
  if (elapsed < DAY) return plural(Math.floor(elapsed / HOUR), "hour");
  const days = Math.round((startOfDay(now) - startOfDay(date)) / DAY);
  if (days <= 1) return "Yesterday";
  return plural(days, "day");
}

/**
 * "30 ms", "2.5 s", "4m 12s". The total is rounded to each display unit before it is split, so no
 * unit shows its own overflow ("1000 ms", "60.0 s", "1m 60s").
 */
export function formatMs(ms: number): string {
  const wholeMs = Math.round(ms);
  if (wholeMs < 1000) return `${wholeMs} ms`;
  const tenths = Math.round(ms / 100);
  if (tenths < 600) return `${(tenths / 10).toFixed(1)} s`;
  const seconds = Math.round(ms / 1000);
  return `${Math.floor(seconds / 60)}m ${seconds % 60}s`;
}

export function total(run: RunSummary): number {
  return run.passed + run.failed + run.errors + run.skipped;
}

/** A run with a failed or errored test is a failed run. */
export function isFailing(run: RunSummary): boolean {
  return run.failed + run.errors > 0;
}

/**
 * Whole percent of tests that passed, rounded down: 1999 of 2000 must not read 100% beside a
 * failure. Null for a run with no tests.
 */
export function passRate(run: RunSummary): number | null {
  const all = total(run);
  return all === 0 ? null : Math.floor((run.passed * 100) / all);
}

export function plural(count: number, word: string): string {
  return `${count} ${word}${count === 1 ? "" : "s"}`;
}

/** "in 5 days", "in 3 hours", "in a few minutes", or "expired" once the time has passed. */
export function timeUntil(iso: string, now: Date = new Date()): string {
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return iso;
  const left = date.getTime() - now.getTime();
  if (left <= 0) return "expired";
  if (left < HOUR) return "in a few minutes";
  if (left < DAY) return `in ${plural(Math.floor(left / HOUR), "hour")}`;
  return `in ${plural(Math.floor(left / DAY), "day")}`;
}

/** An axis's counts as a stored run may hold them out of range: never negative, and `covered` never
 * above `total`, as the share is clamped and as the reports print them. */
export function axisCounts(axis: { covered: number; total: number }): { covered: number; total: number } {
  const total = Math.max(axis.total, 0);
  return { covered: Math.min(Math.max(axis.covered, 0), total), total };
}

/** The covered share of an axis, one decimal ("62.5"); null when the spec declares none of it. */
export function axisPercent(axis: { covered: number; total: number }): string | null {
  if (axis.total <= 0) return null;
  // Halves round to even like the server's `percent()`. The two can still differ on a share that
  // is not exact in binary, so the page is the run's own figure and the history headline the server's.
  // A stored axis can be out of range (the server only refuses one it receives): clamp to 0..100.
  const scaled = Math.min(1000, Math.max(0, (1000 * axis.covered) / axis.total));
  const floor = Math.floor(scaled);
  const rounded = scaled - floor === 0.5 ? floor + (floor % 2) : Math.round(scaled);
  const value = rounded / 10;
  return Number.isInteger(value) ? String(value) : value.toFixed(1);
}

/** A headline percent from the API ("62.5%"), or a dash when the run has none. Null, absent and
 * anything that is not a number in 0 to 100 read the same, so a bad value is never shown. */
export function headlinePercent(value: number | null | undefined): string {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0 || value > 100) return "–";
  return `${Number.isInteger(value) ? value : value.toFixed(1)}%`;
}
