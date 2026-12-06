/** The mark: a hexagon (the sealed vessel) holding a white H whose bar is the seal. The hexagon's
 * colour is `--primary` (#4f46e5 on light, #6366f1 on dark, as on the logo board); the H stays white.
 * The same shapes are in public/favicon.svg. */
export function LogoMark({ size = 28, label }: { size?: number; label?: string }) {
  return (
    <svg
      className="logo-mark"
      width={size}
      height={size}
      viewBox="0 0 48 48"
      role={label ? "img" : undefined}
      aria-label={label}
      aria-hidden={label ? undefined : true}
      focusable="false"
    >
      <polygon
        className="logo-hex"
        points="24,4 41.3,14 41.3,34 24,44 6.7,34 6.7,14"
        strokeWidth="4"
        strokeLinejoin="round"
      />
      <rect x="15.5" y="14.5" width="4.6" height="19" rx="2.3" fill="#fff" />
      <rect x="27.9" y="14.5" width="4.6" height="19" rx="2.3" fill="#fff" />
      <rect x="17.5" y="21.7" width="13" height="4.6" rx="2.3" fill="#fff" />
    </svg>
  );
}

/** The mark and the lowercase wordmark, as the header shows them. */
export function Logo() {
  return (
    <span className="logo">
      <LogoMark />
      <span className="wordmark">hermetic</span>
    </span>
  );
}
