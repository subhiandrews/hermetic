import { useEffect, useRef, useState } from "react";
import { Link, Outlet, useLocation } from "react-router-dom";
import { useSession } from "../auth/session";
import { ACCOUNT_ITEM, isHere, NAV_ITEMS } from "../lib/nav";
import { RoleBadge } from "./Badges";
import { Logo } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

function initials(name: string): string {
  const letters = name
    .split(/[\s@.]+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0]);
  return letters.join("").toUpperCase() || "?";
}

/** The signed-in person: name, workspace and role, with Sign out. */
function AccountMenu() {
  const { me, signOut } = useSession();
  const [open, setOpen] = useState(false);
  const [signOutFailed, setSignOutFailed] = useState(false);
  const button = useRef<HTMLButtonElement>(null);
  const panel = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => {
      if (event.key === "Escape") {
        setOpen(false);
        button.current?.focus();
      }
    };
    const onClick = (event: MouseEvent) => {
      if (!panel.current?.contains(event.target as Node) && !button.current?.contains(event.target as Node)) setOpen(false);
    };
    document.addEventListener("keydown", onKey);
    document.addEventListener("mousedown", onClick);
    return () => {
      document.removeEventListener("keydown", onKey);
      document.removeEventListener("mousedown", onClick);
    };
  }, [open]);

  if (!me) return null;
  const shown = me.user.name || me.user.email;
  return (
    <div className="account">
      <button
        ref={button}
        type="button"
        className="who"
        aria-expanded={open}
        aria-controls="account-panel"
        aria-label={`Account menu for ${shown}`}
        onClick={() => setOpen(!open)}
      >
        <span className="avatar" aria-hidden="true">
          {initials(shown)}
        </span>
        <span className="who-text">
          <span className="who-name">{shown}</span>
          <span className="who-ws">{me.workspace.name}</span>
        </span>
        <RoleBadge role={me.role} />
      </button>
      {open ? (
        <div id="account-panel" ref={panel} className="menu" aria-label="Account">
          <div className="menu-id">
            <span className="strong wrap">{shown}</span>
            {me.user.name ? <span className="small muted wrap">{me.user.email}</span> : null}
            <span className="small muted wrap">{me.workspace.name}</span>
            <RoleBadge role={me.role} />
          </div>
          <Link to={ACCOUNT_ITEM.to} className="btn" onClick={() => setOpen(false)}>
            {ACCOUNT_ITEM.label}
          </Link>
          <button
            type="button"
            className="btn"
            onClick={() => {
              // On success the session guard sends this page to sign-in; on failure the person is still
              // signed in, and is told so.
              setSignOutFailed(false);
              signOut().catch(() => setSignOutFailed(true));
            }}
          >
            Sign out
          </button>
          {signOutFailed ? (
            <p role="alert" className="small">
              Could not sign out. You are still signed in; try again.
            </p>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}

/** Shown in setup mode only: no account exists yet, so the dashboard is open to anyone. */
function SetupBanner() {
  return (
    <div className="banner" role="region" aria-label="Setup mode">
      <p>
        <b>Setup mode.</b> Anyone can see and record until the Owner registers.
      </p>
      <Link to="/register" className="btn btn-primary">
        Register
      </Link>
    </div>
  );
}

export function Layout() {
  const session = useSession();
  const { pathname } = useLocation();
  const readable = session.open || session.signedIn;
  const items = NAV_ITEMS.filter((item) => readable && (item.least === null || session.can(item.least)));
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <header className="topbar">
        <div className="topbar-inner">
          <Link to="/" className="brand" aria-label="Hermetic home">
            <Logo />
          </Link>
          {items.length > 0 ? (
            <nav className="nav" aria-label="Main">
              {items.map((item) => (
                <Link key={item.to} to={item.to} aria-current={isHere(item, pathname) ? "page" : undefined}>
                  {item.label}
                </Link>
              ))}
            </nav>
          ) : null}
          <div className="topbar-end">
            <ThemeToggle />
            <AccountMenu />
          </div>
        </div>
      </header>
      {session.setup ? <SetupBanner /> : null}
      <main id="main" className="page" tabIndex={-1}>
        <Outlet />
      </main>
    </>
  );
}
