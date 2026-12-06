import { readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";
import { ERROR_CODES, codeOfStatus } from "./errorCodes";

const document = JSON.parse(readFileSync(join(import.meta.dirname, "..", "..", "..", "docs", "api", "openapi.json"), "utf8"));
const SERVER_CODES: string[] = document.components.schemas.ErrorCode.enum;

describe("the error codes", () => {
  it("are exactly the ErrorCode enum of docs/api/openapi.json", () => {
    expect(Object.keys(ERROR_CODES).sort()).toEqual([...SERVER_CODES].sort());
  });

  it("each have handling, or are named as falling back to the generic failure text", () => {
    for (const code of SERVER_CODES) expect(["handled", "generic"]).toContain(ERROR_CODES[code as keyof typeof ERROR_CODES]);
  });

  it("give every status without a code of its own a generic code the server also has", () => {
    for (const status of [400, 401, 403, 404, 409, 413, 422, 429, 500, 502, 503]) expect(SERVER_CODES).toContain(codeOfStatus(status));
  });

  it("are what every error response of every route documents", () => {
    for (const [path, operations] of Object.entries<Record<string, { responses?: Record<string, { content?: Record<string, unknown> }> }>>(document.paths)) {
      for (const [method, operation] of Object.entries(operations)) {
        for (const [status, response] of Object.entries(operation.responses ?? {})) {
          if (Number(status) < 400 || status === "421") continue;
          expect(response.content, `${method} ${path} ${status}`).toEqual({ "application/json": { schema: { $ref: "#/components/schemas/ErrorBody" } } });
        }
      }
    }
  });
});
