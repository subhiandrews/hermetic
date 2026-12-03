/** Copy text to the clipboard. Resolves true when it was copied.
 *
 * `navigator.clipboard` exists only in a secure context (https or localhost); a dashboard
 * served over plain http on another host falls back to a hidden textarea and `execCommand`.
 */
export async function copyText(text: string): Promise<boolean> {
  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // Permission refused or the document is not focused: try the fallback.
    }
  }
  return copyWithTextarea(text);
}

/** Copy text that is still being fetched. Resolves true when it was copied, false when it
 * could not be, and null when there was nothing to copy (the promise resolved null).
 *
 * Safari only honours the click's user activation for a clipboard write started inside the
 * click handler, so the write is begun at once with a `ClipboardItem` whose blob is the pending
 * text, instead of awaiting the fetch first. Call this synchronously from the handler. Without
 * `ClipboardItem` it waits for the text and uses `copyText`. A rejected promise propagates.
 */
export async function copyPending(pending: Promise<string | null>): Promise<boolean | null> {
  const resolved = pending;
  const clipboard = typeof navigator !== "undefined" ? navigator.clipboard : undefined;
  if (clipboard?.write && typeof ClipboardItem !== "undefined") {
    const blob = resolved.then((value) => {
      if (value === null) throw new Error("nothing to copy");
      return new Blob([value], { type: "text/plain" });
    });
    // If ClipboardItem or write throws below, nothing else consumes this promise; failures
    // are reported through `resolved`, so mark it handled.
    blob.catch(() => undefined);
    let written: Promise<void> | undefined;
    try {
      written = clipboard.write([new ClipboardItem({ "text/plain": blob })]);
    } catch {
      // Refused up front: fall through to waiting for the text.
    }
    if (written) {
      try {
        await written;
        return true;
      } catch {
        // Either the text failed to arrive or the write was refused; sort out which below.
      }
    }
  }
  const value = await resolved;
  return value === null ? null : copyText(value);
}

function copyWithTextarea(text: string): boolean {
  const area = document.createElement("textarea");
  area.value = text;
  area.setAttribute("readonly", "");
  area.setAttribute("aria-hidden", "true");
  area.className = "clipboard-buffer";
  const focused = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  document.body.append(area);
  area.select();
  let copied: boolean;
  try {
    copied = document.execCommand("copy");
  } catch {
    copied = false;
  }
  area.remove();
  focused?.focus();
  return copied;
}
