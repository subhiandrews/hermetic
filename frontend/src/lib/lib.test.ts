import { describe, expect, it, vi } from "vitest";
import { copyText } from "./clipboard";
import { axisCounts, axisPercent, formatMs, formatStarted, formatWhen, passRate, timeAgo } from "./format";
import { causeTag, causeWords, groupByCause } from "./causes";
import { chooseTheme, currentTheme, savedTheme } from "./theme";
import { result, run } from "../test/helpers";

describe("copyText", () => {
  it("uses the async clipboard when there is one", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    expect(await copyText("abc")).toBe(true);
    expect(writeText).toHaveBeenCalledWith("abc");
  });

  it("falls back to a textarea when the clipboard is missing, and cleans up", async () => {
    Object.defineProperty(navigator, "clipboard", { value: undefined, configurable: true });
    let copiedValue = "";
    document.execCommand = vi.fn(() => {
      copiedValue = (document.querySelector("textarea") as HTMLTextAreaElement).value;
      return true;
    });
    const button = document.createElement("button");
    document.body.append(button);
    button.focus();
    expect(await copyText("curl one")).toBe(true);
    expect(copiedValue).toBe("curl one");
    expect(document.querySelector("textarea")).toBeNull();
    expect(document.activeElement).toBe(button);
    button.remove();
  });

  it("falls back when the clipboard refuses, and says when nothing worked", async () => {
    const writeText = vi.fn(() => Promise.reject(new Error("denied")));
    Object.defineProperty(navigator, "clipboard", { value: { writeText }, configurable: true });
    document.execCommand = vi.fn(() => false);
    expect(await copyText("x")).toBe(false);
    document.execCommand = vi.fn(() => {
      throw new Error("unsupported");
    });
    expect(await copyText("x")).toBe(false);
    expect(document.querySelector("textarea")).toBeNull();
  });
});

describe("format", () => {
  const now = new Date(2026, 11, 2, 12, 0, 0);

  it("says today, yesterday or the date", () => {
    expect(formatWhen(new Date(2026, 11, 2, 9, 42).toISOString(), now)).toBe("Today, 09:42");
    expect(formatWhen(new Date(2026, 11, 1, 17, 20).toISOString(), now)).toBe("Yesterday, 17:20");
    expect(formatWhen(new Date(2026, 10, 30, 16, 48).toISOString(), now)).toMatch(/30.*16:48/);
    expect(formatWhen("not a date", now)).toBe("not a date");
    expect(formatStarted("nope")).toBe("nope");
    expect(formatStarted(new Date(2026, 11, 2, 9, 42, 31).toISOString())).toMatch(/09:42:31/);
  });

  it("says how long ago", () => {
    const ago = (ms: number) => timeAgo(new Date(now.getTime() - ms).toISOString(), now);
    expect(ago(5_000)).toBe("Just now");
    expect(ago(60_000)).toBe("1 minute ago");
    expect(ago(12 * 60_000)).toBe("12 minutes ago");
    expect(ago(3 * 3_600_000)).toBe("3 hours ago");
    expect(timeAgo(new Date(2026, 11, 1, 1).toISOString(), now)).toBe("Yesterday");
    expect(timeAgo(new Date(2026, 10, 30, 20).toISOString(), now)).toBe("2 days ago");
    expect(timeAgo("bad", now)).toBe("bad");
  });

  it("formats durations", () => {
    expect(formatMs(30.4)).toBe("30 ms");
    expect(formatMs(2500)).toBe("2.5 s");
    expect(formatMs(252_000)).toBe("4m 12s");
  });

  it("rolls durations over at unit boundaries", () => {
    expect(formatMs(0)).toBe("0 ms");
    expect(formatMs(999)).toBe("999 ms");
    expect(formatMs(999.4)).toBe("999 ms");
    expect(formatMs(999.5)).toBe("1.0 s");
    expect(formatMs(999.6)).toBe("1.0 s");
    expect(formatMs(59_949)).toBe("59.9 s");
    expect(formatMs(59_950)).toBe("1m 0s");
    expect(formatMs(59_999)).toBe("1m 0s");
    expect(formatMs(60_000)).toBe("1m 0s");
    expect(formatMs(59_500)).toBe("59.5 s");
    expect(formatMs(119_600)).toBe("2m 0s");
    expect(formatMs(119_400)).toBe("1m 59s");
    // There is no hour unit, so minutes keep counting.
    expect(formatMs(3_599_600)).toBe("60m 0s");
  });

  it("never prints a unit at or past its limit", () => {
    for (let ms = 0; ms < 200_000; ms += 7.3) {
      const out = formatMs(ms);
      expect(out, `${ms}`).not.toMatch(/(^|\s)1000 ms/);
      expect(out, `${ms}`).not.toMatch(/(^|\s)60(\.0)? s/);
      expect(out, `${ms}`).not.toMatch(/ 60s$/);
    }
  });

  it("rounds a pass rate down", () => {
    expect(passRate(run({ passed: 1999, failed: 1, errors: 0, skipped: 0 }))).toBe(99);
    expect(passRate(run({ passed: 0, failed: 0, errors: 0, skipped: 0 }))).toBeNull();
    expect(passRate(run({ passed: 29, failed: 71, errors: 0, skipped: 0 }))).toBe(29);
    expect(passRate(run({ passed: 57, failed: 43, errors: 0, skipped: 0 }))).toBe(57);
  });
});

