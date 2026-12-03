import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

// Run records are untrusted (bodies from the service under test, its logs). The old page had a
// test that grepped its script for innerHTML and the like; this is that, for the React source.
// ESLint's no-restricted-syntax rule (eslint.config.js) enforces the same at lint time.

const ROOT = join(import.meta.dirname, "..", "..");

function files(dir: string, ext: RegExp): string[] {
  return readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return name === "test" || name === "node_modules" ? [] : files(path, ext);
    return ext.test(name) ? [path] : [];
  });
}

const sources = files(join(ROOT, "src"), /\.(ts|tsx)$/).filter((path) => !path.endsWith(".test.ts") && !path.endsWith(".test.tsx"));

describe("the app never turns run data into markup or code", () => {
  it("has sources to check", () => {
    expect(sources.length).toBeGreaterThan(10);
  });

  it.each([
    "dangerouslySetInnerHTML",
    "innerHTML",
    "outerHTML",
    "insertAdjacentHTML",
    "srcdoc",
    "srcDoc",
    "document.write",
    "eval(",
    "new Function",
    "Function(",
    "createContextualFragment",
  ])("does not use %s", (forbidden) => {
    for (const path of sources) {
      expect(readFileSync(path, "utf8"), path).not.toContain(forbidden);
    }
  });

  it("loads nothing from another origin", () => {
    for (const path of [...sources, join(ROOT, "index.html")]) {
      expect(readFileSync(path, "utf8"), path).not.toMatch(/https?:\/\//);
    }
    expect(readFileSync(join(ROOT, "src", "styles.css"), "utf8")).not.toMatch(/https?:\/\/|@import/);
  });

  it("has no inline script, handler or style in the page", () => {
    const page = readFileSync(join(ROOT, "index.html"), "utf8");
    expect(page).not.toMatch(/<script(?![^>]*\bsrc=)/);
    expect(page).not.toMatch(/\son[a-z]+\s*=/);
    expect(page).not.toMatch(/style\s*=/);
  });
});
