import { useEffect, useId, useRef, type ReactNode } from "react";
import { createPortal } from "react-dom";

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * A modal dialog. Focus moves in on open (to the element marked `data-autofocus`, else the first
 * control), stays inside while Tab is pressed, and returns to the element that had it when the
 * dialog opened (or to the page heading, if that element is gone). Escape closes it, unless
 * `busy` (a request is in flight). A destructive confirmation is an `alertdialog` and marks
 * Cancel `data-autofocus`, so Enter cannot confirm.
 */
export function Dialog({
  title,
  description,
  kind = "dialog",
  onClose,
  busy = false,
  children,
}: {
  title: string;
  description?: ReactNode;
  kind?: "dialog" | "alertdialog";
  onClose: () => void;
  busy?: boolean;
  children: ReactNode;
}) {
  const titleId = useId();
  const descriptionId = useId();
  const box = useRef<HTMLDivElement>(null);
  const opener = useRef<HTMLElement | null>(null);
  const close = useRef(onClose);
  const working = useRef(busy);
  useEffect(() => {
    close.current = onClose;
    working.current = busy;
  });

  useEffect(() => {
    opener.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    const node = box.current;
    const first = node?.querySelector<HTMLElement>("[data-autofocus]") ?? node?.querySelector<HTMLElement>(FOCUSABLE) ?? node;
    first?.focus();
    return () => {
      const back = opener.current;
      if (back?.isConnected) back.focus();
      else document.querySelector<HTMLElement>("main h1")?.focus();
    };
  }, []);

  // On the document, not the box: a confirm button that disables itself while busy drops focus to
  // the page, and the dialog must still see Escape and Tab then.
  useEffect(() => {
    function onKeyDown(event: globalThis.KeyboardEvent) {
      if (event.key === "Escape") {
        event.stopPropagation();
        if (!working.current) close.current();
        return;
      }
      if (event.key !== "Tab" || !box.current) return;
      const items = [...box.current.querySelectorAll<HTMLElement>(FOCUSABLE)];
      const head = items[0];
      const tail = items[items.length - 1];
      if (!head || !tail) return event.preventDefault();
      if (!box.current.contains(document.activeElement)) {
        event.preventDefault();
        (event.shiftKey ? tail : head).focus();
      } else if (event.shiftKey && (document.activeElement === head || document.activeElement === box.current)) {
        event.preventDefault();
        tail.focus();
      } else if (!event.shiftKey && document.activeElement === tail) {
        event.preventDefault();
        head.focus();
      }
    }
    document.addEventListener("keydown", onKeyDown);
    return () => document.removeEventListener("keydown", onKeyDown);
  }, []);

  // When a request ends and focus was lost to the page, bring it back into the dialog.
  useEffect(() => {
    if (!busy && box.current && !box.current.contains(document.activeElement)) {
      const node = box.current;
      (node.querySelector<HTMLElement>("[data-autofocus]") ?? node.querySelector<HTMLElement>(FOCUSABLE) ?? node).focus();
    }
  }, [busy]);

  return createPortal(
    <div className="scrim">
      <div
        ref={box}
        className="dlg"
        role={kind}
        aria-modal="true"
        aria-labelledby={titleId}
        aria-describedby={description ? descriptionId : undefined}
        tabIndex={-1}
      >
        <div className="stack-6">
          <h2 id={titleId}>{title}</h2>
          {description ? (
            <div id={descriptionId} className="muted">
              {description}
            </div>
          ) : null}
        </div>
        {children}
      </div>
    </div>,
    document.body,
  );
}

/** The buttons of a dialog, right-aligned, Cancel first. */
export function DialogActions({ children }: { children: ReactNode }) {
  return <div className="dlg-actions">{children}</div>;
}
