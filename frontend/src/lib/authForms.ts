import { ApiError } from "../api/client";

/** The shortest password the server takes (`MIN_LENGTH` in src/hermetic/web/auth/passwords.py). */
export const MIN_PASSWORD = 12;
/** The longest it takes (`MAX_LENGTH` there). */
export const MAX_PASSWORD = 1024;

const EMAIL = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;

/** Shaped like an address and nothing more: the proof is the link sent to it. */
export function emailProblem(value: string): string | null {
  return EMAIL.test(value.trim()) && value.trim().length <= 254 ? null : "Enter an email address, like name@company.example.";
}

/** The server counts characters, not UTF-16 units. */
export function newPasswordProblem(value: string): string | null {
  const length = [...value].length;
  if (length < MIN_PASSWORD) return `Use at least ${MIN_PASSWORD} characters. A passphrase works well.`;
  return length > MAX_PASSWORD ? `Use at most ${MAX_PASSWORD} characters.` : null;
}

export function requiredProblem(value: string, what: string): string | null {
  return value.trim() ? null : `Enter ${what}.`;
}

/** What to say about a 422, by the field the server named. */
const FIELD_TEXT: Record<string, string> = {
  email: "Enter an email address, like name@company.example.",
  password: `Use ${MIN_PASSWORD} to ${MAX_PASSWORD} characters, without control characters.`,
  workspace: "Enter a workspace name of up to 200 characters.",
  name: "Enter your name, up to 200 characters.",
  setup_code: "Enter the setup code from the server log.",
};

/** The fields a 422 names, with our wording; unknown fields are left out. */
export function serverFieldErrors(error: unknown): Record<string, string> {
  if (!(error instanceof ApiError)) return {};
  const found: Record<string, string> = {};
  for (const problem of error.problems) {
    const text = Object.hasOwn(FIELD_TEXT, problem.field) ? FIELD_TEXT[problem.field] : undefined;
    if (text) found[problem.field] = text;
  }
  return found;
}

/** "45 seconds", "3 minutes". */
export function waitWords(seconds: number): string {
  if (seconds < 60) return `${seconds} second${seconds === 1 ? "" : "s"}`;
  const minutes = Math.ceil(seconds / 60);
  return `${minutes} minute${minutes === 1 ? "" : "s"}`;
}

/** The wall-clock time `seconds` from now, as HH:MM, for "try again at 14:32". */
export function timeIn(seconds: number, now: Date = new Date()): string {
  const at = new Date(now.getTime() + seconds * 1000);
  return at.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
}

/** A request that failed for a reason the page has no special wording for. Never quotes the
 * server: the words are ours, chosen by the error's code. */
export function failureText(error: unknown): string {
  if (!(error instanceof ApiError)) return "Could not reach the server. Check your connection and try again.";
  switch (error.code) {
    case "throttled":
      return error.retryAfter
        ? `Too many requests. Try again in ${waitWords(error.retryAfter)}.`
        : "Too many requests. Wait a little, then try again.";
    case "busy":
      return "The server is busy. Try again in a moment.";
    case "no_mail":
      return "This server cannot send email, so it cannot send links. Whoever runs it sets that up: the server needs --smtp-host, --smtp-from and --public-url.";
    case "no_accounts":
      return "This server does not keep accounts.";
    default:
      return `Something went wrong (${error.status}). Try again.`;
  }
}

/** The token of an emailed link, which the server puts after `#token=` so it never reaches a log. */
export function tokenFromHash(hash: string): string | null {
  return new URLSearchParams(hash.replace(/^#/, "")).get("token") || null;
}
