import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { axis, coverage, page, renderApp, run, stubApi } from "../test/helpers";

const RUN = "20261202T094210Z-a3f9c1";
const BASE = `/api/services/petclinic/runs/${RUN}`;

function stub(body: () => unknown) {
  return stubApi({
    "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/results`]: () => page([], { passed: 1 }),
    [`${BASE}/coverage`]: body,
    [`${BASE}/canary`]: () => ({ canary: null }),
  });
}

describe("the coverage panel of a run", () => {
  it("shows a stored axis that is out of range within its bounds, never as -1 of 2 or 5 of 2", async () => {
    stub(() =>
      coverage({
        operations: axis({ covered: 5, total: 2, unknown: 5 }),
        responses: axis({ covered: -1, total: 2, unknown: 99 }),
        parameters: axis({ covered: 1, total: -2 }),
        body_fields: axis({ covered: 0, total: 2, uncovered_omitted: -2 }),
        undocumented_omitted: -3,
      }),
    );
    renderApp(`/services/petclinic/runs/${RUN}`);
    const panel = await screen.findByRole("region", { name: "Spec coverage" });
    const text = within(panel)
      .getAllByRole("listitem")
      .filter((item) => item.className === "cov-row")
      .map((row) => row.textContent);
    expect(text[0]).toContain("Operations2 of 2100%");
    expect(text[0]).not.toContain("could not be told");
    expect(text[1]).toContain("Responses0 of 20%");
    expect(text[1]).toContain("2 could not be told");
    expect(text[2]).toContain("Parameters0 of 0none declared");
    expect(panel.textContent).not.toMatch(/-\d/); // not in the counts, nor as "Not covered (-2)" or "-3 more"
  });

  it("shows each axis as covered of total with its percent and what was left out", async () => {
    const calls = stub(() =>
      coverage({
        operations: axis({ covered: 1, total: 3, uncovered: ["GET /pets", "POST /pets"] }),
        responses: axis({ covered: 5, total: 8, unknown: 1, uncovered: ["GET /pets -> 404"], uncovered_omitted: 1 }),
        parameters_by_location: { query: axis({ covered: 1, total: 2, uncovered: ["GET /pets: limit"] }) },
        security: axis({ covered: 1, total: 1 }),
        undocumented: ["GET /pets -> 418"],
      }),
    );
    renderApp(`/services/petclinic/runs/${RUN}`);
    const panel = await screen.findByRole("region", { name: "Spec coverage" });
    expect(calls).toContain(`${BASE}/coverage`);
    const rows = within(panel).getAllByRole("listitem").filter((item) => item.className === "cov-row");
    const text = rows.map((row) => row.textContent);
    expect(text[0]).toContain("Operations1 of 333.3%");
    expect(text[1]).toContain("Responses5 of 862.5%");
    expect(text[1]).toContain("1 could not be told");
    expect(text.some((t) => t?.startsWith("Parameters (query)1 of 250%"))).toBe(true);
    expect(text.some((t) => t?.includes("Parameters0 of 0none declared"))).toBe(true);
    expect(text.some((t) => t?.startsWith("Security1 of 1100%"))).toBe(true);
    // the lists are in the page as text, with how many were left out
    expect(within(panel).getByText("GET /pets")).toBeInTheDocument();
    expect(within(panel).getByText("GET /pets -> 404")).toBeInTheDocument();
    expect(within(panel).getByText("and 1 more not listed")).toBeInTheDocument();
    expect(within(panel).getByText("Answered with a status the spec does not declare (1)")).toBeInTheDocument();
    expect(within(panel).getByText("GET /pets -> 418")).toBeInTheDocument();
  });

  it("says so when the run recorded no spec coverage", async () => {
    stub(() => coverage(null));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText(/recorded no spec coverage/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Spec coverage" })).toBeNull();
  });

  it("reports a failed read without hiding the results", async () => {
    stub(() => new Response("{}", { status: 500 }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the coverage.");
    expect(screen.getByRole("button", { name: /All results/ })).toBeInTheDocument();
  });

  it("renders spec text as text, never markup", async () => {
    stub(() =>
      coverage({
        operations: axis({ covered: 0, total: 1, uncovered: ["GET /<img src=x onerror=alert(1)>"] }),
        parameters_by_location: { "<script>": axis({ covered: 0, total: 1 }) },
      }),
    );
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("GET /<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(screen.getByText("Parameters (<script>)")).toBeInTheDocument();
    expect(document.querySelector("img, script")).toBeNull();
  });

  it("says so, and leaves the results usable, when the reply is missing an axis", async () => {
    stub(() => ({ spec: {} }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("The coverage of this run could not be read.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Spec coverage" })).toBeNull();
  });

  it("reads a reply with a list that is not a list as unreadable", async () => {
    stub(() => ({ spec: coverage({ operations: axis({ covered: 0, total: 1, uncovered: "GET /pets" as never }) }).spec }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("The coverage of this run could not be read.")).toBeInTheDocument();
  });

  it("shows the code coverage of a run as text, with its files and what was left out", async () => {
    stub(() => ({
      ...coverage(null),
      code: {
        source: "lcov:<b>cov.lcov</b>",
        tool: "lcov",
        lines_covered: 8,
        lines_total: 10,
        branches_covered: 1,
        branches_total: 4,
        files: [{ path: "src/<img src=x onerror=alert(1)>.py", lines_covered: 1, lines_total: 3 }],
        files_omitted: 2,
        error: null,
      },
    }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    const panel = await screen.findByRole("region", { name: "Code coverage" });
    expect(panel).toHaveTextContent("Lines8 of 1080%");
    expect(panel).toHaveTextContent("Branches1 of 425%");
    expect(panel).toHaveTextContent("not that a test checked what it did");
    expect(within(panel).getByText("lcov:<b>cov.lcov</b>")).toBeInTheDocument();
    expect(within(panel).getByText("src/<img src=x onerror=alert(1)>.py: 1 of 3 lines")).toBeInTheDocument();
    expect(within(panel).getByText("and 2 more not listed")).toBeInTheDocument();
    expect(document.querySelector("img, b")).toBeNull();
  });

  it("leaves out the branches a report does not have", async () => {
    stub(() => ({ ...coverage(null), code: { source: "lcov:x", lines_covered: 0, lines_total: 0 } }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    const panel = await screen.findByRole("region", { name: "Code coverage" });
    expect(panel).toHaveTextContent("Lines0 of 0none counted");
    expect(panel).not.toHaveTextContent("Branches");
  });

  it("says why a report could not be read", async () => {
    stub(() => ({ ...coverage(null), code: { source: "lcov:x", lines_covered: 0, lines_total: 0, error: "no lcov report at x" } }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    const panel = await screen.findByRole("region", { name: "Code coverage" });
    expect(panel).toHaveTextContent("no code coverage: no lcov report at x");
    expect(panel).not.toHaveTextContent("Lines");
  });

  it("shows no code coverage section for a run without it, or an older server's reply", async () => {
    stub(() => ({ spec: null }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText(/recorded no spec coverage/)).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Code coverage" })).toBeNull();
  });

  it.each([
    ["counts that are not numbers", { source: "x", lines_covered: "8", lines_total: 10 }],
    ["a branch count without its total", { source: "x", lines_covered: 1, lines_total: 2, branches_covered: 1 }],
    ["a file without a count", { source: "x", lines_covered: 1, lines_total: 2, files: [{ path: "a" }] }],
    [
      "a count of omitted files that is not a number",
      { source: "x", lines_covered: 1, lines_total: 2, files: [{ path: "a", lines_covered: 1, lines_total: 2 }], files_omitted: "2" },
    ],
    ["an error that is not text", { source: "x", lines_covered: 1, lines_total: 2, error: 5 }],
  ])("reads a code coverage with %s as unreadable", async (_name, code) => {
    stub(() => ({ ...coverage(null), code }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("The code coverage of this run could not be read.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Code coverage" })).toBeNull();
  });
});
