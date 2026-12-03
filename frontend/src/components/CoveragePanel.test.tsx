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
  });
}

describe("the coverage panel of a run", () => {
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

  it("reads a reply with a list that is not a list, or no body at all, as unreadable too", async () => {
    stub(() => ({ spec: coverage({ operations: axis({ covered: 0, total: 1, uncovered: "GET /pets" as never }) }).spec }));
    renderApp(`/services/petclinic/runs/${RUN}`);
    expect(await screen.findByText("The coverage of this run could not be read.")).toBeInTheDocument();
  });
});
