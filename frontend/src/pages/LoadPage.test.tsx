import { fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import type { LoadBucket, LoadRun, LoadSummary } from "../api/types";
import { renderApp, run, service, stubApi } from "../test/helpers";

const ID = "20261208T041435Z-35bff2";
const URL = `/services/podinfo/loads/${ID}`;

const bucket = (second: number, extra: Partial<LoadBucket> = {}): LoadBucket => ({
  second,
  sent: 100,
  completed: 98,
  p50_ms: 3,
  p95_ms: 7,
  p99_ms: 11,
  errors: {},
  in_flight: 2,
  target_rps: 100,
  ...extra,
});

function load(overrides: Partial<LoadRun> = {}): LoadRun {
  return {
    schema_version: 1,
    load_id: ID,
    service: "podinfo",
    kind: "stress",
    parent_run_id: null,
    target: "http://localhost:9898",
    started_at: "2026-12-08T04:14:35+00:00",
    finished_at: null,
    tool_version: "0.15.0",
    budget_s: 180,
    elapsed_s: 120,
    partial: false,
    stopped_because: "breakpoint_found",
    profile: {
      shape: "ramp",
      start_rps: 100,
      max_rps: 3000,
      step_seconds: 15,
      hold_seconds: 0,
      max_concurrency: 200,
      slo: { p99_ms: 1000, error_rate: 0.01 },
      operations: ["GET /healthz"],
      writes: false,
      command: "hermetic load --profile ramp",
    },
    series: [bucket(0), bucket(1, { errors: { "503": 4 } }), bucket(2)],
    samples: [{ second: 0, name: "memory_bytes", value: 2 * 1024 * 1024, source: "docker:podinfo" }],
    findings: [],
    exemplars: [],
    log_excerpts: [],
    notes: [],
    series_omitted: 0,
    samples_omitted: 0,
    findings_omitted: 0,
    ...overrides,
  };
}

const summary = (overrides: Partial<LoadSummary> = {}): LoadSummary => ({
  service: "podinfo",
  load_id: ID,
  kind: "soak",
  parent_run_id: null,
  started_at: "2026-12-08T04:14:35+00:00",
  elapsed_s: 560,
  budget_s: 600,
  partial: true,
  stopped_because: "interrupted",
  findings: 2,
  peak_rps: 1847,
  first_finding: "<b>memory grows</b>",
  ...overrides,
});

const stub = (record: LoadRun) => stubApi({ [`/api/services/podinfo/loads/${ID}$`]: () => record });

describe("Load run list", () => {
  it("shows each run with its time, stop reason, peak and first finding as text", async () => {
    stubApi({ "/api/services/podinfo/loads$": () => [summary()] });
    renderApp("/services/podinfo/loads");
    const row = (await screen.findByText("<b>memory grows</b>")).closest("tr") as HTMLElement;
    for (const text of ["Soak", "9m 20s of 10m", "Stopped by the user", "Partial", "1,847 req/s", "2 findings"]) {
      expect(within(row).getByText(text)).toBeInTheDocument();
    }
    expect(within(row).getByRole("link")).toHaveAttribute("href", URL);
  });

  it("says when there are none", async () => {
    stubApi({ "/api/services/podinfo/loads$": () => [] });
    renderApp("/services/podinfo/loads");
    expect(await screen.findByText("This service has no load runs.")).toBeInTheDocument();
  });

  it("is linked from the service's history, and from the services list when there are no test runs", async () => {
    stubApi({
      "/api/services$": () => [service("petclinic", [run()])],
      "/api/loads$": () => [summary({ service: "podinfo" }), summary({ service: "petclinic", load_id: "x" })],
      "/api/services/podinfo/loads$": () => [summary()],
      "/api/services/podinfo/runs$": () => [],
    });
    const view = renderApp("/");
    const only = await screen.findByRole("region", { name: "Services with load runs only" });
    expect(screen.queryByText(/Only the newest 500/)).not.toBeInTheDocument();
    expect(within(only).getAllByRole("link").map((link) => link.textContent)).toEqual(["podinfo"]);
    view.unmount();
    renderApp("/services/podinfo");
    expect(await screen.findByRole("link", { name: "Load runs (1) →" })).toHaveAttribute(
      "href",
      "/services/podinfo/loads",
    );
  });
});

describe("Load run lists at the server's cap", () => {
  const many = Array.from({ length: 500 }, (_, index) => summary({ load_id: `id-${index}` }));

  it("say that older runs are not counted", async () => {
    stubApi({
      "/api/services$": () => [],
      "/api/loads$": () => many,
      "/api/services/podinfo/loads$": () => many,
      "/api/services/podinfo/runs$": () => [],
    });
    const view = renderApp("/");
    expect(await screen.findByText(/Only the newest 500 load runs were checked/)).toBeInTheDocument();
    view.unmount();
    renderApp("/services/podinfo");
    expect(await screen.findByRole("link", { name: "Load runs (500+) →" })).toBeInTheDocument();
  });
});

describe("Load run", () => {
  it("shows what was asked, the charts and a reading at the cursor", async () => {
    stub(load());
    renderApp(URL);
    expect(await screen.findByRole("heading", { level: 1, name: "Stress run" })).toBeInTheDocument();
    expect(screen.getByText("No findings.")).toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "Notes" })).not.toBeInTheDocument();
    const asked = screen.getByRole("region", { name: "What was asked" });
    expect(within(asked).getByText("100 to 3,000 req/s")).toBeInTheDocument();
    expect(within(asked).getByText("1%")).toBeInTheDocument();
    expect(within(asked).getByText("hermetic load --profile ramp")).toBeInTheDocument();
    for (const name of [/^Request rate/, /^Latency/, /^Errors/, /^Memory · docker:podinfo/]) {
      expect(screen.getByRole("img", { name })).toBeInTheDocument();
    }
    expect(screen.getByText("Limit 1,000 ms, above this chart")).toBeInTheDocument();
    const charts = screen.getByRole("group", { name: /arrow keys/ });
    fireEvent.keyDown(charts, { key: "ArrowRight" });
    fireEvent.keyDown(charts, { key: "ArrowRight" });
    expect(screen.getByText("At 0:01.")).toBeInTheDocument();
    expect(screen.getByText("4 per second")).toBeInTheDocument();
    fireEvent.keyDown(charts, { key: "Escape" });
    expect(screen.queryByText("At 0:01.")).not.toBeInTheDocument();
    await userEvent.setup().click(screen.getByText("The same numbers as a table"));
    expect(await screen.findByRole("cell", { name: "503 × 4" })).toBeInTheDocument();
  });

  it("says there were no errors instead of drawing an empty chart", async () => {
    stub(load({ series: [bucket(0)] }));
    renderApp(URL);
    expect(await screen.findByText("none recorded")).toBeInTheDocument();
    expect(screen.queryByRole("img", { name: /^Errors/ })).not.toBeInTheDocument();
  });

  it("shows notes, findings, their repro and the example they point at", async () => {
    stub(
      load({
        partial: true,
        stopped_because: "generator_limit",
        notes: ["<i>writes were not loaded</i>"],
        series_omitted: 3,
        findings: [
          {
            kind: "saturation",
            title: "breaks at 2000 rps",
            detail: "Requests piled up.",
            at_second: 1,
            evidence: ["9524 requests were not sent"],
            probable_causes: ["a pool limit"],
            repro: "hermetic load --profile step",
            exemplar: 0,
            confidence: "low",
          },
        ],
        exemplars: [
          {
            reason: "first 503",
            trace_id: null,
            curl: "curl http://localhost:9898/healthz",
            at_second: 1,
            exchange: {
              method: "GET",
              url: "http://localhost:9898/healthz",
              request_headers: {},
              request_body: null,
              status_code: 503,
              response_headers: {},
              response_body: null,
              response_body_dropped: true,
              duration_ms: 12,
            },
          },
        ],
      }),
    );
    renderApp(URL);
    const notes = await screen.findByRole("region", { name: "Notes" });
    expect(within(notes).getByText("<i>writes were not loaded</i>")).toBeInTheDocument();
    expect(within(notes).getByText(/cut short/)).toBeInTheDocument();
    expect(within(notes).getByText(/rates above what was sent/)).toBeInTheDocument();
    expect(within(notes).getByText("3 seconds of the series were left out of the record.")).toBeInTheDocument();
    for (const text of ["1. Saturation", "Confidence: low", "9524 requests were not sent", "a pool limit"]) {
      expect(screen.getByText(text)).toBeInTheDocument();
    }
    const user = userEvent.setup();
    const finding = screen.getByText("breaks at 2000 rps").closest("article") as HTMLElement;
    await user.click(within(finding).getByRole("button", { name: "Copy" }));
    await waitFor(async () => expect(await navigator.clipboard.readText()).toBe("hermetic load --profile step"));
    await user.click(within(finding).getByRole("button", { name: "See the example request" }));
    expect(await screen.findByText("curl http://localhost:9898/healthz")).toBeInTheDocument();
    expect(screen.getByText("(the body was not kept)")).toBeInTheDocument();
  });

  it("copes with a run that measured nothing, and says when one is missing", async () => {
    stub(load({ series: [], samples: [] }));
    const view = renderApp(URL);
    expect(await screen.findByText("This run recorded no measurements over time.")).toBeInTheDocument();
    view.unmount();
    stubApi({});
    renderApp(URL);
    expect(await screen.findByText("this load run was not found.")).toBeInTheDocument();
  });
});
