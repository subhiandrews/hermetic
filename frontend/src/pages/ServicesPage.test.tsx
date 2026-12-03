import { screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it } from "vitest";
import { renderApp, run, service, stubApi } from "../test/helpers";

const failing = run({ run_id: "r2", passed: 84, failed: 6, skipped: 2 });
const passing = run({ service: "podinfo", run_id: "p1", service_version: "6.7.0", passed: 41, failed: 0, errors: 0, skipped: 0 });

function stubServices() {
  return stubApi({
    "/api/services$": () => [
      service("petclinic", [failing, run({ run_id: "r1", failed: 0 })]),
      service("podinfo", [passing]),
    ],
  });
}

describe("Services", () => {
  it("lists each service with version, latest state, counts and a trend", async () => {
    stubServices();
    renderApp("/");
    const row = (await screen.findByRole("link", { name: "petclinic" })).closest("tr") as HTMLElement;
    expect(within(row).getByText("v3.2.1")).toBeInTheDocument();
    expect(within(row).getByText("Failing")).toBeInTheDocument();
    expect(within(row).getByText("84")).toBeInTheDocument();
    expect(within(row).getByRole("img", { name: "Last 2 runs: 1 passed, 1 failed" })).toBeInTheDocument();
    const other = screen.getByRole("link", { name: "podinfo" }).closest("tr") as HTMLElement;
    expect(within(other).getByText("Passing")).toBeInTheDocument();
    expect(document.title).toBe("Hermetic: Services");
  });

  it("links a row to the service's history", async () => {
    stubServices();
    renderApp("/");
    expect(await screen.findByRole("link", { name: "podinfo" })).toHaveAttribute("href", "/services/podinfo");
  });

  it("filters by latest state and by name", async () => {
    stubServices();
    renderApp("/");
    await screen.findByRole("link", { name: "petclinic" });
    const user = userEvent.setup();
    expect(screen.getByRole("button", { name: "Failing 1" })).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Failing 1" }));
    expect(screen.queryByRole("link", { name: "podinfo" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "All 2" }));
    await user.type(screen.getByRole("searchbox"), "POD");
    expect(screen.queryByRole("link", { name: "petclinic" })).not.toBeInTheDocument();
    await user.clear(screen.getByRole("searchbox"));
    await user.type(screen.getByRole("searchbox"), "zzz");
    expect(screen.getByText("No service matches.")).toBeInTheDocument();
  });

  it("says what to do when nothing has been recorded", async () => {
    stubApi({ "/api/services$": () => [] });
    renderApp("/");
    expect(await screen.findByText("No runs have been recorded yet.")).toBeInTheDocument();
  });

  it("shows a version dash when the spec declared none", async () => {
    stubApi({ "/api/services$": () => [service("x", [run({ service: "x", service_version: null })])] });
    renderApp("/");
    const row = (await screen.findByRole("link", { name: "x" })).closest("tr") as HTMLElement;
    expect(within(row).getByText("–")).toBeInTheDocument();
  });

  it("offers to try again when the server fails, without quoting its reply", async () => {
    stubApi({ "/api/services$": () => new Response("secret detail", { status: 500 }) });
    renderApp("/");
    expect(await screen.findByRole("alert")).toHaveTextContent("Could not load the services.");
    expect(screen.queryByText(/secret detail/)).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });

  it("renders a service name as text, never as markup", async () => {
    stubApi({ "/api/services$": () => [service("a-b", [run({ service: "a-b", service_version: "<img src=x onerror=alert(1)>" })])] });
    renderApp("/");
    expect(await screen.findByText("v<img src=x onerror=alert(1)>")).toBeInTheDocument();
    expect(document.querySelector("img")).toBeNull();
  });

  it("toggles the theme and remembers it", async () => {
    stubServices();
    renderApp("/");
    const user = userEvent.setup();
    await user.click(screen.getByRole("button", { name: /Switch to (dark|light) theme/ }));
    const chosen = document.documentElement.dataset.theme;
    expect(chosen).toBe("dark");
    expect(window.localStorage.getItem("hermetic-theme")).toBe("dark");
    await user.click(screen.getByRole("button", { name: "Switch to light theme" }));
    expect(document.documentElement.dataset.theme).toBe("light");
  });

  it("shows a missing page for an unknown address", () => {
    stubServices();
    renderApp("/nowhere/at/all");
    expect(screen.getByText("This page does not exist.")).toBeInTheDocument();
  });
});
