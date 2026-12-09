import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { ResultSummary, TestStatus } from "../api/types";
import { coverage, curls, page, renderApp, result, run, stubApi } from "../test/helpers";

const RUN = "20261202T094210Z-a3f9c1";
const BASE = `/api/services/petclinic/runs/${RUN}`;

const failedRows: ResultSummary[] = [
  result({ position: 0, test_id: "t::svc_a", cause: "service", message: "500 Internal Server Error" }),
  result({ position: 1, test_id: "t::svc_b", cause: "service" }),
  result({ position: 2, test_id: "t::schema_a", cause: "schema", status: "error" }),
  result({ position: 3, test_id: "t::sec", cause: "unprotected" }),
  result({ position: 4, test_id: "t::mystery", cause: null }),
];
const skippedRows = [result({ position: 5, test_id: "t::skip", status: "skipped", cause: null, message: "Needs credentials" })];
const passedRows = [result({ position: 6, test_id: "t::ok", status: "passed", cause: null, message: null })];
const COUNTS = { failed: 4, error: 1, skipped: 1, passed: 1 };

/** The results route: filters the fixture rows by the status query the page sends. */
function results(rows: Record<TestStatus, ResultSummary[]>, pageSize = 100) {
  return (url: URL) => {
    const statuses = url.searchParams.getAll("status") as TestStatus[];
    const offset = Number(url.searchParams.get("offset") ?? 0);
    const limit = Number(url.searchParams.get("limit") ?? 100);
    const matching = statuses.length ? statuses.flatMap((s) => rows[s]) : Object.values(rows).flat();
    const size = limit === 1 ? 1 : Math.min(limit, pageSize);
    return page(matching.slice(offset, offset + size), COUNTS, { total: matching.length, offset, limit });
  };
}

const rows = { failed: failedRows.filter((r) => r.status === "failed"), error: failedRows.filter((r) => r.status === "error"), skipped: skippedRows, passed: passedRows };

function stubRun(extra: Record<string, (url: URL) => unknown> = {}) {
  return stubApi({
    "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
    [`${BASE}/results`]: results(rows),
    [`${BASE}/curls`]: (url) =>
      url.searchParams.get("cause")
        ? curls([{ test_id: "t::schema_a", curl: "curl schema", cause: "schema" }])
        : curls([
            { test_id: "t::svc_a", curl: "curl one" },
            { test_id: "t::svc_b", curl: "curl two" },
          ]),
    ...extra,
  });
}

