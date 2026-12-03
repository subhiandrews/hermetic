import { afterEach, describe, expect, it, vi } from "vitest";
import { act, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { CopyButton, type CopyPayload } from "./CopyButton";

class FakeClipboardItem {
  constructor(readonly items: Record<string, Promise<Blob>>) {}
}

function setClipboard(value: unknown) {
  Object.defineProperty(navigator, "clipboard", { value, configurable: true });
}

function deferred<T>() {
  let resolve!: (v: T) => void;
  const promise = new Promise<T>((res) => {
    resolve = res;
  });
  return { promise, resolve };
}

const blobWrite = () => vi.fn((items: FakeClipboardItem[]) => items[0]!.items["text/plain"]!.then(() => undefined));

const unhandled = vi.fn();

afterEach(() => {
  process.off("unhandledRejection", unhandled);
  unhandled.mockClear();
  vi.useRealTimers();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
  setClipboard(undefined);
});

describe("CopyButton", () => {
  it("starts the ClipboardItem write inside the click, before the payload resolves", async () => {
    const write = blobWrite();
    setClipboard({ write });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    const pending = deferred<CopyPayload | null>();
    render(<CopyButton label="Copy curls" payload={() => pending.promise} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy curls" }));
    expect(write).toHaveBeenCalledTimes(1);
    pending.resolve({ text: "curl one", done: "Copied 1 curl" });
    const blob = await write.mock.calls[0]![0][0]!.items["text/plain"]!;
    expect(await blob.text()).toBe("curl one");
    await waitFor(() => expect(screen.getAllByText("Copied 1 curl ✓").length).toBeGreaterThan(0));
  });

  it("falls back to writeText when ClipboardItem is missing", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    setClipboard({ writeText });
    render(<CopyButton label="Copy" payload={async () => ({ text: "abc", done: "Copied" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("abc"));
    await waitFor(() => expect(screen.getAllByText("Copied ✓").length).toBeGreaterThan(0));
  });

  it("copies a plain payload with writeText", async () => {
    const writeText = vi.fn(() => Promise.resolve());
    setClipboard({ writeText });
    render(<CopyButton label="Copy" payload={() => ({ text: "now", done: "Copied" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    expect(writeText).toHaveBeenCalledWith("now");
  });

  it("falls back to a textarea when there is no clipboard", async () => {
    setClipboard(undefined);
    const execCommand = vi.fn(() => true);
    Object.defineProperty(document, "execCommand", { value: execCommand, configurable: true });
    render(<CopyButton label="Copy" payload={async () => ({ text: "abc", done: "Copied" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(execCommand).toHaveBeenCalledWith("copy"));
    await waitFor(() => expect(screen.getAllByText("Copied ✓").length).toBeGreaterThan(0));
  });

  it("falls back to writeText when the ClipboardItem write is refused", async () => {
    const write = vi.fn(() => Promise.reject(new Error("denied")));
    const writeText = vi.fn(() => Promise.resolve());
    setClipboard({ write, writeText });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    render(<CopyButton label="Copy" payload={async () => ({ text: "abc", done: "Copied" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(writeText).toHaveBeenCalledWith("abc"));
  });

  it("shows failure and recovers when the payload rejects", async () => {
    setClipboard({ write: blobWrite() });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    process.on("unhandledRejection", unhandled);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    render(<CopyButton label="Copy" payload={() => Promise.reject(new Error("network"))} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.getAllByText("Copy failed").length).toBeGreaterThan(0));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2100);
    });
    expect(screen.getByRole("button", { name: "Copy" })).toBeEnabled();
    expect(unhandled).not.toHaveBeenCalled();
  });

  it("does not leave the blob promise unhandled when the write throws synchronously", async () => {
    setClipboard({ write: vi.fn(() => { throw new Error("sync"); }), writeText: vi.fn(() => Promise.resolve()) });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    process.on("unhandledRejection", unhandled);
    render(<CopyButton label="Copy" payload={() => Promise.reject(new Error("network"))} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.getAllByText("Copy failed").length).toBeGreaterThan(0));
    await new Promise((r) => setTimeout(r, 20));
    expect(unhandled).not.toHaveBeenCalled();
  });

  it("says nothing to copy for a null payload, and keeps the truncated label", async () => {
    setClipboard({ write: blobWrite(), writeText: vi.fn(() => Promise.resolve()) });
    vi.stubGlobal("ClipboardItem", FakeClipboardItem);
    const { unmount } = render(<CopyButton label="Copy" payload={async () => null} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.getAllByText("Nothing to copy").length).toBeGreaterThan(0));
    unmount();
    render(<CopyButton label="Copy" payload={async () => ({ text: "c", done: "Copied the first 1 of 900 curls" })} />);
    await userEvent.click(screen.getByRole("button", { name: "Copy" }));
    await waitFor(() => expect(screen.getAllByText("Copied the first 1 of 900 curls ✓").length).toBeGreaterThan(0));
  });
});
