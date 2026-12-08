import { Link } from "react-router-dom";
import { ApiError } from "../api/client";

export interface Crumb {
  label: string;
  to?: string;
}

/** Where the viewer is: every step but the last is a link back. */
export function Breadcrumb({ items }: { items: Crumb[] }) {
  return (
    <nav aria-label="Breadcrumb" className="crumbs">
      {items.map((item, index) => (
        <span key={`${index}-${item.label}`} className="crumb-item">
          {index > 0 ? <span aria-hidden="true">/</span> : null}
          {item.to ? (
            <Link className="crumb" to={item.to}>
              {item.label}
            </Link>
          ) : (
            <span aria-current="page" className="crumb-current">
              {item.label}
            </span>
          )}
        </span>
      ))}
    </nav>
  );
}

/** A command, request or reply, as text. */
export function Code({ children }: { children: string }) {
  return (
    <div className="code" tabIndex={0} role="region" aria-label="Code, scrollable">
      <pre>{children}</pre>
    </div>
  );
}

export function Loading({ what }: { what: string }) {
  return (
    <p className="note" role="status">
      Loading {what}…
    </p>
  );
}

/** A failed request, in words that never quote the server's reply. */
export function ErrorNote({
  error,
  what,
  onRetry,
}: {
  error: unknown;
  what: string;
  onRetry?: () => void;
}) {
  const missing = error instanceof ApiError && error.status === 404;
  return (
    <div className="card notice" role="alert">
      <p>{missing ? `${what} was not found.` : `Could not load ${what}.`}</p>
      {!missing && onRetry ? (
        <button type="button" className="btn" onClick={onRetry}>
          Try again
        </button>
      ) : null}
    </div>
  );
}
