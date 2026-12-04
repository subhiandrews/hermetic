import { screen, within } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { canary, coverage, page, probe, renderApp, run, stubApi } from "../test/helpers";

const RUN = "20261202T094210Z-a3f9c1";
const BASE = `/api/services/petclinic/runs/${RUN}`;
const BREAK = {
  test_id: "test_api.py::test_empty_body",
  before: 200,
  after: 500,
  detail: "answered 500",
  at: "2026-12-02T09:43:00+00:00",
  tests_after: 3,
  recovered_after: null,
};

function stub(body: () => unknown) {
  return stubApi({
    "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`${BASE}/results`]: () => page([], { passed: 1 }),
    [`${BASE}/coverage`]: () => coverage(null),
    [`${BASE}/canary`]: body,
  });
}

const open = () => renderApp(`/services/petclinic/runs/${RUN}`);

describe("the service canary of a run", () => {
  it("shows a confirmed break with the test the service first stopped answering after", async () => {
    const calls = stub(() =>
      canary({
        fails_run: true,
        canaries: [
          probe({ breaks: [BREAK], tests_after_break: 3 }),
          probe({ kind: "tolerant", operation: "GET /owners/{id}", probes: 12 }),
        ],
      }),
    );
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(calls).toContain(`${BASE}/canary`);
    expect(within(panel).getByText("Confirmed break")).toBeInTheDocument();
    expect(within(panel).queryByText("Healthy")).toBeNull();
    expect(panel).toHaveTextContent("first stopped answering after test_api.py::test_empty_body");
    expect(panel).toHaveTextContent("it had answered 200, then answered 500");
    expect(panel).toHaveTextContent("3 tests ran after it while it still failed");
    expect(panel).toHaveTextContent("This run fails because of --fail-on-break.");
    // the other canary stayed healthy
    expect(panel).toHaveTextContent("Canary for a missing id");
    expect(within(panel).getAllByText("Answered after every test.")).toHaveLength(1);
  });

  it("shows when the service answered again", async () => {
    stub(() => canary({ canaries: [probe({ breaks: [{ ...BREAK, recovered_after: "t::later" }] })] }));
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(panel).toHaveTextContent("it answered again after t::later");
    expect(panel).not.toHaveTextContent("This run fails");
  });

  it("shows transient failures apart from breaks, and does not call the run broken", async () => {
    stub(() => canary({ canaries: [probe({ transient: 2, probes: 40 })] }));
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(within(panel).getByText("Healthy")).toBeInTheDocument();
    expect(within(panel).queryByText("Confirmed break")).toBeNull();
    expect(within(panel).queryByText("Break")).toBeNull();
    expect(within(panel).getByText("Transient")).toBeInTheDocument();
    expect(panel).toHaveTextContent("2 failures answered again on the next request");
    expect(panel).toHaveTextContent("apart from 2 failures that answered again at once");
    expect(panel).toHaveTextContent("40 requests sent");
  });

  it("shows a break and a transient failure of the same run side by side", async () => {
    stub(() =>
      canary({
        canaries: [probe({ breaks: [BREAK], transient: 1, breaks_omitted: 2, note: "stopped at the probe limit" })],
      }),
    );
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(within(panel).getByText("Break")).toBeInTheDocument();
    expect(within(panel).getByText("Transient")).toBeInTheDocument();
    expect(panel).toHaveTextContent("and 2 more breaks not listed");
    expect(panel).toHaveTextContent("Note: stopped at the probe limit");
  });

  it("names the earliest break when both canaries broke", async () => {
    stub(() =>
      canary({
        canaries: [
          probe({ breaks: [{ ...BREAK, test_id: "t::late", at: "2026-12-02T09:50:00+00:00" }] }),
          probe({
            kind: "tolerant",
            operation: "GET /owners/{id}",
            breaks: [{ ...BREAK, test_id: "t::early", before: null, after: null, detail: "", at: "2026-12-02T09:44:00+00:00" }],
          }),
        ],
      }),
    );
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(panel).toHaveTextContent("first stopped answering after t::early (GET /owners/{id})");
    expect(panel).toHaveTextContent("it had answered nothing healthy, then no answer");
  });

  it("says a canary that could not watch the service was not run, and is not a verdict", async () => {
    stub(() =>
      canary({ canaries: [probe({ state: "unavailable", operation: null, probes: 0, reason: "no safe read in the spec" })] }),
    );
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(within(panel).getByText("Not run")).toBeInTheDocument();
    expect(panel).toHaveTextContent("Not run: no safe read in the spec");
    expect(within(panel).queryByText("Healthy")).toBeNull();
    expect(within(panel).queryByText("Confirmed break")).toBeNull();
  });

  it("says so when a run recorded an empty canary report", async () => {
    stub(() => canary({ canaries: [] }));
    open();
    expect(await screen.findByText("No canary was recorded for this run.")).toBeInTheDocument();
  });

  it("shows nothing for a run with no canary data", async () => {
    stub(() => canary(null));
    open();
    await screen.findByRole("button", { name: /All results/ });
    expect(screen.queryByRole("region", { name: "Service canary" })).toBeNull();
    expect(screen.queryByText(/canary/i)).toBeNull();
  });

  it("reports a failed read without hiding the results", async () => {
    stub(() => new Response("{}", { status: 500 }));
    open();
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the service canary.");
    expect(screen.getByRole("button", { name: /All results/ })).toBeInTheDocument();
  });

  it("renders the service's text as text, never markup", async () => {
    stub(() =>
      canary({
        canaries: [
          probe({
            operation: "GET /<img src=x onerror=alert(1)>",
            breaks: [{ ...BREAK, test_id: "t::<script>", detail: "<b>boom</b>" }],
          }),
        ],
      }),
    );
    open();
    const panel = await screen.findByRole("region", { name: "Service canary" });
    expect(panel).toHaveTextContent("t::<script>");
    expect(panel).toHaveTextContent("<b>boom</b>");
    expect(document.querySelector("img, script, b")).toBeNull();
  });
});
