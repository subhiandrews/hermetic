export type Theme = "light" | "dark";

const KEY = "hermetic-theme";

function storage(): Storage | null {
  try {
    return window.localStorage;
  } catch {
    return null; // blocked site data
  }
}

/** The theme the viewer chose, if they did; otherwise the page follows the system setting. */
export function savedTheme(): Theme | null {
  const value = storage()?.getItem(KEY);
  return value === "light" || value === "dark" ? value : null;
}

export function currentTheme(): Theme {
  return (
    savedTheme() ?? (window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light")
  );
}

export function applyTheme(theme: Theme | null): void {
  if (theme) document.documentElement.dataset.theme = theme;
  else delete document.documentElement.dataset.theme;
}

export function chooseTheme(theme: Theme): void {
  try {
    storage()?.setItem(KEY, theme);
  } catch {
    // Storage refuses writes (quota, private mode): the choice still applies for this page.
  }
  applyTheme(theme);
}
