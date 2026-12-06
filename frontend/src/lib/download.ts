const REVOKE_AFTER_MS = 1000;

/** Hand a file the page built to the browser as a download. The object address is released a moment after the click, because some browsers start the download after `click()` returns. */
export function saveBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob);
  const link = document.createElement("a");
  link.href = url;
  link.download = filename;
  link.hidden = true;
  document.body.append(link);
  link.click();
  link.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), REVOKE_AFTER_MS);
}