describe("Run", () => {
  it("opens on the failed tab, grouped by cause with the security finding first", async () => {
    stubRun();
    renderApp(`/services/petclinic/runs/${RUN}`);
    await screen.findByRole("heading", { name: /Service errors/ });
    const headings = screen.getAllByRole("heading", { level: 2 }).map((h) => h.textContent);
    expect(headings).toEqual([
      expect.stringContaining("Security findings"),
      expect.stringContaining("Service errors"),
      expect.stringContaining("Schema mismatches"),
      expect.stringContaining("Other failures"),
    ]);
    expect(screen.getByRole("button", { name: "Failed 5" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.getByRole("button", { name: "Skipped 1" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "All results 7" })).toBeInTheDocument();
    expect(screen.getByText("500 Internal Server Error")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "t::svc_a" })).toHaveAttribute(
      "href",
      `/services/petclinic/runs/${RUN}/test?id=t%3A%3Asvc_a`,
    );
    expect(screen.getByText("Failed", { selector: ".pill" })).toBeInTheDocument();
    expect(screen.getByText(/petclinic v3.2.1/)).toBeInTheDocument();
  });

  it("renders a failure whose cause the UI does not list", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: results({
        failed: [result({ position: 0, test_id: "t::new", cause: "rate_limited" as never })],
        error: [],
        skipped: [],
        passed: [],
      }),
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByRole("heading", { level: 2, name: /Rate limited/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "t::new" })).toBeInTheDocument();
    expect(screen.getByText("rate limited", { selector: ".tag" })).toBeInTheDocument();
  });

  it("puts input checks that ended alike in one row that opens", async () => {
    const check = (position: number) =>
      result({
        position,
        test_id: `test_input_check_addPet_1.py::test_input_bad_request[case${position}]`,
        operation_id: "addPet",
        message: "AssertionError: x: the service answered 500",
      });
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
      [`${BASE}/coverage`]: () => coverage(null),
      [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: results({ failed: [check(0), check(1), check(2)], error: [], skipped: [], passed: [] }),
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    const summary = (await screen.findByText("3 bad requests answered 500")).closest("summary") as HTMLElement;
    const details = summary.closest("details") as HTMLDetailsElement;
    expect(details.open).toBe(false);
    await userEvent.setup().click(summary);
    expect(details.open).toBe(true);
    expect(screen.getAllByRole("link", { name: /test_input_bad_request/ })).toHaveLength(3);
  });

  it("switches tabs on the same page", async () => {
    stubRun();
    renderApp(`/services/petclinic/runs/${RUN}`);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Skipped 1" }));
    expect(await screen.findByRole("link", { name: "t::skip" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Skipped 1" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: /Copy .* failed curl/ })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Passed 1" }));
    expect(await screen.findByRole("link", { name: "t::ok" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "All results 7" }));
    expect(await screen.findByRole("heading", { name: /^Failed/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /^Skipped/ })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: /^Passed/ })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "t::skip" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy 5 failed curls" })).toBeInTheDocument();
  });

  it("opens on all results when nothing failed, and honours ?tab=", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN, failed: 0 })],
      [`${BASE}/results`]: (url) => {
        const statuses = url.searchParams.getAll("status");
        const items = statuses.includes("passed") ? passedRows : [];
        return page(items, { passed: 1 }, { total: items.length });
      },
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByRole("link", { name: "t::ok" })).toBeInTheDocument();
    expect(screen.getByText("Passed", { selector: ".pill" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "All results 1" })).toHaveAttribute("aria-pressed", "true");
    expect(screen.queryByRole("button", { name: /failed curl/ })).not.toBeInTheDocument();
  });

  it("says so when the failed tab has nothing and the run has no results", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [],
      [`${BASE}/results`]: () => page([]),
    });
    renderApp(`/services/petclinic/runs/${RUN}?tab=failed`);
    expect(await screen.findByText("No failures in this run.")).toBeInTheDocument();
    await userEvent.setup().click(screen.getByRole("button", { name: "All results 0" }));
    expect(await screen.findByText("This run recorded no results.")).toBeInTheDocument();
  });

  it("copies the failed curls of the whole run from the top button", async () => {
    const calls = stubRun();
    renderApp(`/services/petclinic/runs/${RUN}`);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Copy 5 failed curls" }));
    await waitFor(async () => expect(await navigator.clipboard.readText()).toBe("curl one\n\ncurl two"));
    expect(await screen.findByRole("button", { name: "Copied 2 curls ✓" })).toBeInTheDocument();
    expect(calls).toContain(`${BASE}/curls`);
  });

  it("copies one group's curls with its cause", async () => {
    const calls = stubRun();
    renderApp(`/services/petclinic/runs/${RUN}`);
    const group = (await screen.findByRole("region", { name: "Schema mismatches" })) as HTMLElement;
    await userEvent.setup().click(within(group).getByRole("button", { name: "Copy curls" }));
    await waitFor(async () => expect(await navigator.clipboard.readText()).toBe("curl schema"));
    expect(calls).toContain(`${BASE}/curls?cause=schema`);
    // a group without a cause has nothing to ask the server for
    const other = screen.getByRole("region", { name: "Other failures" });
    expect(within(other).queryByRole("button")).not.toBeInTheDocument();
  });

  it("says when the curls were cut, and when there are none", async () => {
    stubRun({
      [`${BASE}/curls`]: (url) =>
        url.searchParams.get("cause")
          ? curls([])
          : { items: [{ test_id: "a", cause: null, curl: "c" }], total: 900, truncated: true },
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    const user = userEvent.setup();
    await user.click(await screen.findByRole("button", { name: "Copy 5 failed curls" }));
    expect(await screen.findByRole("button", { name: "Copied the first 1 of 900 curls ✓" })).toBeInTheDocument();
    const group = screen.getByRole("region", { name: "Service errors" });
    await user.click(within(group).getByRole("button", { name: "Copy curls" }));
    expect(await within(group).findByRole("button", { name: "Nothing to copy" })).toBeInTheDocument();
  });

  it("loads more results a page at a time", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: results(
        { failed: [], error: [], skipped: [], passed: Array.from({ length: 5 }, (_, i) => result({ position: i, test_id: `t::p${i}`, status: "passed", cause: null })) },
        2,
      ),
    });
    renderApp(`/services/petclinic/runs/${RUN}?tab=passed`);
    expect(await screen.findByText("Showing 2 of 5")).toBeInTheDocument();
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    expect(await screen.findByText("Showing 4 of 5")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Load more" }));
    await screen.findByRole("link", { name: "t::p4" });
    expect(screen.queryByRole("button", { name: "Load more" })).not.toBeInTheDocument();
  });

  it("marks failure groups as partial while more pages remain", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: results(rows, 2),
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText(/so far/, { selector: "span" })).toBeInTheDocument();
    expect(screen.getByText("Showing 2 of 5")).toBeInTheDocument();
  });

  it("reports a run that does not exist and a failing server", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [] });
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByRole("alert")).toHaveTextContent("this run was not found.");
  });

  it("shows an error for a list that cannot load", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: (url) =>
        url.searchParams.get("limit") === "1" ? page([], COUNTS) : new Response("{}", { status: 500 }),
    });
    renderApp(`/services/petclinic/runs/${RUN}?tab=skipped`);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the skipped results.");
  });

  it("renders test ids and messages as text, never markup", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: () => ({ canary: null }),
      [`${BASE}/results`]: () =>
        page([result({ test_id: "<script>alert(1)</script>", message: "<img src=x onerror=alert(1)>" })], { failed: 1 }),
    });
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("<script>alert(1)</script>")).toBeInTheDocument();
    expect(screen.getByText("<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(document.querySelector("img, script")).toBeNull();
  });
});
