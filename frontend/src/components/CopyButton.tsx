import { useEffect, useRef, useState } from "react";
import { copyText } from "../lib/clipboard";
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

  const onClick = async () => {
    setState("busy");
    let found: CopyPayload | null;
    try {
      found = await payload();
    } catch {
      finish("failed");
      return;
    }
    if (found === null) {
      finish("empty");
      return;
    }
    setDone(found.done);
    finish((await copyText(found.text)) ? "copied" : "failed");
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
