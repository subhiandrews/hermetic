import type { ReactNode } from "react";
import { Link } from "react-router-dom";
import { Logo } from "./Logo";
import { ThemeToggle } from "./ThemeToggle";

/** The frame of the signed-out pages: the logo, a link to the other page of the pair, and a card. */
export function AuthLayout({ aside, children }: { aside?: ReactNode; children: ReactNode }) {
  return (
    <>
      <a className="skip" href="#main">
        Skip to content
      </a>
      <header className="auth-top">
        <Link to="/" className="brand" aria-label="Hermetic home">
          <Logo />
        </Link>
        <span className="auth-aside muted">{aside}</span>
        <ThemeToggle />
      </header>
      <main id="main" className="auth-main" tabIndex={-1}>
        {children}
      </main>
    </>
  );
}
