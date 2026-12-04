import { expect, test, type APIRequestContext } from "@playwright/test";

// Walks the dashboard as a person would: home, a service's history, a run's failures, all of its
// results, and one test. It first posts a run through the API, so it also covers ingest.

const TOKEN = process.env.E2E_API_TOKEN;
const SERVICE = "e2e-demo";
const RUN_ID = "20261202T094210Z-e2e001";
const FAILING_TEST = "test_demo.py::test_owner_matches_schema";

function exchange(status: number, body: string) {
  return {
    method: "GET",
    url: "http://demo:8080/owners/7",
    request_headers: { Accept: "application/json" },
    request_body: null,
    status_code: status,
    response_headers: { "Content-Type": "application/json" },
    response_body: body,
    duration_ms: 12,
  };
}

function runRecord() {
  const base = { operation_id: "getOwner", duration_ms: 12, exchanges: [exchange(200, "{}")], curl: null };
  return {
    service: SERVICE,
    run_id: RUN_ID,
    started_at: new Date().toISOString(),
    finished_at: new Date().toISOString(),
    target: "http://demo:8080",
    spec_hash: null,
    service_version: "1.2.3",
    doc_hashes: {},
    prompt_version: null,
    tool_version: "e2e",
    spec_coverage: {
      operations: { covered: 1, total: 2, uncovered: ["GET /owners"] },
      responses: { covered: 1, total: 2, uncovered: ["GET /owners/{id} -> 404"] },
      parameters: { covered: 0, total: 0 },
      body_fields: { covered: 0, total: 0 },
      security: { covered: 0, total: 0 },
    },
    canary: {
      fails_run: true,
      canaries: [
        {
          kind: "strict",
          state: "watched",
          operation: "GET /owners",
          probes: 4,
          transient: 1,
          breaks: [
            { test_id: FAILING_TEST, before: 200, after: 500, detail: "answered 500", tests_after: 1 },
          ],
        },
      ],
    },
    results: [
      {
        ...base,
        test_id: FAILING_TEST,
        status: "failed",
        message: "'telephone': expected string, got null",
        curl: "curl -X GET 'http://demo:8080/owners/7'",
        cause: "schema",
        cause_detail: "getOwner answered 200 with a body that does not match its schema",
        exchanges: [exchange(200, '{"telephone": null}')],
      },
      { ...base, test_id: "test_demo.py::test_list_owners", status: "passed", message: null },
      { ...base, test_id: "test_demo.py::test_upload", status: "skipped", message: "needs credentials" },
    ],
  };
}

async function seed(request: APIRequestContext) {
  const response = await request.post(`/api/services/${SERVICE}/runs`, {
    headers: { Authorization: `Bearer ${TOKEN}` },
    data: runRecord(),
  });
  expect(response.status()).toBe(201);
}

test.skip(!TOKEN, "set E2E_API_TOKEN to the token the stack was started with");

test("home to a test in three clicks, and the copy buttons work", async ({ page, request, context }) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await seed(request);

  await page.goto("/");
  await expect(page.getByRole("heading", { name: "Services" })).toBeVisible();

  // Click 1: the service row opens its history.
  await page.getByRole("link", { name: SERVICE, exact: true }).click();
  await expect(page.getByRole("heading", { name: "Run history" })).toBeVisible();
  await expect(page.getByText("v1.2.3").first()).toBeVisible();

  // Click 2: the run row opens its failures first.
  await page.getByRole("row", { name: new RegExp(RUN_ID) }).getByRole("link").click();
  await expect(page.getByRole("heading", { name: /Schema mismatches/ })).toBeVisible();
  await expect(page.getByRole("link", { name: FAILING_TEST })).toBeVisible();
  await expect(page.getByRole("region", { name: "Spec coverage" })).toContainText("1 of 2");
  const canary = page.getByRole("region", { name: "Service canary" });
  await expect(canary).toContainText("Confirmed break");
  await expect(canary).toContainText(`first stopped answering after ${FAILING_TEST}`);
  await expect(canary).toContainText("Transient");

  // The same page switches to everything, with no new page load.
  await page.getByRole("button", { name: /^All results/ }).click();
  await expect(page.getByRole("heading", { name: /^Passed/ })).toBeVisible();
  await expect(page.getByRole("link", { name: "test_demo.py::test_list_owners" })).toBeVisible();
  await page.getByRole("button", { name: /^Failed/ }).click();

  // Failed curls are copied from the run page...
  await page.getByRole("button", { name: /^Copy 1 failed curl/ }).click();
  await expect(page.getByRole("button", { name: /Copied 1 curl/ })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe("curl -X GET 'http://demo:8080/owners/7'");

  // Click 3: the test.
  await page.getByRole("link", { name: FAILING_TEST }).click();
  await expect(page.getByRole("heading", { level: 1, name: FAILING_TEST })).toBeVisible();
  const curl = page.getByRole("region", { name: "Reproduce with curl" });
  await expect(curl).toContainText("curl -X GET 'http://demo:8080/owners/7'");
  await expect(page.getByRole("region", { name: "Request and response" })).toContainText('"telephone": null');
  await expect(page.getByRole("complementary", { name: "Test details" })).toContainText("getOwner");

  // ...and from the test page.
  await curl.getByRole("button", { name: "Copy" }).click();
  await expect(curl.getByRole("button", { name: /Copied/ })).toBeVisible();

  // A reload of this address works: the server falls back to the app for any page.
  await page.reload();
  await expect(page.getByRole("heading", { level: 1, name: FAILING_TEST })).toBeVisible();
});

test("the page loads nothing from another origin and the server sends the strict policy", async ({ page, request }) => {
  const origins = new Set<string>();
  page.on("request", (req) => origins.add(new URL(req.url()).origin));
  const response = await page.goto("/");
  const policy = response?.headers()["content-security-policy"] ?? "";
  expect(policy).toContain("default-src 'self'");
  expect(policy).not.toContain("unsafe-inline");
  expect(response?.headers()["x-frame-options"]).toBe("DENY");
  await expect(page.getByRole("heading", { name: "Services" })).toBeVisible();
  expect(origins.size).toBe(1);
  expect((await request.get("/healthz")).status()).toBe(200);
});
