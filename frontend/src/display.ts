// Per-device display preferences: light/dark theme, chat text size, language.
export type Theme = "system" | "light" | "dark";
export type TextSize = "small" | "normal" | "large" | "xl";
export type Display = { theme: Theme; text: TextSize; lang: "en" | "he" };

const KEY = "am-display";
// The user portal speaks Hebrew by default; the admin panel English.
const isPortal = Boolean((window as unknown as { __PORTAL__?: boolean }).__PORTAL__);
const DEFAULT: Display = { theme: "system", text: "normal", lang: isPortal ? "he" : "en" };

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
  root.lang = d.lang;
  root.dir = d.lang === "he" ? "rtl" : "ltr";
}

export function saveDisplay(d: Display) {
  applyDisplay(d);
  try {
    localStorage.setItem(KEY, JSON.stringify(d));
  } catch {
    /* private mode: applies until reload */
  }
}
