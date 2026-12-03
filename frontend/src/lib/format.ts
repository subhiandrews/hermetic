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

export function formatMs(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  return `${Math.floor(seconds / 60)}m ${Math.round(seconds % 60)}s`;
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
