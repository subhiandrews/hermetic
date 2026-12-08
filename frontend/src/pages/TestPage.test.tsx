import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { requestText, responseText } from "./TestPage";
import { detail, renderApp, run, stubApi } from "../test/helpers";

const RUN = "20261202T094210Z-a3f9c1";
const ID = "test_api.py::test_one";
const URL = `/services/petclinic/runs/${RUN}/test?id=${encodeURIComponent(ID)}`;

function stub(result = detail()) {
  return stubApi({
    "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    [`/api/services/petclinic/runs/${RUN}/results/`]: () => result,
  });
}

describe("Test detail", () => {
  it("asks for the test by its encoded id and shows what went wrong, the curl and the exchange", async () => {
    const calls = stub(
      detail({
        cause: "schema",
        cause_detail: "getOwner answered 200 with a body that does not match its schema",
        cause_status: 200,
        trace_id: "4bf92f3577b34da6a3ce929d0e0e4736",
        started_at: "2026-12-02T09:42:31+00:00",
      }),
    );
    renderApp(URL);
    expect(await screen.findByRole("heading", { level: 1, name: ID })).toBeInTheDocument();
    expect(calls).toContain(`/api/services/petclinic/runs/${RUN}/results/test_api.py%3A%3Atest_one`);
    const wrong = screen.getByRole("region", { name: "What went wrong" });
    expect(within(wrong).getByText(/does not match its schema/)).toBeInTheDocument();
    expect(within(wrong).getByText("assert 500 == 200")).toBeInTheDocument();
    const curl = screen.getByRole("region", { name: "Reproduce with curl" });
    expect(within(curl).getByText("curl -X GET 'http://petclinic:8080/owners/7'")).toBeInTheDocument();
    expect(screen.getByText(/GET http:\/\/petclinic:8080\/owners\/7/)).toBeInTheDocument();
    const side = screen.getByRole("complementary", { name: "Test details" });
    expect(within(side).getByText("getOwner")).toBeInTheDocument();
    expect(within(side).getByText("Schema mismatches")).toBeInTheDocument();
    expect(within(side).getByText("200")).toBeInTheDocument();
    expect(within(side).getByText("4bf92f3577b34da6a3ce929d0e0e4736")).toBeInTheDocument();
    expect(within(side).getByText("182 ms")).toBeInTheDocument();
    expect(within(side).getByRole("link", { name: /petclinic v3.2.1/ })).toHaveAttribute(
      "href",
      `/services/petclinic/runs/${RUN}`,
    );
    expect(screen.getByRole("link", { name: "Back to all failures in this run" })).toHaveAttribute(
      "href",
      `/services/petclinic/runs/${RUN}?tab=failed`,
    );
  });

  it("copies the curl", async () => {
    stub();
    renderApp(URL);
    const curl = await screen.findByRole("region", { name: "Reproduce with curl" });
    await userEvent.setup().click(within(curl).getByRole("button", { name: "Copy" }));
    await waitFor(async () =>
      expect(await navigator.clipboard.readText()).toBe("curl -X GET 'http://petclinic:8080/owners/7'"),
    );
    expect(await within(curl).findByRole("button", { name: "Copied ✓" })).toBeInTheDocument();
  });

  it("renders bodies and logs as text and marks the lines that carry the trace id", async () => {
    stub(
      detail({
        trace_id: "ab",
        warnings: ["<b>careful</b>"],
        logs: [
          {
            source: "docker:api",
            text: "09:42:31 INFO start\n09:42:32 WARN <script>x</script>\n09:42:33 INFO other",
            truncated: true,
            marks: [
              { line: 1, test_id: ID },
              { line: 2, test_id: "test_other" },
            ],
          },
          { source: "docker:db", text: "", error: "container not found" },
        ],
      }),
    );
    renderApp(URL);
    const logs = await screen.findByRole("region", { name: "Service logs" });
    expect(within(logs).getByText("docker:api · cut short")).toBeInTheDocument();
    const marked = within(logs).getByText(/WARN <script>x<\/script>/);
    expect(marked).toHaveClass("mark");
    expect(within(logs).getByText(/INFO other.*trace id of test_other/)).toHaveClass("mark");
    expect(within(logs).getByText(/INFO start/)).not.toHaveClass("mark");
    expect(within(logs).getByText(/Could not be read: container not found/)).toBeInTheDocument();
    expect(screen.getByText("<b>careful</b>")).toBeInTheDocument();
    expect(screen.getByText(/<b>boom<\/b>/)).toBeInTheDocument();
    expect(document.querySelector("b, script")).toBeNull();
  });

  it("describes a test that got no response, several requests and a body that is cut", async () => {
    const base = detail().exchanges[0]!;
    stub(
      detail({
        exchanges: [
          { ...base, request_body: "{}", request_body_complete: false, anonymous: true },
          { ...base, status_code: null, no_response: "timeout", identity: "admin" },
        ],
      }),
    );
    renderApp(URL);
    expect(await screen.findByText("Request 1 of 2 · sent without a credential")).toBeInTheDocument();
    expect(screen.getByText("Request 2 of 2 · as admin")).toBeInTheDocument();
    expect(screen.getByText("No response (timeout).")).toBeInTheDocument();
    expect(screen.getByText(/the body above is not complete/)).toBeInTheDocument();
  });

  it("handles a passing test with no curl, message or request", async () => {
    stub(detail({ status: "passed", curl: null, message: null, exchanges: [] }));
    renderApp(URL);
    expect(await screen.findByText("This test sent no request.")).toBeInTheDocument();
    expect(screen.getAllByText("Passed").length).toBeGreaterThan(0);
    expect(screen.queryByRole("region", { name: "Reproduce with curl" })).not.toBeInTheDocument();
    expect(screen.queryByRole("region", { name: "What went wrong" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Back to this run" })).toHaveAttribute(
      "href",
      `/services/petclinic/runs/${RUN}?tab=all`,
    );
  });

  it("labels a skipped test", async () => {
    stub(detail({ status: "skipped", curl: null }));
    renderApp(URL);
    expect(await screen.findByText("Skipped", { selector: ".pill" })).toBeInTheDocument();
  });

  it("reports an unknown test", async () => {
    stubApi({
      "/api/services/petclinic/runs$": () => [run({ run_id: RUN })],
    });
    renderApp(URL);
    expect(await screen.findByRole("alert")).toHaveTextContent("this test was not found.");
  });
});

describe("A body that was not kept", () => {
  it("is said to be missing on purpose, in the request and the response", () => {
    const sent = {
      ...detail().exchanges[0]!,
      request_body: null,
      response_body: null,
      request_body_dropped: true,
      response_body_dropped: true,
    };
    expect(requestText(sent)).toContain("(the body was not kept)");
    expect(responseText({ ...sent, status_code: 200 })).toContain("(the body was not kept)");
    expect(requestText({ ...sent, request_body_dropped: false })).not.toContain("not kept");
  });
});
