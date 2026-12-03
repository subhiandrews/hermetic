import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { renderApp, run, stubApi } from "../test/helpers";

const runs = [
  run({ run_id: "20261202T094210Z-a3f9c1", passed: 84, failed: 6, errors: 0, skipped: 2 }),
  run({ run_id: "20261201T172004Z-71be0d", service_version: "3.2.0", passed: 90, failed: 0, errors: 0, skipped: 2 }),
];

describe("History", () => {
  it("shows the tiles and a table of runs that link to the run", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => runs });
    renderApp("/services/petclinic");
    await screen.findByRole("heading", { name: "Run history" });
    expect(screen.getByRole("heading", { name: "petclinic" })).toBeInTheDocument();
    // 84 of 92 passed: 91.3% shows as 91, never rounded up
    expect(within(screen.getByRole("region", { name: "Latest pass rate" })).getByText("91%")).toBeInTheDocument();
    expect(within(screen.getByRole("region", { name: "Passing runs" })).getByText("1 of 2")).toBeInTheDocument();
    const failures = screen.getByRole("link", { name: "Open failures in the latest run" });
    expect(failures).toHaveAttribute("href", "/services/petclinic/runs/20261202T094210Z-a3f9c1?tab=failed");
    expect(within(failures).getByText("6")).toBeInTheDocument();

    const rows = screen.getAllByRole("row").slice(1);
    expect(rows).toHaveLength(2);
    const first = rows[0] as HTMLElement;
    expect(within(first).getByText("Failed")).toBeInTheDocument();
    expect(within(first).getByText("View failures")).toBeInTheDocument();
    expect(within(first).getByText("20261202T094210Z-a3f9c1")).toBeInTheDocument();
    const second = rows[1] as HTMLElement;
    expect(within(second).getByText("Passed")).toBeInTheDocument();
    expect(within(second).getByText("View results")).toBeInTheDocument();
    expect(within(second).getByText("v3.2.0")).toBeInTheDocument();
    expect(within(first).getByRole("link")).toHaveAttribute("href", "/services/petclinic/runs/20261202T094210Z-a3f9c1");
  });

  it("never reads 100% for a run with a failure", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [run({ passed: 1999, failed: 1, errors: 0, skipped: 0 })] });
    renderApp("/services/petclinic");
    expect(await screen.findByText("99%")).toBeInTheDocument();
  });

  it("links a clean latest run to its results and shows a dash without tests", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [run({ passed: 0, failed: 0, errors: 0, skipped: 0 })] });
    renderApp("/services/petclinic");
    const link = await screen.findByRole("link", { name: "Open the latest run" });
    expect(link).toHaveAttribute("href", expect.stringContaining("?tab=all"));
    expect(within(screen.getByRole("region", { name: "Latest pass rate" })).getByText("–")).toBeInTheDocument();
  });

  it("shows the coverage headlines of the latest run and of each run", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [
        run({ run_id: "new", operations_percent: 62.5, responses_percent: 100 }),
        run({ run_id: "old", operations_percent: null, responses_percent: null }),
        run({ run_id: "older" }),
        run({ run_id: "bad", operations_percent: 240, responses_percent: -5 }),
      ],
    });
    renderApp("/services/petclinic");
    const tile = await screen.findByRole("region", { name: "Latest spec coverage" });
    expect(tile).toHaveTextContent("62.5%");
    expect(tile).toHaveTextContent("100% of documented responses");
    const rows = screen.getAllByRole("row").slice(1);
    const cells = (row: HTMLElement) => within(row).getAllByRole("cell").map((cell) => cell.textContent);
    expect(cells(rows[0] as HTMLElement).slice(-4, -2)).toEqual(["62.5%", "100%"]);
    // no coverage, an older server's summary without the field, and a value out of range: dashes
    for (const row of rows.slice(1)) expect(cells(row).slice(-4, -2)).toEqual(["–", "–"]);
  });

  it("shows the share of code lines run in the latest run and in each run", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [
        run({ run_id: "new", lines_percent: 81.3 }),
        run({ run_id: "old", lines_percent: null }),
        run({ run_id: "bad", lines_percent: 240 }),
      ],
    });
    renderApp("/services/petclinic");
    const tile = await screen.findByRole("region", { name: "Latest code coverage" });
    expect(tile).toHaveTextContent("81.3%");
    const rows = screen.getAllByRole("row").slice(1);
    const lines = (row: HTMLElement) => within(row).getAllByRole("cell").map((cell) => cell.textContent).slice(-2, -1);
    expect(lines(rows[0] as HTMLElement)).toEqual(["81.3%"]);
    expect(lines(rows[1] as HTMLElement)).toEqual(["–"]);
    expect(lines(rows[2] as HTMLElement)).toEqual(["–"]);
  });

  it("shows no code coverage tile when the latest run has none", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [run({ run_id: "new" })] });
    renderApp("/services/petclinic");
    await screen.findByRole("region", { name: "Latest pass rate" });
    expect(screen.queryByRole("region", { name: "Latest code coverage" })).toBeNull();
  });

  it("says when a service has no runs or does not exist", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [] });
    renderApp("/services/petclinic");
    expect(await screen.findByText("This service has no runs.")).toBeInTheDocument();
  });

  it("says when the service is unknown", async () => {
    stubApi({});
    renderApp("/services/ghost");
    expect(await screen.findByRole("alert")).toHaveTextContent("this service was not found.");
  });

  it("links back to the services", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => runs });
    renderApp("/services/petclinic");
    const nav = await screen.findByRole("navigation", { name: "Breadcrumb" });
    expect(within(nav).getByRole("link", { name: "Services" })).toHaveAttribute("href", "/");
  });
});
