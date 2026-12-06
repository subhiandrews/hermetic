import type { Role } from "./roles";

export interface NavItem {
  to: string;
  label: string;
  /** The least role that may use the page; null for a page everyone who may read the dashboard sees. */
  least: Role | null;
  /** Paths that also count as "here" for the current-page mark. */
  also?: string[];
}

/**
 * The header's links, in order. A link is drawn only for a role that may use its page ("absent, not
 * greyed out"); the route itself is guarded as well (`RequireRole` in App.tsx).
 *
 * THE ONE PLACE TO ADD A PAGE: add it here with the least role that may use it, and wrap its route
 * in `<RequireRole least=... />`. Nothing else in the header changes.
 */
export const NAV_ITEMS: readonly NavItem[] = [
  { to: "/", label: "Services", least: null, also: ["/services"] },
  { to: "/members", label: "Members", least: "admin" },
  { to: "/audit", label: "Audit log", least: "admin" },
];

/** The entry in the account menu (not a header link): every signed-in role has an Account page. */
export const ACCOUNT_ITEM: NavItem = { to: "/account", label: "Account", least: "viewer" };

export function isHere(item: NavItem, pathname: string): boolean {
  if (item.to === "/" ? pathname === "/" : pathname === item.to || pathname.startsWith(`${item.to}/`)) return true;
  return (item.also ?? []).some((prefix) => pathname === prefix || pathname.startsWith(`${prefix}/`));
}
