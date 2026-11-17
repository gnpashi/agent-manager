// "New" markers: which conversations got an answer you haven't seen yet.
// The server tells when each conversation last got a message from the agent
// (/portal/activity); when you last looked is kept in this browser.

export type Activity = Record<string, Record<string, string>>; // agent -> session -> ISO time

const ms = (iso?: string) => (iso ? Date.parse(iso) || 0 : 0);
const key = (agentId: string) => `am-seen-${agentId}`;

function load(agentId: string): Record<string, string> | null {
  try {
    const raw = localStorage.getItem(key(agentId));
    return raw ? JSON.parse(raw) : null;
  } catch {
    return null;
  }
}

function save(agentId: string, seen: Record<string, string>) {
  try {
    localStorage.setItem(key(agentId), JSON.stringify(seen));
  } catch {
    /* private mode */
  }
}

/** You've looked at this conversation up to `at` (default now). */
export function markSeen(agentId: string, sessionId: string, at?: string) {
  const seen = load(agentId) ?? {};
  const stamp = new Date(Math.max(Date.now(), at ? ms(at) : 0)).toISOString();
  if (ms(seen[sessionId]) >= ms(stamp)) return;
  seen[sessionId] = stamp;
  save(agentId, seen);
  window.dispatchEvent(new Event("am:seen"));
}

/** The first time on this browser everything counts as seen, not as new. */
export function initSeen(activity: Activity) {
  for (const [agentId, sessions] of Object.entries(activity)) {
    if (load(agentId) === null) save(agentId, { ...sessions });
  }
}

export function unreadSessions(activity: Activity | undefined, agentId: string): Set<string> {
  const out = new Set<string>();
  const sessions = activity?.[agentId];
  if (!sessions) return out;
  const seen = load(agentId) ?? {};
  for (const [sid, at] of Object.entries(sessions)) if (ms(at) > ms(seen[sid])) out.add(sid);
  return out;
}
