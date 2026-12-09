import { describe, expect, it } from "vitest";
import { result } from "../test/helpers";
import { bundleInputChecks, type Entry } from "./inputChecks";

const check = (position: number, over: Parameters<typeof result>[0] = {}) =>
  result({
    position,
    test_id: `test_input_check_addPet_1.py::test_input_bad_request[case${position}]`,
    operation_id: "addPet",
    message: `AssertionError: case${position}: the service answered 500`,
    ...over,
  });

const shape = (entries: Entry[]) => entries.map((e) => ("item" in e ? e.item.position : e.bundle.label));

describe("bundleInputChecks", () => {
  it("puts one operation's alike failures together where the first one was", () => {
    const entries = bundleInputChecks([result({ position: 9 }), check(0), check(1), result({ position: 8 }), check(2)]);
    expect(shape(entries)).toEqual([9, "3 bad requests answered 500", 8]);
  });

  it("keeps apart other statuses, operations, causes, logged errors and outcomes", () => {
    const accepted = { message: "AssertionError: x: the bad request was accepted with 200; the spec" };
    const dropped = { message: "httpx.RemoteProtocolError: Server disconnected" };
    const entries = bundleInputChecks([
      check(0),
      check(1),
      check(2, { operation_id: "other" }),
      check(3, accepted),
      check(4, accepted),
      check(5, dropped),
      check(6, dropped),
      check(7, { cause: "unprotected" }),
      check(8, { cause_signature: "NullPointerException" }),
    ]);
    expect(shape(entries)).toEqual([
      "2 bad requests answered 500",
      2,
      "2 bad requests accepted with 200",
      "2 bad requests got no answer",
      7,
      8,
    ]);
  });

  it("does not guess an outcome the failure does not state", () => {
    const login = { status: "error" as const, message: "hermetic.execute.AuthError: refused", cause: null };
    const entries = bundleInputChecks([check(0, login), check(1, login), check(2, { message: null }), check(3, { message: null })]);
    expect(shape(entries)).toEqual([0, 1, 2, 3]);
  });

  it("says a count is only what has been loaded", () => {
    expect(shape(bundleInputChecks([check(0), check(1)], true))).toEqual(["2 bad requests answered 500 so far"]);
  });

  it("leaves a lone check, a passed one, a valid request and a hand-written test alone", () => {
    const items = [
      check(0),
      check(1, { status: "passed", operation_id: "p" }),
      check(2, { status: "passed", operation_id: "p" }),
      check(3, { test_id: "test_input_check_a_1.py::test_input_valid_request", operation_id: "v" }),
      check(4, { test_id: "test_input_check_a_1.py::test_input_valid_request", operation_id: "v" }),
      check(5, { test_id: "test_mine.py::test_input_bad_request[x]", operation_id: "m" }),
      check(6, { test_id: "test_mine.py::test_input_bad_request[y]", operation_id: "m" }),
    ];
    expect(shape(bundleInputChecks(items))).toEqual([0, 1, 2, 3, 4, 5, 6]);
  });
});
