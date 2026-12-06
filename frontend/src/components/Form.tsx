import { useCallback, useEffect, useRef, useState, type InputHTMLAttributes, type ReactNode, type RefObject } from "react";

/** A labelled input with a hint and an inline error, tied to the input with aria-describedby. */
export function TextField({
  id,
  label,
  hint,
  error,
  aside,
  invalid,
  alertId,
  ...input
}: {
  id: string;
  label: string;
  hint?: string;
  error?: string | null;
  aside?: ReactNode;
  /** The field is wrong but the words are in an alert elsewhere (`alertId`), as for a rejected sign-in. */
  invalid?: boolean;
  alertId?: string;
} & Omit<
  InputHTMLAttributes<HTMLInputElement>,
  "id" | "className"
>) {
  const described = [hint ? `${id}-hint` : null, error ? `${id}-error` : null, invalid ? (alertId ?? null) : null].filter(Boolean).join(" ");
  return (
    <div className="field">
      <div className="field-head">
        <label htmlFor={id}>{label}</label>
        {aside}
      </div>
      <input
        id={id}
        className="input"
        aria-invalid={error || invalid ? true : undefined}
        aria-describedby={described || undefined}
        {...input}
      />
      {hint ? (
        <span id={`${id}-hint`} className="hint">
          {hint}
        </span>
      ) : null}
      {error ? (
        <span id={`${id}-error`} className="field-error">
          {error}
        </span>
      ) : null}
    </div>
  );
}

export type AlertKind = "info" | "ok" | "warn" | "bad";

/** A message in a box. Warnings and errors are announced when they appear. */
export function Alert({ kind, children, id }: { kind: AlertKind; children: ReactNode; id?: string }) {
  return (
    <div id={id} className={`alert alert-${kind}`} role={kind === "bad" || kind === "warn" ? "alert" : undefined}>
      <span>{children}</span>
    </div>
  );
}

/** Moves focus to the first invalid field of the form each time `attempt` changes (a failed submit). */
export function useFocusFirstError(form: RefObject<HTMLFormElement | null>, attempt: number): void {
  useEffect(() => {
    if (attempt > 0) form.current?.querySelector<HTMLElement>('[aria-invalid="true"]')?.focus();
  }, [form, attempt]);
}

/** A heading that takes focus when its screen appears (each state of a page is its own component),
 * so a screen reader and a keyboard follow the page to a sent link, an expired one, a closed door. */
export function useHeadingFocus(): RefObject<HTMLHeadingElement | null> {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  return heading;
}

/** Seconds left of a wait the server asked for; `start` begins one. */
export function useCountdown(initial = 0): [number, (seconds: number) => void] {
  const [left, setLeft] = useState(initial);
  const running = left > 0;
  useEffect(() => {
    if (!running) return;
    const timer = window.setInterval(() => setLeft((value) => Math.max(0, value - 1)), 1000);
    return () => window.clearInterval(timer);
  }, [running]);
  const start = useCallback((seconds: number) => setLeft(Math.ceil(seconds)), []);
  return [left, start];
}

/** 42 seconds as 0:42. */
export function clock(seconds: number): string {
  return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, "0")}`;
}
