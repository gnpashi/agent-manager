// Client-side checks with visible messages. Forms use noValidate: the browser's
// own validation only shows a small bubble (easy to miss on phones) and
// silently blocks the submit.

export type Errors = Record<string, string>;

export const TOKEN_RE = /^\d{5,}:[A-Za-z0-9_-]{30,}$/;
const NAME_RE = /^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$/;

// Lowercase and turn spaces/underscores into dashes while typing.
export const normalizeName = (v: string) => v.toLowerCase().replace(/[\s_]+/g, "-");

export function checkName(v: string): string {
  const n = v.trim();
  if (!n) return "Give the agent a name.";
  if (n.length < 3 || n.length > 32) return "Use 3–32 characters.";
  if (!NAME_RE.test(n)) return "Use only lowercase letters, digits and dashes (not at the start or end).";
  return "";
}

export function checkToken(v: string, required = true): string {
  const t = v.trim();
  if (!t) return required ? "Paste the bot token from @BotFather." : "";
  if (!TOKEN_RE.test(t)) return "That doesn't look like a bot token (it looks like 123456789:AAH…).";
  return "";
}

export function checkAllowFrom(v: string): string {
  return v.split(/[\s,]+/).filter(Boolean).length ? "" : "Add at least one Telegram user ID or @username, or the bot will ignore everyone.";
}

export const required = (v: string, msg: string) => (v.trim() ? "" : msg);

export function checkMem(v: string): string {
  return !v.trim() || /^\d+[mg]$/i.test(v.trim()) ? "" : "Use a number with m or g, e.g. 256m or 1g.";
}

export function checkCpus(v: string): string {
  if (!v.trim()) return "";
  const n = Number(v);
  return n >= 0.1 && n <= 4 ? "" : "Use a number between 0.1 and 4.";
}

export const clean = (e: Errors): Errors => Object.fromEntries(Object.entries(e).filter(([, v]) => v));

// Scroll the first invalid field into view and focus it.
export function focusFirstError(): void {
  requestAnimationFrame(() => {
    const el = document.querySelector<HTMLElement>(".field.has-error");
    if (!el) return;
    el.scrollIntoView({ behavior: "smooth", block: "center" });
    el.querySelector<HTMLElement>("input, select, textarea")?.focus({ preventScroll: true });
  });
}
