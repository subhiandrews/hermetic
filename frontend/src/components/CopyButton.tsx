import { useEffect, useRef, useState } from "react";
import { copyPending, copyText } from "../lib/clipboard";
import { CopyIcon } from "./Icons";

export interface CopyPayload {
  text: string;
  /** What the button says once copied, for example "Copied 6 curls". */
  done: string;
}

interface Props {
  label: string;
  /** The text to copy; may fetch it. Resolve null when there is nothing to copy. */
  payload: () => Promise<CopyPayload | null> | CopyPayload | null;
  variant?: "outline" | "link";
  icon?: boolean;
}

type State = "idle" | "busy" | "copied" | "empty" | "failed";

const RESET_MS = 2000;

export function CopyButton({ label, payload, variant = "outline", icon = true }: Props) {
  const [state, setState] = useState<State>("idle");
  const [done, setDone] = useState("Copied");
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);

  useEffect(() => () => clearTimeout(timer.current), []);

  const finish = (next: State) => {
    setState(next);
    clearTimeout(timer.current);
    timer.current = setTimeout(() => setState("idle"), RESET_MS);
  };

  const onClick = () => {
    setState("busy");
    // Everything up to the clipboard call must stay synchronous, or Safari drops the click's
    // user activation (see copyPending).
    let result: ReturnType<Props["payload"]>;
    try {
      result = payload();
    } catch {
      finish("failed");
      return;
    }
    if (!(result instanceof Promise)) {
      if (result === null) {
        finish("empty");
        return;
      }
      setDone(result.done);
      void copyText(result.text).then((ok) => finish(ok ? "copied" : "failed"));
      return;
    }
    const found: { payload: CopyPayload | null } = { payload: null };
    const text = result.then((payloadResult) => {
      found.payload = payloadResult;
      return payloadResult?.text ?? null;
    });
    copyPending(text).then(
      (outcome) => {
        if (outcome === null) {
          finish("empty");
          return;
        }
        if (found.payload) setDone(found.payload.done);
        finish(outcome ? "copied" : "failed");
      },
      () => finish("failed"),
    );
  };

  const shown =
    state === "copied"
      ? `${done} ✓`
      : state === "failed"
        ? "Copy failed"
        : state === "empty"
          ? "Nothing to copy"
          : label;

  return (
    <>
      <button
        type="button"
        className={variant === "link" ? "btn-link" : "btn"}
        onClick={onClick}
        disabled={state === "busy"}
      >
        {icon && variant === "outline" ? <CopyIcon /> : null}
        {shown}
      </button>
      <span className="sr-only" role="status" aria-live="polite">
        {state === "idle" || state === "busy" ? "" : shown}
      </span>
    </>
  );
}
