import { readFileSync } from "node:fs";
import { OUTPUT_PATH, render } from "../../scripts/gen-api-types.mjs";

describe("the generated API types", () => {
  it("match docs/api/openapi.json (run `npm run gen:api` when this fails)", async () => {
    expect(readFileSync(OUTPUT_PATH, "utf8")).toBe(await render());
  });
});