describe("axisPercent", () => {
  it("rounds halves to even, as the server does, so both pages agree", () => {
    expect(axisPercent({ covered: 1, total: 16 })).toBe("6.2"); // 6.25
    expect(axisPercent({ covered: 3, total: 16 })).toBe("18.8"); // 18.75
    expect(axisPercent({ covered: 1, total: 3 })).toBe("33.3");
    expect(axisPercent({ covered: 2, total: 2 })).toBe("100");
    expect(axisPercent({ covered: 0, total: 0 })).toBeNull();
  });

  it("keeps a stored out-of-range axis's counts within bounds", () => {
    expect(axisCounts({ covered: 5, total: 2 })).toEqual({ covered: 2, total: 2 });
    expect(axisCounts({ covered: -1, total: 2 })).toEqual({ covered: 0, total: 2 });
    expect(axisCounts({ covered: 1, total: -2 })).toEqual({ covered: 0, total: 0 });
    expect(axisCounts({ covered: 3, total: 4 })).toEqual({ covered: 3, total: 4 });
  });

  it("keeps a stored out-of-range axis within 0 to 100", () => {
    expect(axisPercent({ covered: 5, total: 2 })).toBe("100");
    expect(axisPercent({ covered: -1, total: 2 })).toBe("0");
  });
});

describe("groupByCause", () => {
  it("puts security first, then the biggest, and unknown last", () => {
    const groups = groupByCause([
      result({ test_id: "a", cause: null }),
      result({ test_id: "b", cause: "schema" }),
      result({ test_id: "c", cause: "service" }),
      result({ test_id: "d", cause: "service" }),
      result({ test_id: "e", cause: "unprotected" }),
    ]);
    expect(groups.map((g) => g.cause)).toEqual(["unprotected", "service", "schema", null]);
  });
});

describe("causeWords", () => {
  it("keeps the words of a known cause", () => {
    expect(causeWords("schema").title).toBe("Schema mismatches");
    expect(causeWords(null).title).toBe("Other failures");
  });

  it("humanises a cause the UI does not list", () => {
    expect(causeWords("rate_limited").title).toBe("Rate limited");
    expect(causeWords("timeout-error").title).toBe("Timeout error");
  });

  it("is safe for empty, odd and prototype-named strings", () => {
    expect(causeWords("").title).toBe("Other failures");
    expect(causeWords("___").title).toBe("Other failures");
    expect(causeWords("<img src=x onerror=alert(1)>").title).toBe("Img src x onerror alert 1");
    expect(causeWords("constructor").title).toBe("Constructor");
    expect(causeWords("__proto__").title).toBe("Proto");
    expect(causeTag("constructor")).toBe("constructor");
    expect(causeTag("")).toBe("other");
    expect(causeTag("rate_limited")).toBe("rate limited");
    expect(causeTag("schema")).toBe("schema");
  });

  it("groups an unlisted cause without throwing", () => {
    const groups = groupByCause([result({ test_id: "a", cause: "brand_new" as never })]);
    expect(groups[0]?.words.title).toBe("Brand new");
  });
});

describe("theme", () => {
  it("ignores a stored value that is not a theme and follows the system otherwise", () => {
    window.localStorage.setItem("hermetic-theme", "pink");
    expect(savedTheme()).toBeNull();
    vi.stubGlobal("matchMedia", () => ({ matches: true }));
    expect(currentTheme()).toBe("dark");
    vi.stubGlobal("matchMedia", undefined);
    expect(currentTheme()).toBe("light");
  });

  it("survives blocked storage", () => {
    vi.spyOn(window, "localStorage", "get").mockImplementation(() => {
      throw new Error("blocked");
    });
    expect(savedTheme()).toBeNull();
  });

  it("still applies a theme when storage refuses the write", () => {
    vi.restoreAllMocks();
    vi.spyOn(Storage.prototype, "setItem").mockImplementation(() => {
      throw new Error("quota");
    });
    expect(() => chooseTheme("dark")).not.toThrow();
    expect(document.documentElement.dataset.theme).toBe("dark");
    vi.restoreAllMocks();
  });
});
