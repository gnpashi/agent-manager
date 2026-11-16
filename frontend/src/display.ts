// Per-device display preferences: light/dark theme and chat text size.
export type Theme = "system" | "light" | "dark";
export type TextSize = "small" | "normal" | "large" | "xl";
export type Display = { theme: Theme; text: TextSize };

const KEY = "am-display";
const DEFAULT: Display = { theme: "system", text: "normal" };

export function loadDisplay(): Display {
  try {
    return { ...DEFAULT, ...JSON.parse(localStorage.getItem(KEY) || "{}") };
  } catch {
    return DEFAULT;
  }
}

export function applyDisplay(d: Display) {
  const root = document.documentElement;
  if (d.theme === "system") delete root.dataset.theme;
  else root.dataset.theme = d.theme;
  root.dataset.text = d.text;
}

export function saveDisplay(d: Display) {
  applyDisplay(d);
  try {
    localStorage.setItem(KEY, JSON.stringify(d));
  } catch {
    /* private mode: applies until reload */
  }
}
