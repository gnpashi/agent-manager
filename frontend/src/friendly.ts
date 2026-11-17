// Error texts people without a technical background can act on. The original
// text is kept as "details".
import { t } from "./i18n";

export function friendly(raw: string): string {
  const s = (raw || "").toLowerCase();
  if (!s) return t("Something went wrong. Try again.");
  if (/not logged in/.test(s)) return t("Your session ended. Please log in again.");
  if (/failed to fetch|networkerror|load failed|network ?error|internet/.test(s))
    return t("No internet connection. Your messages will be sent when it's back.");
  if (/reconnecting/.test(s)) return t("Reconnecting…");
  if (/chat is not enabled/.test(s)) return t("Chat isn't available for this assistant yet.");
  if (/the agent is (stopped|error)/.test(s)) return t("The assistant isn't running right now. Try again later.");
  if (/the agent is (starting|creating)|not reachable|could not reach|connection ?refused|timeouterror|oserror/.test(s))
    return t("The assistant is waking up. Try again in a moment.");
  if (/voice messages aren't set up/.test(s)) return t("Voice messages aren't available right now.");
  if (/no speech/.test(s)) return t("No speech was heard in the recording.");
  if (/too large|413/.test(s)) return t("The file is too large.");
  if (/message limit/.test(s)) return t("You've reached today's message limit.");
  if (/too many/.test(s)) return t("Too many requests. Wait a little and try again.");
  if (/\b401\b|unauthori[sz]ed|invalid.{0,20}(api )?key|authentication/.test(s))
    return t("The assistant's AI service rejected its key. Please tell the admin.");
  if (/\b402\b|insufficient|credit|quota|balance|payment/.test(s))
    return t("The assistant's AI service is out of credit. Please tell the admin.");
  if (/\b429\b|rate.?limit|overloaded|\b503\b|unavailable/.test(s)) return t("The AI service is busy. Try again in a minute.");
  if (/time.?out|deadline|timed out/.test(s)) return t("The assistant took too long to answer. Try again.");
  return t("Something went wrong. Try again.");
}
