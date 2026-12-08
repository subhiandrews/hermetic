import { describe, expect, it } from "vitest";
import type { LoadBucket } from "../api/types";
import { formatAt, formatSpan, MAX_POINTS, stoppedWords, ticks, timeline } from "./load";

const bucket = (second: number, completed: number, p99: number | null): LoadBucket => ({
  second,
  sent: completed,
  completed,
  p50_ms: p99,
  p95_ms: p99,
  p99_ms: p99,
  errors: {},
  in_flight: 0,
  target_rps: 10,
});

describe("timeline", () => {
  it("merges a long series, keeping the worst of each group", () => {
    const series = Array.from({ length: 3600 }, (_, second) => bucket(second, 10, 5));
    series[100] = bucket(100, 1, 900);
    const data = timeline(series, []);
    expect(data.group).toBe(6);
    expect(data.slots.length).toBeLessThanOrEqual(MAX_POINTS);
    expect(data.slots[16]).toMatchObject({ second: 96, completed: 1, p99: 900 });
  });

  it("leaves a gap where nothing was recorded and drops offsets before the start", () => {
    const data = timeline([bucket(0, 10, null), bucket(2, 10, 5), bucket(-1, 1, 1)], []);
    expect(data.slots.map((slot) => slot?.second ?? null)).toEqual([0, null, 2]);
  });
});

describe("load words", () => {
  it("formats lengths, offsets and axes, and shows an unknown value as recorded", () => {
    expect([formatSpan(40), formatSpan(600), formatSpan(3700), formatAt(560)]).toEqual(["40s", "10m", "1h 1m", "9:20"]);
    expect(ticks(204)).toEqual([0, 100, 200, 300]);
    expect(ticks(0).at(-1)).toBe(1);
    expect(ticks(Number.MIN_VALUE)).toEqual([0, 0.01, 0.02, 0.03, 0.04]);
    expect(stoppedWords("constructor")).toBe("constructor");
  });
});
