import { fireEvent, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { LoadSummary } from "../api/types";
import { renderApp, run, stubApi } from "../test/helpers";

const load = (overrides: Partial<LoadSummary> = {}): LoadSummary => ({
  service: "petclinic",
  load_id: "l1",
  kind: "stress",
  parent_run_id: null,
  started_at: "2026-12-06T10:00:00+00:00",
  elapsed_s: 60,
  budget_s: 60,
  partial: false,
  stopped_because: "completed",
  findings: 0,
  peak_rps: 100,
  first_finding: null,
  shape: "ramp",
  start_rps: 5,
  max_rps: 100,
  p99_typical_ms: 10,
  p99_worst_ms: 40,
  error_rate: 0.02,
  memory_start_bytes: null,
  memory_end_bytes: null,
  ...overrides,
});

const newer = run({ run_id: "new", started_at: "2026-12-07T10:00:00+00:00", passed: 9, operations_percent: 80 });
const older = run({ run_id: "old", started_at: "2026-12-01T10:00:00+00:00", passed: 3 });

function stub(loads: LoadSummary[]) {
  return stubApi({
    "/api/services/petclinic/runs$": () => [newer, older],
    "/api/services/petclinic/loads$": () => loads,
  });
}

const URL = "/services/petclinic/trends";

describe("Trends", () => {
  it("charts test runs and each kind of load run, oldest first", async () => {
    stub([
      load({ load_id: "s", kind: "soak", memory_start_bytes: 1048576, memory_end_bytes: 3145728 }),
      load({ load_id: "r", kind: "recovery", stopped_because: "recovered" }),
      load({ load_id: "v", kind: "volume" }),
      load({ load_id: "c", kind: "concurrency" }),
      load({ load_id: "a" }),
    ]);
    renderApp(URL);
    const tests = await screen.findByRole("region", { name: "Functional tests" });
    for (const name of [/^Tests over runs/, /^Coverage over runs/]) {
      expect(within(tests).getByRole("img", { name })).toBeInTheDocument();
    }
    const charts = within(tests).getByRole("group", { name: /arrow keys/ });
    fireEvent.keyDown(charts, { key: "ArrowLeft" }); // the first press lands on the newest run
    expect(within(tests).getByText("9", { selector: "b" })).toBeInTheDocument();
    fireEvent.keyDown(charts, { key: "Escape" });
    fireEvent.keyDown(charts, { key: "ArrowRight" });
    expect(within(tests).getByRole("status")).toHaveTextContent("v3.2.1");
    expect(within(tests).getByText("3", { selector: "b" })).toBeInTheDocument(); // the older run
    const stress = screen.getByRole("region", { name: "Stress runs" });
    expect(within(stress).getByRole("img", { name: /^Peak rate without errors/ })).toBeInTheDocument();
    expect(within(stress).getByRole("img", { name: /^Error rate over runs, highest 2 %/ })).toBeInTheDocument();
    expect(within(stress).queryByRole("img", { name: /^Memory/ })).not.toBeInTheDocument();
    const soak = screen.getByRole("region", { name: "Soak runs" });
    expect(within(soak).getByRole("img", { name: /^Memory over runs, highest 3 MB/ })).toBeInTheDocument();
    expect(within(soak).queryByRole("img", { name: /^Peak rate/ })).not.toBeInTheDocument();
    const recovery = screen.getByRole("region", { name: "Recovery runs" });
    expect(within(recovery).queryByRole("img", { name: /^Peak rate/ })).not.toBeInTheDocument();
    const volume = screen.getByRole("region", { name: "Volume runs" });
    expect(within(volume).queryByRole("img", { name: /^Peak rate/ })).not.toBeInTheDocument();
    const concurrency = screen.getByRole("region", { name: "Concurrency runs" });
    expect(within(concurrency).queryByRole("img", { name: /^Peak rate/ })).not.toBeInTheDocument();
  });

  it("opens a run with Enter and from the table", async () => {
    stub([load()]);
    renderApp(URL);
    const stress = await screen.findByRole("region", { name: "Stress runs" });
    const user = userEvent.setup();
    await user.click(within(stress).getByText("The same numbers as a table"));
    expect(await within(stress).findByRole("link")).toHaveAttribute("href", "/services/petclinic/loads/l1");
    const charts = within(stress).getByRole("group", { name: /arrow keys/ });
    fireEvent.keyDown(charts, { key: "End" });
    fireEvent.keyDown(charts, { key: "Enter" });
    expect(await screen.findByText("this load run was not found.")).toBeInTheDocument();
  });

  it("narrows to one profile when the runs asked for different loads", async () => {
    stub([load({ load_id: "big", max_rps: 3000 }), load({ load_id: "small" })]);
    renderApp(URL);
    const stress = await screen.findByRole("region", { name: "Stress runs" });
    expect(within(stress).getByText(/not all comparable/)).toBeInTheDocument();
    const user = userEvent.setup();
    await user.selectOptions(within(stress).getByRole("combobox", { name: "Profile" }), "ramp 5 to 3,000 req/s");
    expect(within(stress).queryByText(/not all comparable/)).not.toBeInTheDocument();
    expect(within(stress).getByRole("img", { name: /Peak rate without errors over runs, highest 3,000/ })).toBeInTheDocument();
  });

  it("says when the load runs could not be read, instead of showing none", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [],
      "/api/services/petclinic/loads$": () => new Response("{}", { status: 500 }),
    });
    renderApp(URL);
    expect(await screen.findByText("Could not load the load runs.")).toBeInTheDocument();
    expect(screen.queryByText("There is nothing to chart yet.")).not.toBeInTheDocument();
  });

  it("shows the test trends of a server without load storage, and says when there is nothing", async () => {
    stubApi({ "/api/services/petclinic/runs$": () => [newer] });
    const view = renderApp(URL);
    expect(await screen.findByRole("region", { name: "Functional tests" })).toBeInTheDocument();
    expect(screen.queryByText("Could not load the load runs.")).not.toBeInTheDocument();
    view.unmount();
    stubApi({ "/api/services/petclinic/runs$": () => [], "/api/services/petclinic/loads$": () => [] });
    renderApp(URL);
    expect(await screen.findByText("There is nothing to chart yet.")).toBeInTheDocument();
  });
});
