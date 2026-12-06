import { useEffect, useRef } from "react";
import { Link, Navigate, Outlet, useLocation } from "react-router-dom";
import { ErrorNote, Loading } from "../components/Parts";
import type { Role } from "../lib/roles";
import { ROLE_LABEL } from "../lib/roles";
import { useTitle } from "../lib/useTitle";
import { useSession } from "./session";

/** Where a person was going when sign-in interrupted them, passed to the sign-in page. */
export interface SignInState {
  from?: string;
  /** The server ended a session that looked signed in. */
  ended?: boolean;
  /** A notice from the page that leads here (a finished password reset). */
  notice?: "reset" | "left";
}

/** Shows the page for anyone who may read the dashboard: signed in, or the install is open (no
 * accounts, or setup mode). Anyone else goes to sign-in, once, and comes back after it. */
export function RequireSession() {
  const session = useSession();
  const location = useLocation();
  if (session.loading) return <Loading what="the dashboard" />;
  if (session.failed) return <ErrorNote error={null} what="your session" onRetry={session.retry} />;
  if (!session.open && !session.signedIn) {
    // Someone who left is sent to sign-in with a notice and no way back to this page.
    const state: SignInState = session.departed
      ? { notice: "left" }
      : { from: `${location.pathname}${location.search}`, ended: session.ended };
    return <Navigate to="/sign-in" replace state={state} />;
  }
  return <Outlet />;
}

/** Shows the page only to a role that may use it; to anyone else, a 403 page. The nav does not draw
 * the link for such a role either, so this is what a typed address meets. */
export function RequireRole({ least }: { least: Role }) {
  const session = useSession();
  if (session.can(least)) return <Outlet />;
  return <Forbidden least={least} />;
}

export function Forbidden({ least }: { least?: Role }) {
  useTitle("No access");
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => heading.current?.focus(), []);
  return (
    <div className="card notice" role="alert">
      <h1 ref={heading} tabIndex={-1} className="title-test">
        403: you do not have access to this page
      </h1>
      <p className="muted">
        {least ? `It needs the ${ROLE_LABEL[least]} role or higher. ` : ""}Ask an admin of your workspace if you think you should
        have it.
      </p>
      <Link to="/" className="btn">
        Back to Services
      </Link>
    </div>
  );
}
