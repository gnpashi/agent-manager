import DOMPurify from "dompurify";
import { marked } from "marked";
import { memo, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from "react";
import { Agent, BASE, ChatAttachment, ChatIntro, ChatMessage, ChatSearchHit, ChatSession, Reminder, Uploaded, api, fmtBytes } from "../api";
import { ErrorBox } from "../components";
import { Icon } from "../icons";
import { locale, t } from "../i18n";
import { friendly } from "../friendly";
import { PushState, disablePush, enablePush, pushState } from "../pwa";
import { Activity, markSeen, unreadSessions } from "../unread";

const MAX_UPLOAD = 25 * 1024 * 1024;
const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];

marked.setOptions({ gfm: true, breaks: true });

// Agent output is untrusted: render markdown, then sanitize. Links open in a new tab.
export function renderMarkdown(text: string): string {
  const html = marked.parse(text, { async: false }) as string;
  const clean = DOMPurify.sanitize(html, { FORBID_TAGS: ["style", "form", "input", "button"], FORBID_ATTR: ["style"] });
  return clean.replace(/<a /g, '<a target="_blank" rel="noopener noreferrer" ');
}

// Server URLs are relative to the app ("api/agents/..."); make them absolute under BASE.
const absUrl = (url: string) => (url.startsWith("http") || url.startsWith("/") ? url : `${BASE}/${url}`);

// Grow the text box with its content (up to ~6 lines). Borders included, so a
// single line has exactly the CSS height and nothing jumps when it resets.
function fitHeight(el: HTMLTextAreaElement) {
  el.style.height = "";
  const borders = el.offsetHeight - el.clientHeight;
  if (el.scrollHeight > el.clientHeight) el.style.height = `${Math.min(el.scrollHeight + borders, 160)}px`;
}

const MAX_RECORDING_MS = 5 * 60 * 1000;
const fmtDuration = (ms: number) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`;
};

// Time under each message: "14:05" today, "Mon 14:05" this week, else "12 Nov, 14:05".
function msgTime(iso?: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return "";
  const time = d.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" });
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return time;
  if (today.getTime() - d.getTime() < 6 * 86_400_000) return `${d.toLocaleDateString(locale, { weekday: "short" })} ${time}`;
  return `${d.toLocaleDateString(locale, { day: "numeric", month: "short" })}, ${time}`;
}

// Messages written while offline wait here (per conversation) and are sent
// when the connection is back, also after a reload.
type Queued = { id: string; payload: Record<string, unknown>; message: ChatMessage };
const outboxKey = (agentId: string, sid: string) => `am-chat-outbox-${agentId}-${sid}`;
function loadOutbox(agentId: string, sid: string): Queued[] {
  try {
    return JSON.parse(localStorage.getItem(outboxKey(agentId, sid)) || "[]");
  } catch {
    return [];
  }
}
function saveOutbox(agentId: string, sid: string, q: Queued[]) {
  try {
    if (q.length) localStorage.setItem(outboxKey(agentId, sid), JSON.stringify(q));
    else localStorage.removeItem(outboxKey(agentId, sid));
  } catch {
    /* private mode: the queue lives only in memory */
  }
}

// Any image in the chat opens full screen.
const openImage = (src: string, name: string, href: string) =>
  window.dispatchEvent(new CustomEvent("am:image", { detail: { src, name, href } }));

const PAGE = 100; // messages per history page (the server's page size)

/** Put a fresh page of the newest messages into the list: messages loaded
 *  earlier (older pages) stay, local ones not yet on the server stay at the end. */
function mergeLatest(list: ChatMessage[], page: ChatMessage[]): ChatMessage[] {
  const ids = new Set(page.map((m) => m.message_id));
  const firstIdx = list.findIndex((m) => ids.has(m.message_id));
  const older = firstIdx === -1 ? [] : list.slice(0, firstIdx).filter((m) => !ids.has(m.message_id));
  const local = list.filter((m) => (m.pending || m.queued) && !ids.has(m.message_id));
  return [...older, ...page, ...local];
}

const newMessageId = () => (crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`);

const randomId = () => Math.random().toString(36).slice(2, 10);

async function copyText(text: string): Promise<boolean> {
  try {
    await navigator.clipboard.writeText(text);
    return true;
  } catch {
    // Older browsers / non-secure pages
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  }
}

// A notification link opens a specific conversation: ?session=...
function sessionFromUrl(): string | null {
  const sid = new URLSearchParams(location.search).get("session");
  return sid && /^[A-Za-z0-9_-]{1,64}$/.test(sid) ? sid : null;
}
const storeKey = (agentId: string) => `am-chat-session-${agentId}`;
function loadSession(agentId: string): string | null {
  try {
    return localStorage.getItem(storeKey(agentId));
  } catch {
    return null;
  }
}
function saveSession(agentId: string, sid: string) {
  try {
    localStorage.setItem(storeKey(agentId), sid);
  } catch {
    /* private mode */
  }
}

// What you were typing, per conversation, kept until you send it.
const draftKey = (agentId: string, sid: string) => `am-draft-${agentId}-${sid}`;
function loadDraft(agentId: string, sid: string): string {
  try {
    return localStorage.getItem(draftKey(agentId, sid)) ?? "";
  } catch {
    return "";
  }
}
function saveDraft(agentId: string, sid: string, text: string) {
  try {
    if (text.trim()) localStorage.setItem(draftKey(agentId, sid), text);
    else localStorage.removeItem(draftKey(agentId, sid));
  } catch {
    /* private mode */
  }
}

// The message you're answering: shown above the text box, quoted in the bubble.
type ReplyTo = { message_id: string; role: string; excerpt: string };
const excerptOf = (m: ChatMessage) => m.content.split(/\s+/).join(" ").trim().slice(0, 280) || t("(a file)");

type Pending = { key: string; file: File; status: "uploading" | "done" | "error"; result?: Uploaded; error?: string; preview?: string };

export type ChatAgent = Pick<Agent, "id" | "name" | "status" | "chat_enabled">;

export default function Chat({
  agent,
  onEnable,
  sessionPrefix = "web-",
  defaultSession = "web",
  activity,
}: {
  agent: ChatAgent;
  // Admin only: turn on chat for an older agent. Without it, users see a short notice.
  onEnable?: (a: Agent) => void;
  // Conversations this viewer may use (the portal enforces the same prefix server-side).
  sessionPrefix?: string;
  defaultSession?: string;
  // Portal: when each conversation last got an answer, for "new" markers.
  activity?: Activity;
}) {
  const newSessionId = () => `${sessionPrefix}${randomId()}`;
  const [sessions, setSessions] = useState<ChatSession[]>([]);
  const [sessionId, setSessionId] = useState<string>(() => {
    const linked = sessionFromUrl();
    if (linked && (linked === defaultSession || linked.startsWith(sessionPrefix))) return linked;
    const saved = loadSession(agent.id);
    return saved && (saved === defaultSession || saved.startsWith(sessionPrefix)) ? saved : defaultSession;
  });
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [connected, setConnected] = useState(false);
  const [reason, setReason] = useState("");
  const [typing, setTyping] = useState(false);
  // The server says the agent hasn't finished the last message (survives reloads).
  const [working, setWorking] = useState(false);
  const [text, setText] = useState(() => loadDraft(agent.id, sessionId));
  const [replyTo, setReplyTo] = useState<ReplyTo | null>(null);
  const [pending, setPending] = useState<Pending[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [enabling, setEnabling] = useState(false);
  const [dragging, setDragging] = useState(false);
  const dragDepth = useRef(0);
  const headRef = useRef<HTMLDivElement>(null);
  const [panel, setPanel] = useState(false);
  const [focusId, setFocusId] = useState<string | null>(null);
  useEffect(() => {
    if (!sessionFromUrl()) return;
    const url = new URL(location.href);
    url.searchParams.delete("session");
    url.searchParams.delete("agent");
    history.replaceState(history.state, "", url.toString());
  }, []);
  const wsRef = useRef<WebSocket | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const connectedRef = useRef(false);
  const [atBottom, setAtBottom] = useState(true);
  const [unseen, setUnseen] = useState(false);
  const seenCount = useRef(0);
  const [hasMore, setHasMore] = useState(false);
  const [intro, setIntro] = useState<ChatIntro | null>(null);
  useEffect(() => {
    api.chatIntro(agent.id).then(setIntro).catch(() => setIntro({ welcome: "", starters: [] }));
  }, [agent.id]);
  const [loadingOlder, setLoadingOlder] = useState(false);
  const restoreScroll = useRef<{ height: number; top: number } | null>(null);
  const refreshRef = useRef<() => void>(() => {});
  const [lightbox, setLightbox] = useState<{ src: string; name: string; href: string } | null>(null);
  // A notification was tapped while this page was already open: show its
  // conversation, with what arrived meanwhile.
  useEffect(() => {
    const onOpen = (e: Event) => {
      const target = new URL((e as CustomEvent<string>).detail, location.href);
      const aid = target.searchParams.get("agent");
      if (aid && aid !== agent.id) return; // another agent's: the portal switches agents
      const sid = target.searchParams.get("session");
      if (!sid || !/^[A-Za-z0-9_-]{1,64}$/.test(sid) || !(sid === defaultSession || sid.startsWith(sessionPrefix))) return;
      stick.current = true;
      setSessionId((cur) => {
        if (cur === sid) refreshRef.current();
        return sid;
      });
    };
    window.addEventListener("am:open-session", onOpen);
    return () => window.removeEventListener("am:open-session", onOpen);
  }, [defaultSession, sessionPrefix, agent.id]);
  useEffect(() => {
    const onImage = (e: Event) => setLightbox((e as CustomEvent).detail);
    window.addEventListener("am:image", onImage);
    return () => window.removeEventListener("am:image", onImage);
  }, []);
  const fileInput = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const running = agent.status === "running" || agent.status === "error";

  const loadSessions = useCallback(() => {
    api.chatSessions(agent.id).then(setSessions).catch(() => {});
  }, [agent.id]);

  // Drafts: switching conversations brings back what you'd typed there.
  const draftFor = useRef(`${agent.id}/${sessionId}`);
  useEffect(() => {
    const k = `${agent.id}/${sessionId}`;
    if (draftFor.current === k) return;
    draftFor.current = k;
    setText(loadDraft(agent.id, sessionId));
    setReplyTo(null);
    requestAnimationFrame(() => textareaRef.current && fitHeight(textareaRef.current));
  }, [agent.id, sessionId]);
  useEffect(() => {
    if (draftFor.current === `${agent.id}/${sessionId}`) saveDraft(agent.id, sessionId, text);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [text]);

  // "New" markers: the conversation on screen counts as seen.
  const [, setSeenTick] = useState(0);
  useEffect(() => {
    const bump = () => setSeenTick((n) => n + 1);
    window.addEventListener("am:seen", bump);
    return () => window.removeEventListener("am:seen", bump);
  }, []);
  useEffect(() => {
    if (!activity) return;
    const look = () => {
      if (document.visibilityState !== "visible") return;
      const last = messages.length ? messages[messages.length - 1].created_at : undefined;
      markSeen(agent.id, sessionId, last ?? undefined);
    };
    look();
    document.addEventListener("visibilitychange", look);
    return () => document.removeEventListener("visibilitychange", look);
  }, [activity, agent.id, sessionId, messages]);
  const unread = activity ? unreadSessions(activity, agent.id) : new Set<string>();
  unread.delete(sessionId);

  // History + live connection for the current session.
  useEffect(() => {
    if (!agent.chat_enabled || !running) return;
    saveSession(agent.id, sessionId);
    let cancelled = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    setMessages([]);
    setHasMore(false);
    setTyping(false);
    setWorking(false);
    stick.current = true;
    // Only the newest page; older messages load when you scroll up.
    api
      .chatHistory(agent.id, sessionId)
      .then((h) => {
        if (cancelled) return;
        setHasMore(h.length >= PAGE);
        // Messages still waiting to be sent (written offline) stay visible.
        const queued = loadOutbox(agent.id, sessionId).filter((q) => !h.some((m) => m.message_id === q.id));
        setMessages([...h, ...queued.map((q) => ({ ...q.message, pending: true, queued: true }))]);
      })
      .catch((e) => !cancelled && setError(friendly(e.message)));
    // What arrived while this page was asleep (phone locked, app in the
    // background: the connection was closed) is fetched again.
    const refreshLatest = () =>
      api
        .chatHistory(agent.id, sessionId)
        .then((h) => {
          if (cancelled) return;
          setMessages((list) => {
            // More than a page arrived meanwhile: the rest loads when scrolling up.
            if (h.length && !list.some((m) => m.message_id === h[0].message_id)) setHasMore(h.length >= PAGE);
            return mergeLatest(list, h);
          });
        })
        .catch(() => {});
    refreshRef.current = refreshLatest;
    let connectedOnce = false;
    let hiddenAt = 0;
    // Tell the server whether this page is being looked at: it notifies the
    // phone only when nobody is watching the conversation.
    const sendVisibility = () => {
      const ws = wsRef.current;
      if (ws?.readyState === WebSocket.OPEN)
        ws.send(JSON.stringify({ type: "visibility", payload: { visible: document.visibilityState === "visible" } }));
    };
    loadSessions();

    // Merge only the fields a protocol message actually carries (an update has no
    // attachments and usually no kind; it must not erase them).
    const upsert = (m: Partial<ChatMessage> & { message_id: string }) =>
      setMessages((list) => {
        const fields = Object.fromEntries(Object.entries(m).filter(([, v]) => v !== undefined)) as Partial<ChatMessage>;
        const i = list.findIndex((x) => x.message_id === m.message_id);
        if (i === -1)
          return [...list, { role: "agent", kind: "", content: "", attachments: [], created_at: new Date().toISOString(), ...fields } as ChatMessage];
        const copy = list.slice();
        copy[i] = { ...copy[i], ...fields, pending: false };
        return copy;
      });

    const connect = () => {
      if (cancelled) return;
      const proto = location.protocol === "https:" ? "wss" : "ws";
      const ws = new WebSocket(
        `${proto}://${location.host}${BASE}/api/agents/${agent.id}/chat/ws?session_id=${encodeURIComponent(sessionId)}`,
      );
      wsRef.current = ws;
      ws.onopen = sendVisibility;
      ws.onmessage = (ev) => {
        let msg: { type: string; payload?: Record<string, unknown> };
        try {
          msg = JSON.parse(ev.data);
        } catch {
          return;
        }
        const p = (msg.payload ?? {}) as Record<string, unknown>;
        switch (msg.type) {
          case "status":
            setConnected(Boolean(p.connected));
            setReason(String(p.reason ?? ""));
            setTyping(Boolean(p.typing));
            connectedRef.current = Boolean(p.connected);
            if (p.connected) {
              attempt = 0;
              setWorking(Boolean(p.working));
              if (connectedOnce) refreshLatest();
              connectedOnce = true;
              // Send what was written while offline, in order.
              const queue = loadOutbox(agent.id, sessionId);
              if (queue.length && ws.readyState === WebSocket.OPEN) {
                for (const q of queue) ws.send(JSON.stringify({ type: "message.send", id: q.id, payload: q.payload }));
                saveOutbox(agent.id, sessionId, []);
                setMessages((list) => list.map((m) => (m.queued ? { ...m, queued: false } : m)));
                setTimeout(loadSessions, 700);
              }
            }
            break;
          case "turn":
            setWorking(Boolean(p.working));
            break;
          case "quota": {
            // Over today's message limit: the message didn't go out. Put it
            // back in the box so nothing typed is lost.
            const id = String(p.message_id);
            setMessages((list) => {
              const m = list.find((x) => x.message_id === id);
              if (m?.content) setText((cur) => cur || m.content);
              return list.filter((x) => x.message_id !== id);
            });
            setError(t("You've reached today's message limit ({limit}). It resets at midnight.", { limit: Number(p.limit) || 0 }));
            break;
          }
          case "typing.start":
            setTyping(true);
            break;
          case "typing.stop":
            setTyping(false);
            break;
          case "message.create":
          case "message.update": {
            const kind =
              p.kind !== undefined ? String(p.kind) : p.thought ? "thought" : p.placeholder ? "placeholder" : undefined;
            const id = String(p.message_id);
            setMessages((list) => {
              const i = list.findIndex((x) => x.message_id === id);
              const prev = i === -1 ? null : list[i];
              const next: ChatMessage = {
                role: "agent",
                kind: "",
                content: "",
                attachments: [],
                created_at: new Date().toISOString(),
                ...(prev ?? {}),
                message_id: id,
                pending: false,
                ...(kind !== undefined ? { kind } : prev?.kind === "placeholder" ? { kind: "" } : {}),
                ...(p.content !== undefined ? { content: String(p.content) } : {}),
                ...(p.attachments !== undefined ? { attachments: p.attachments as ChatAttachment[] } : {}),
              } as ChatMessage;
              if (i === -1) return [...list, next];
              const copy = list.slice();
              copy[i] = next;
              return copy;
            });
            break;
          }
          case "message.delete":
            setMessages((list) => list.filter((m) => m.message_id !== p.message_id));
            break;
          case "session.deleted":
            // Deleted in another tab or device.
            setSessionId(newSessionId());
            break;
          case "user.message":
            upsert({
              message_id: String(p.message_id),
              role: "user",
              kind: "",
              content: String(p.content ?? ""),
              attachments: (p.attachments as ChatAttachment[]) ?? [],
            });
            break;
          case "error":
            upsert({
              message_id: `err-${Date.now()}`,
              role: "system",
              kind: "error",
              content: String(p.message ?? "Error"),
              attachments: [],
            });
            break;
        }
      };
      ws.onclose = () => {
        if (cancelled) return;
        setConnected(false);
        connectedRef.current = false;
        attempt += 1;
        retry = setTimeout(connect, Math.min(1000 * 2 ** Math.min(attempt, 4), 15000));
      };
    };
    connect();
    const onVisible = () => {
      sendVisibility();
      if (document.visibilityState === "hidden") hiddenAt = Date.now();
      else if (hiddenAt && Date.now() - hiddenAt > 20_000) refreshLatest();
      const ws = wsRef.current;
      if (document.visibilityState === "visible" && ws && ws.readyState > WebSocket.OPEN) {
        clearTimeout(retry);
        attempt = 0;
        connect();
      }
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      cancelled = true;
      clearTimeout(retry);
      document.removeEventListener("visibilitychange", onVisible);
      wsRef.current?.close();
    };
  }, [agent.id, agent.chat_enabled, running, sessionId, loadSessions]);

  useEffect(() => {
    if (focusId) {
      // Opened from a search result: show that message.
      const el = listRef.current?.querySelector(`[data-mid="${CSS.escape(focusId)}"]`);
      if (el) {
        stick.current = false;
        el.scrollIntoView({ block: "center" });
        el.classList.add("flash");
        setTimeout(() => el.classList.remove("flash"), 2000);
        setFocusId(null);
      }
      return;
    }
    if (stick.current && listRef.current) listRef.current.scrollTop = listRef.current.scrollHeight;
    // Scrolled up and something new arrived: say so on the jump button.
    if (!stick.current && messages.length > seenCount.current && messages[messages.length - 1]?.role !== "user" && !loadingOlder)
      setUnseen(true);
    seenCount.current = messages.length;
  }, [messages, typing, focusId]);

  async function loadOlder() {
    if (loadingOlder || !hasMore) return;
    const first = messages.find((m) => !m.pending && !m.queued);
    if (!first) return;
    setLoadingOlder(true);
    try {
      const older = await api.chatHistory(agent.id, sessionId, first.message_id);
      const el = listRef.current;
      if (el) restoreScroll.current = { height: el.scrollHeight, top: el.scrollTop };
      setHasMore(older.length >= PAGE);
      setMessages((list) => {
        const have = new Set(list.map((m) => m.message_id));
        return [...older.filter((m) => !have.has(m.message_id)), ...list];
      });
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setLoadingOlder(false);
    }
  }

  // Older messages were added on top: keep what you were looking at in place.
  useLayoutEffect(() => {
    const r = restoreScroll.current;
    const el = listRef.current;
    if (!r || !el) return;
    restoreScroll.current = null;
    el.scrollTop = r.top + (el.scrollHeight - r.height);
    seenCount.current = messages.length;
  }, [messages]);

  function jumpToBottom() {
    const el = listRef.current;
    if (!el) return;
    stick.current = true;
    el.scrollTo({ top: el.scrollHeight, behavior: "smooth" });
    setUnseen(false);
  }

  function addFiles(files: FileList | File[]) {
    for (let file of Array.from(files)) {
      // Pasted screenshots are all called "image.png"; give them a useful name.
      if (/^image\.(png|jpe?g|gif|webp)$/i.test(file.name)) {
        const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
        file = new File([file], `pasted-${stamp}.${file.name.split(".").pop()}`, { type: file.type });
      }
      const key = `${file.name}-${file.size}-${Math.random()}`;
      if (file.size > MAX_UPLOAD) {
        setPending((p) => [...p, { key, file, status: "error", error: t("Larger than 25 MB") }]);
        continue;
      }
      const preview = IMAGE_TYPES.includes(file.type) ? URL.createObjectURL(file) : undefined;
      setPending((p) => [...p, { key, file, status: "uploading", preview }]);
      api
        .uploadFile(agent.id, file)
        .then((result) => setPending((p) => p.map((x) => (x.key === key ? { ...x, status: "done", result } : x))))
        .catch((e) => setPending((p) => p.map((x) => (x.key === key ? { ...x, status: "error", error: friendly(e.message) } : x))));
    }
  }

  // While the agent works: only the dots. Its thinking and tool steps are folded
  // into a collapsed "Show steps" above the answer once the turn is done.
  const lastUserId = useMemo(() => [...messages].reverse().find((m) => m.role === "user")?.message_id, [messages]);
  const { items, awaiting } = useMemo(() => groupTurns(messages, typing, working), [messages, typing, working]);

  const uploading = pending.some((p) => p.status === "uploading");
  const ready = pending.filter((p) => p.status === "done");
  // Offline is fine: the message waits in the outbox.
  const canSend = !uploading && (text.trim().length > 0 || ready.length > 0);

  const replyToMessage = useCallback((m: ChatMessage) => {
    setReplyTo({ message_id: m.message_id, role: m.role, excerpt: excerptOf(m) });
    requestAnimationFrame(() => textareaRef.current?.focus());
  }, []);
  // Tapping a quote shows the message it answers (when it's loaded).
  const showMessage = useCallback((mid: string) => {
    const el = listRef.current?.querySelector(`[data-mid="${CSS.escape(mid)}"]`);
    if (!el) return;
    stick.current = false;
    el.scrollIntoView({ block: "center", behavior: "smooth" });
    el.classList.add("flash");
    setTimeout(() => el.classList.remove("flash"), 2000);
  }, []);

  /** Send now if connected, else keep it for when the connection is back. */
  function deliver(id: string, payload: Record<string, unknown>, message: ChatMessage) {
    const ws = wsRef.current;
    if (ws && ws.readyState === WebSocket.OPEN && connectedRef.current) {
      ws.send(JSON.stringify({ type: "message.send", id, payload }));
      setTimeout(loadSessions, 700);
      return;
    }
    saveOutbox(agent.id, sessionId, [...loadOutbox(agent.id, sessionId), { id, payload, message: { ...message, pending: false } }]);
    setMessages((list) => list.map((m) => (m.message_id === id ? { ...m, queued: true } : m)));
  }

  /** Send a previous message again (same text and files). */
  function resend(m: ChatMessage) {
    const id = newMessageId();
    const voice = m.attachments.find(isAudio);
    const files = m.attachments
      .filter((a) => !isAudio(a) && a.path)
      .map((a) => ({ path: a.path!, name: a.filename, size: a.size ?? 0, content_type: a.content_type ?? "" }));
    const quote = m.attachments.find(isReply);
    const copy: ChatMessage = { ...m, message_id: id, pending: true, queued: false, created_at: new Date().toISOString() };
    stick.current = true;
    setMessages((list) => [...list, copy]);
    deliver(
      id,
      { content: m.content, ...(voice ? { voice } : {}), ...(files.length ? { files } : {}), ...(quote ? { reply: { message_id: quote.message_id } } : {}) },
      copy,
    );
  }

  /** Put a previous message back in the composer to change and send it again. */
  function editMessage(m: ChatMessage) {
    setText(m.content);
    const quote = m.attachments.find(isReply);
    if (quote?.message_id) setReplyTo({ message_id: quote.message_id, role: quote.role ?? "", excerpt: quote.excerpt ?? "" });
    const files = m.attachments.filter((a) => !isAudio(a) && !isReply(a) && a.path);
    if (files.length)
      setPending((p) => [
        ...p,
        ...files.map((a) => ({
          key: `${a.path}-${Math.random()}`,
          file: new File([], a.filename),
          status: "done" as const,
          result: { path: a.path!, name: a.filename, size: a.size ?? 0, content_type: a.content_type ?? "" },
          preview: IMAGE_TYPES.includes(a.content_type ?? "") ? `${absUrl(a.url)}&inline=1` : undefined,
        })),
      ]);
    requestAnimationFrame(() => {
      const ta = textareaRef.current;
      if (!ta) return;
      ta.focus();
      fitHeight(ta);
      ta.setSelectionRange(ta.value.length, ta.value.length);
    });
  }

  // ---- voice messages: record, transcribe on the server, send the text
  const [voiceOn, setVoiceOn] = useState(false);
  const [recStart, setRecStart] = useState<number | null>(null);
  const [now, setNow] = useState(0);
  const [failedVoice, setFailedVoice] = useState<{ blob: Blob; error: string } | null>(null);
  const recorder = useRef<MediaRecorder | null>(null);
  const discard = useRef(false);
  useEffect(() => {
    api
      .voiceStatus()
      .then((r) => setVoiceOn(r.enabled && typeof MediaRecorder !== "undefined" && Boolean(navigator.mediaDevices?.getUserMedia)))
      .catch(() => {});
  }, []);
  useEffect(() => {
    if (recStart === null) return;
    const t = setInterval(() => {
      setNow(Date.now());
      if (Date.now() - recStart > MAX_RECORDING_MS) stopRecording(true);
    }, 250);
    return () => clearInterval(t);
  }, [recStart]); // eslint-disable-line react-hooks/exhaustive-deps

  async function startRecording() {
    setError(null);
    setFailedVoice(null);
    let stream: MediaStream;
    try {
      stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    } catch {
      setError(t("Microphone access was denied. Allow it in the browser's site settings to send voice messages."));
      return;
    }
    const mime = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus", "audio/webm"].find((m) => MediaRecorder.isTypeSupported(m));
    const r = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
    const chunks: Blob[] = [];
    const started = Date.now();
    r.ondataavailable = (e) => e.data.size && chunks.push(e.data);
    r.onstop = () => {
      stream.getTracks().forEach((tr) => tr.stop());
      setRecStart(null);
      recorder.current = null;
      if (discard.current) return;
      if (Date.now() - started < 700) return setError(t("Hold on a little longer: that recording was too short."));
      void sendVoice(new Blob(chunks, { type: (r.mimeType || mime || "audio/webm").split(";")[0] }));
    };
    recorder.current = r;
    discard.current = false;
    r.start(250);
    setRecStart(started);
    setNow(started);
  }

  function stopRecording(keep: boolean) {
    discard.current = !keep;
    if (recorder.current?.state === "recording") recorder.current.stop();
  }

  async function sendVoice(blob: Blob) {
    const id = newMessageId();
    const local = URL.createObjectURL(blob);
    stick.current = true;
    setFailedVoice(null);
    setMessages((list) => [
      ...list,
      {
        message_id: id,
        role: "user",
        kind: "",
        content: "",
        pending: true,
        created_at: new Date().toISOString(),
        attachments: [{ type: "audio", url: local, filename: "voice", content_type: blob.type }],
      },
    ]);
    try {
      const { attachment, transcript } = await api.voiceMessage(agent.id, blob);
      setMessages((list) => list.map((m) => (m.message_id === id ? { ...m, content: transcript, attachments: [attachment] } : m)));
      deliver(id, { content: transcript, voice: attachment }, {
        message_id: id, role: "user", kind: "", content: transcript, attachments: [attachment], created_at: new Date().toISOString(),
      });  // prettier-ignore
    } catch (e) {
      setMessages((list) => list.filter((m) => m.message_id !== id));
      setFailedVoice({ blob, error: (e as Error).message });
    }
  }

  /** A suggested first message: sent as is, or put in the box to finish
   *  when it ends with "…". */
  function pickStarter(textValue: string) {
    const open = /(…|\.\.\.)\s*$/.test(textValue);
    if (open) {
      setText(textValue.replace(/(…|\.\.\.)\s*$/, ""));
      requestAnimationFrame(() => {
        const ta = textareaRef.current;
        if (!ta) return;
        ta.focus();
        fitHeight(ta);
        ta.setSelectionRange(ta.value.length, ta.value.length);
      });
      return;
    }
    const id = newMessageId();
    const message: ChatMessage = { message_id: id, role: "user", kind: "", content: textValue, pending: true, created_at: new Date().toISOString(), attachments: [] };
    stick.current = true;
    setMessages((list) => [...list, message]);
    deliver(id, { content: textValue, files: [] }, message);
  }

  function stopTask() {
    const ws = wsRef.current;
    if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify({ type: "stop" }));
  }

  function send() {
    if (!canSend) return;
    const id = newMessageId();
    const files = ready.map((p) => p.result!);
    const message: ChatMessage = {
        message_id: id,
        role: "user",
        kind: "",
        content: text,
        pending: true,
        created_at: new Date().toISOString(),
        attachments: ready.map((p) => ({
          filename: p.result!.name,
          url: p.preview ?? api.fileUrl(agent.id, p.result!.path),
          content_type: p.result!.content_type,
          size: p.result!.size,
          type: IMAGE_TYPES.includes(p.result!.content_type) ? "image" : "file",
          path: p.result!.path,
        })),
      };
    if (replyTo) message.attachments.unshift({ type: "reply", url: "", filename: "", ...replyTo });
    setMessages((list) => [...list, message]);
    // What's stored for later must not point at this page's temporary image previews.
    deliver(id, { content: text, files, ...(replyTo ? { reply: { message_id: replyTo.message_id } } : {}) }, {
      ...message,
      attachments: message.attachments.map((a) => (a.url.startsWith("blob:") ? { ...a, url: api.fileUrl(agent.id, a.path!) } : a)),
    });
    setText("");
    setReplyTo(null);
    setPending((p) => p.filter((x) => x.status !== "done"));
    stick.current = true;
    // Keep the keyboard open and shrink the box back to one line.
    const ta = textareaRef.current;
    if (ta) {
      ta.style.height = "";
      ta.focus({ preventScroll: true });
    }
  }

  if (!agent.chat_enabled && !onEnable) {
    return (
      <div className="card empty">
        <p className="muted">{t("Chat isn't available for {name} yet. Please check back later.", { name: agent.name })}</p>
      </div>
    );
  }
  if (!agent.chat_enabled && onEnable) {
    return (
      <div className="card empty">
        <h2>Web chat isn't enabled for this agent yet</h2>
        <p className="muted">
          This agent was created before web chat existed. Enabling it updates the agent's settings and restarts it (a few
          seconds). Telegram keeps working.
        </p>
        <ErrorBox error={error} />
        <button
          className="btn primary"
          disabled={enabling}
          onClick={async () => {
            setEnabling(true);
            setError(null);
            try {
              onEnable(await api.enableChat(agent.id));
            } catch (e) {
              setError((e as Error).message);
            } finally {
              setEnabling(false);
            }
          }}
        >
          {enabling ? "Enabling…" : "Enable chat"}
        </button>
      </div>
    );
  }
  if (!running) {
    return (
      <div className="card empty">
        <p className="muted">
          {onEnable
            ? `The agent is ${agent.status}. Start it to chat.`
            : ["creating", "starting"].includes(agent.status)
              ? t("Your assistant is being set up. This page will update by itself when it's ready.")
              : t("The assistant isn't running right now. Try again later.")}
        </p>
      </div>
    );
  }

  const firstUser = messages.find((m) => m.role === "user" && m.content.trim())?.content.trim().split("\n")[0].slice(0, 60);
  const sessionOptions = sessions.some((s) => s.session_id === sessionId)
    ? sessions
    : [{ session_id: sessionId, title: firstUser || t("New conversation"), updated_at: "", messages: messages.length }, ...sessions];

  return (
    <div
      className={`card chat ${dragging ? "dragging" : ""}`}
      // Counting enter/leave keeps the overlay steady while moving over messages.
      onDragEnter={(e) => {
        if (!e.dataTransfer.types.includes("Files")) return;
        e.preventDefault();
        dragDepth.current += 1;
        setDragging(true);
      }}
      onDragOver={(e) => {
        if (e.dataTransfer.types.includes("Files")) e.preventDefault();
      }}
      onDragLeave={() => {
        dragDepth.current = Math.max(0, dragDepth.current - 1);
        if (dragDepth.current === 0) setDragging(false);
      }}
      onDrop={(e) => {
        e.preventDefault();
        dragDepth.current = 0;
        setDragging(false);
        if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
      }}
    >
      <div className="chat-head" ref={headRef}>
        <button className="btn sm chat-title" onClick={() => setPanel((v) => !v)} aria-expanded={panel} title={t("Conversations: switch, search, rename, delete")}>
          <Icon name="menu" />
          <span className="chat-title-text">{sessionTitle(sessionOptions.find((s) => s.session_id === sessionId))}</span>
          {unread.size > 0 && <span className="new-dot" aria-label={t("New answers in other conversations")} />}
        </button>
        <button className="btn sm" onClick={() => setSessionId(newSessionId())} title={t("Start a new conversation (the agent starts without this conversation's context)")}>
          {t("+ New")}<span className="hide-phone">{t("chat")}</span>
        </button>
        <span className={`small conn ${connected ? "ok" : "muted"}`} title={reason || t("Online")}>
          {connected ? "●" : "○"}
          <span className="hide-phone"> {connected ? t("Online") : reason ? friendly(reason) : t("Connecting…")}</span>
        </span>
        <NotifyButton />
      </div>
      {panel && (
        <SessionsPanel
          agentId={agent.id}
          top={headRef.current?.offsetHeight ?? 49}
          sessions={sessionOptions}
          current={sessionId}
          unread={unread}
          onClose={() => setPanel(false)}
          onOpen={(sid, mid) => {
            setPanel(false);
            if (mid) setFocusId(mid);
            if (sid !== sessionId) setSessionId(sid);
          }}
          canOpen={(sid) => sid === defaultSession || sid.startsWith(sessionPrefix)}
          onChanged={loadSessions}
          onDeleted={(sid) => {
            loadSessions();
            if (sid === sessionId) {
              const next = sessions.find((s) => s.session_id !== sid);
              setSessionId(next ? next.session_id : newSessionId());
            }
          }}
        />
      )}

      <div className="chat-body">
      <div
        className="chat-list"
        ref={listRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          const near = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
          stick.current = near;
          if (near !== atBottom) setAtBottom(near);
          if (near && unseen) setUnseen(false);
          if (el.scrollTop < 150 && hasMore && !loadingOlder) void loadOlder();
        }}
      >
        {hasMore && (
          <div className="load-older">
            <button className="btn sm ghost" onClick={loadOlder} disabled={loadingOlder}>
              {loadingOlder ? t("Loading…") : t("Load earlier messages")}
            </button>
          </div>
        )}
        {messages.length === 0 && !hasMore && intro && <Intro name={agent.name} intro={intro} onPick={pickStarter} />}
        {items.map((it) =>
          it.type === "steps" ? (
            <Steps key={it.key} steps={it.steps} />
          ) : (
            <Message
              key={it.m.message_id}
              m={it.m}
              // The last message you sent, once the agent is done: send again or change it.
              actions={it.m.message_id === lastUserId && !typing && !awaiting && !it.m.pending ? { resend, edit: editMessage } : undefined}
              onReply={it.m.role === "user" || it.m.role === "agent" ? replyToMessage : undefined}
              onQuote={showMessage}
            />
          ),
        )}
        {(typing || awaiting) && (
          <div className="msg agent working">
            <div className="typing-dots">
              <span />
              <span />
              <span />
            </div>
            <Elapsed since={messages.find((m) => m.message_id === lastUserId)?.created_at} />
          </div>
        )}
      </div>
      {!atBottom && (
        <button className={`jump ${unseen ? "unseen" : ""}`} onClick={jumpToBottom} aria-label={unseen ? t("New messages: jump to the end") : t("Jump to the end")}>
          <Icon name="arrowDown" />
          {unseen && <span className="jump-label">{t("New")}</span>}
        </button>
      )}
      </div>
      {lightbox && <Lightbox {...lightbox} onClose={() => setLightbox(null)} />}

      {pending.length > 0 && (
        <div className="chips">
          {pending.map((p) => (
            <span key={p.key} className={`chip ${p.status}`}>
              {p.preview && <img src={p.preview} alt="" />}
              <span className="chip-name">{p.file.name}</span>
              <span className="muted small">
                {p.status === "uploading" ? "uploading…" : p.status === "error" ? p.error : fmtBytes(p.result?.size ?? p.file.size)}
              </span>
              <button className="chip-x" onClick={() => setPending((list) => list.filter((x) => x.key !== p.key))} aria-label={t("Remove")}>
                <Icon name="close" size={14} />
              </button>
            </span>
          ))}
        </div>
      )}

      {replyTo && recStart === null && (
        <div className="reply-bar">
          <Icon name="reply" size={15} className="icon inline" />
          <div className="reply-bar-text" dir="auto">
            <b>{replyTo.role === "user" ? t("Replying to yourself") : t("Replying to {name}", { name: agent.name })}</b>
            <span>{replyTo.excerpt}</span>
          </div>
          <button className="chip-x" onClick={() => setReplyTo(null)} aria-label={t("Cancel reply")}>
            <Icon name="close" size={14} />
          </button>
        </div>
      )}
      {failedVoice && (
        <div className="voice-failed">
          <span>
            <Icon name="mic" size={15} className="icon inline" /> {t("Voice message not sent: {error}", { error: friendly(failedVoice.error) })}
          </span>
          <button className="btn sm" onClick={() => sendVoice(failedVoice.blob)}>
            {t("Try again")}
          </button>
          <button className="btn sm ghost" onClick={() => setFailedVoice(null)}>
            {t("Discard")}
          </button>
        </div>
      )}
      {recStart !== null ? (
        <div className="composer recording">
          <button className="btn" onClick={() => stopRecording(false)} title={t("Cancel recording")} aria-label={t("Cancel recording")}>
            <Icon name="close" />
          </button>
          <span className="rec-indicator" aria-live="polite">
            <span className="rec-dot" /> {t("Recording…")} {fmtDuration(now - recStart)}
            <span className="muted small"> / {fmtDuration(MAX_RECORDING_MS)}</span>
          </span>
          <button className="btn primary" onClick={() => stopRecording(true)}>
            Send
          </button>
        </div>
      ) : (
      <div className="composer">
        <input
          ref={fileInput}
          type="file"
          multiple
          style={{ display: "none" }}
          onChange={(e) => {
            if (e.target.files) addFiles(e.target.files);
            e.target.value = "";
          }}
        />
        <PlusMenu
          onFile={() => fileInput.current?.click()}
          onVoice={voiceOn ? startRecording : undefined}
        />
        <textarea
          ref={textareaRef}
          value={text}
          dir="auto"
          rows={1}
          placeholder={connected ? t("Message {name}…", { name: agent.name }) : t("Offline: messages are sent when you're back online")}
          onChange={(e) => {
            setText(e.target.value);
            fitHeight(e.currentTarget);
          }}
          onKeyDown={(e) => {
            if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && window.matchMedia("(pointer: fine)").matches) {
              e.preventDefault();
              send();
            }
          }}
          onPaste={(e) => {
            let files = Array.from(e.clipboardData.files);
            if (!files.length)
              files = Array.from(e.clipboardData.items)
                .filter((i) => i.kind === "file")
                .map((i) => i.getAsFile())
                .filter((f): f is File => f !== null);
            if (files.length) {
              e.preventDefault();
              addFiles(files);
            }
          }}
        />
        {(typing || awaiting) && connected && !text.trim() && ready.length === 0 ? (
          <button className="btn stop" onClick={stopTask} title={t("Stop the current task")} aria-label={t("Stop the current task")}>
            <Icon name="stop" size={16} /> {t("Stop")}
          </button>
        ) : (
        <button
          className="btn primary"
          onClick={send}
          // Tapping Send must not take focus from the text box (on phones that
          // closes the keyboard and makes the whole layout jump).
          onPointerDown={(e) => e.preventDefault()}
          onMouseDown={(e) => e.preventDefault()}
          disabled={!canSend}
        >
          {uploading ? "…" : t("Send")}
        </button>
        )}
      </div>
      )}
      <ErrorBox error={error} />
    </div>
  );
}

type Item = { type: "msg"; m: ChatMessage } | { type: "steps"; key: string; steps: ChatMessage[] };
const isStep = (m: ChatMessage) => m.role === "agent" && (m.kind === "thought" || m.kind === "tool_calls");
const isPlaceholder = (m: ChatMessage) =>
  m.role === "agent" && (m.kind === "placeholder" || ((m.content === "…" || m.content === "") && !m.attachments?.length));
const AWAIT_LIMIT_MS = 10 * 60 * 1000; // stop showing dots for a reply that never came

function groupTurns(messages: ChatMessage[], typing: boolean, serverWorking = false): { items: Item[]; awaiting: boolean } {
  const lastUser = messages.map((m) => m.role).lastIndexOf("user");
  const after = lastUser === -1 ? [] : messages.slice(lastUser + 1);
  const answered = after.some((m) => m.role !== "user" && !isStep(m) && !isPlaceholder(m));
  const u = lastUser === -1 ? null : messages[lastUser];
  const recent = u ? u.pending || !u.created_at || Date.now() - new Date(u.created_at).getTime() < AWAIT_LIMIT_MS : false;
  // A message still waiting for the connection hasn't reached the agent: no dots.
  const awaiting = Boolean(u) && !u?.queued && !answered && (recent || serverWorking);
  const working = typing || awaiting;

  const items: Item[] = [];
  let steps: ChatMessage[] = [];
  const flush = () => {
    if (steps.length) items.push({ type: "steps", key: `steps-${steps[0].message_id}`, steps });
    steps = [];
  };
  messages.forEach((m, i) => {
    if (isStep(m)) return void steps.push(m);
    if (isPlaceholder(m)) return; // the dots stand in for it
    if (m.role === "user") flush();
    else if (m.role === "agent") flush(); // steps go right above the answer they led to
    items.push({ type: "msg", m });
    void i;
  });
  // Steps of the turn in progress stay hidden until it finishes.
  if (!working) flush();
  return { items, awaiting };
}

const Steps = memo(function Steps({ steps }: { steps: ChatMessage[] }) {
  const tools = steps.filter((s) => s.kind === "tool_calls").length;
  const label = [steps.some((s) => s.kind === "thought") && t("thinking"), tools && t(tools > 1 ? "{n} tool calls" : "{n} tool call", { n: tools })]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className="msg agent">
      <details className="msg-meta steps">
        <summary>{t("Show steps ({label})", { label })}</summary>
        {steps.map((s) => (
          <div key={s.message_id} className={`step step-${s.kind}`}>
            <div className="step-label">{s.kind === "thought" ? t("Thinking") : t("Tools")}</div>
            {s.kind === "tool_calls" ? (
              (s.content || "—").split("\n").map((line, i) => (
                <div key={i} className="small tool-line" dir="auto">
                  <Icon name="tool" size={13} /> <span>{line.replace(/^🔧\s*/, "")}</span>
                </div>
              ))
            ) : (
              <div className="small pre-wrap" dir="auto">
                {s.content || "—"}
              </div>
            )}
          </div>
        ))}
      </details>
    </div>
  );
});

type MessageActions = { resend: (m: ChatMessage) => void; edit: (m: ChatMessage) => void };

// Memoized: a new message re-renders only itself, not the whole conversation.
const Message = memo(function Message({
  m,
  actions,
  onReply,
  onQuote,
}: {
  m: ChatMessage;
  actions?: MessageActions;
  onReply?: (m: ChatMessage) => void;
  onQuote?: (messageId: string) => void;
}) {
  const html = useMemo(() => (m.role === "agent" && m.content ? renderMarkdown(m.content) : ""), [m.role, m.content]);
  if (m.role === "system")
    return (
      <div className="msg-system">
        {friendly(m.content)}
        <details className="error-details">
          <summary>{t("Details")}</summary>
          <span dir="ltr">{m.content}</span>
        </details>
      </div>
    );
  // PicoClaw's answers to Stop.
  if (m.role === "agent" && /^Task stopped\./.test(m.content)) return <div className="msg-note">{t("Stopped.")}</div>;
  if (m.role === "agent" && m.content === "No active task to stop.") return <div className="msg-note">{t("Nothing to stop.")}</div>;
  const placeholder = m.role === "agent" && (m.content === "…" || m.content === "") && !m.attachments?.length;
  // A voice message: the player first, its transcription under it.
  const voice = (m.attachments ?? []).filter(isAudio);
  const quote = (m.attachments ?? []).find(isReply);
  const others = (m.attachments ?? []).filter((a) => !isAudio(a) && !isReply(a));
  return (
    <div className={`msg ${m.role} ${m.pending ? "pending" : ""}`} data-mid={m.message_id}>
      <div className="bubble">
        {quote && (
          <button type="button" className="quote" dir="auto" onClick={() => quote.message_id && onQuote?.(quote.message_id)}>
            <span className="quote-who">{quote.role === "user" ? t("You") : t("Agent")}</span>
            <span className="quote-text">{quote.excerpt}</span>
          </button>
        )}
        {voice.map((a, i) => (
          <Attachment key={`v${i}`} a={a} />
        ))}
        {placeholder ? (
          <span className="typing-dots">
            <span />
            <span />
            <span />
          </span>
        ) : m.role === "agent" ? (
          <Markdown html={html} />
        ) : (
          m.content && (
            <div className={`pre-wrap ${voice.length ? "transcript" : ""}`} dir="auto">
              {m.content}
            </div>
          )
        )}
        {others.length > 0 && (
          <div className="attachments">
            {others.map((a, i) => (
              <Attachment key={i} a={a} />
            ))}
          </div>
        )}
      </div>
      <div className="msg-foot">
        {m.queued ? (
          <span className="queued">
            <Icon name="clock" size={13} /> {t("Waiting for connection…")}
          </span>
        ) : m.pending && voice.length > 0 && !m.content ? (
          <span>{t("Transcribing…")}</span>
        ) : (
          <span title={m.created_at ? new Date(m.created_at).toLocaleString(locale) : undefined}>{msgTime(m.created_at)}</span>
        )}
        {onReply && !m.pending && !placeholder && (
          <button type="button" className="msg-copy" onClick={() => onReply(m)} title={t("Reply to this message")} aria-label={t("Reply")}>
            <Icon name="reply" size={13} />
          </button>
        )}
        {actions && (
          <>
            <button type="button" className="msg-copy" onClick={() => actions.resend(m)} title={t("Send this message again")}>
              <Icon name="retry" size={13} /> {t("Retry")}
            </button>
            {voice.length === 0 && (
              <button type="button" className="msg-copy" onClick={() => actions.edit(m)} title={t("Change this message and send it again")}>
                <Icon name="edit" size={13} /> {t("Edit")}
              </button>
            )}
          </>
        )}
      </div>
    </div>
  );
});

// Agent markdown with a Copy button on every code block.
function Markdown({ html }: { html: string }) {
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    ref.current?.querySelectorAll("pre").forEach((pre) => {
      if (pre.parentElement?.classList.contains("code-wrap")) return;
      const wrap = document.createElement("div");
      wrap.className = "code-wrap";
      pre.replaceWith(wrap);
      wrap.appendChild(pre);
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "copy-code";
      btn.textContent = t("Copy");
      wrap.appendChild(btn);
    });
  }, [html]);
  return (
    <div
      className="md"
      dir="auto"
      ref={ref}
      dangerouslySetInnerHTML={{ __html: html }}
      onClick={async (e) => {
        const target = e.target as HTMLElement;
        if (target instanceof HTMLImageElement) {
          e.preventDefault();
          return openImage(target.src, target.alt || "image", target.src);
        }
        const btn = target.closest(".copy-code");
        if (!btn) return;
        const code = btn.parentElement?.querySelector("pre")?.innerText ?? "";
        btn.textContent = (await copyText(code)) ? t("Copied") : t("Couldn't copy");
        setTimeout(() => (btn.textContent = t("Copy")), 1500);
      }}
    />
  );
}

const sessionTitle = (s?: ChatSession) =>
  s?.title || (s?.messages ? t("Conversation ({n} messages)", { n: s.messages }) : t("New conversation"));

function when(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  const days = Math.floor((Date.now() - d.getTime()) / 86_400_000);
  if (days < 1 && d.getDate() === new Date().getDate()) return d.toLocaleTimeString(locale, { hour: "2-digit", minute: "2-digit" });
  if (days < 7) return d.toLocaleDateString(locale, { weekday: "short" });
  return d.toLocaleDateString(locale, { day: "numeric", month: "short" });
}

function SessionsPanel({
  agentId,
  top,
  sessions,
  current,
  unread,
  onClose,
  onOpen,
  canOpen,
  onChanged,
  onDeleted,
}: {
  agentId: string;
  top: number;
  sessions: ChatSession[];
  current: string;
  unread?: Set<string>;
  onClose: () => void;
  onOpen: (sessionId: string, messageId?: string) => void;
  canOpen: (sessionId: string) => boolean;
  onChanged: () => void;
  onDeleted: (sessionId: string) => void;
}) {
  const [tab, setTab] = useState<"chats" | "reminders">("chats");
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<ChatSearchHit[] | null>(null);
  const [editing, setEditing] = useState<string | null>(null);
  const [name, setName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (q.trim().length < 2) return setHits(null);
    let stale = false;
    const t = setTimeout(() => {
      api
        .searchChat(agentId, q.trim())
        .then((r) => !stale && setHits(r))
        .catch((e) => !stale && setError(friendly(e.message)));
    }, 250);
    return () => {
      stale = true;
      clearTimeout(t);
    };
  }, [q, agentId]);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  async function rename(sid: string) {
    setBusy(true);
    setError(null);
    try {
      await api.renameChat(agentId, sid, name);
      setEditing(null);
      onChanged();
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(false);
    }
  }

  async function remove(s: ChatSession) {
    if (!confirm(t('Delete "{title}"? Its messages and the files the agent sent in it are removed. This can\'t be undone.', { title: sessionTitle(s) }))) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteChat(agentId, s.session_id);
      onDeleted(s.session_id);
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(false);
    }
  }

  const needle = q.trim().toLowerCase();
  const mark = (text: string) => {
    const i = text.toLowerCase().indexOf(needle);
    if (!needle || i < 0) return text;
    return (
      <>
        {text.slice(0, i)}
        <mark>{text.slice(i, i + needle.length)}</mark>
        {text.slice(i + needle.length)}
      </>
    );
  };

  return (
    <div className="sessions-panel" role="dialog" aria-label={t("Conversations")} style={{ top }}>
      <div className="sessions-tabs">
        <div className="seg-inline" role="tablist">
          <button role="tab" aria-selected={tab === "chats"} className={tab === "chats" ? "active" : ""} onClick={() => setTab("chats")}>
            <Icon name="menu" size={15} /> {t("Conversations")}
          </button>
          <button role="tab" aria-selected={tab === "reminders"} className={tab === "reminders" ? "active" : ""} onClick={() => setTab("reminders")}>
            <Icon name="clock" size={15} /> {t("Reminders")}
          </button>
        </div>
        <button className="btn sm ghost" onClick={onClose} aria-label={t("Close")}>
          <Icon name="close" />
        </button>
      </div>
      {tab === "reminders" ? (
        <Reminders agentId={agentId} canOpen={canOpen} onOpen={onOpen} />
      ) : (
        <>
      <div className="sessions-search">
        <input type="search" placeholder={t("Search all conversations…")} value={q} onChange={(e) => setQ(e.target.value)} autoFocus={matchMedia("(pointer: fine)").matches} />
      </div>
      <ErrorBox error={error} />
      <div className="sessions-list">
        {hits !== null ? (
          hits.length === 0 ? (
            <p className="muted small pad">{t('No messages match "{q}".', { q: q.trim() })}</p>
          ) : (
            hits.map((h) => (
              <button key={h.message_id} className="session-row hit" onClick={() => onOpen(h.session_id, h.message_id)}>
                <span className="session-name">{h.title || t("Conversation")}</span>
                <span className="muted small">{when(h.created_at)}</span>
                <span className="hit-snippet small">
                  <b>{h.role === "user" ? t("You: ") : ""}</b>
                  {mark(h.snippet)}
                </span>
              </button>
            ))
          )
        ) : (
          sessions.map((s) =>
            editing === s.session_id ? (
              <form
                key={s.session_id}
                className="session-row editing"
                onSubmit={(e) => {
                  e.preventDefault();
                  rename(s.session_id);
                }}
              >
                <input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} autoFocus placeholder={t("Conversation name")} />
                <button className="btn sm primary" disabled={busy}>
                  {t("Save")}
                </button>
                <button type="button" className="btn sm ghost" onClick={() => setEditing(null)}>
                  {t("Cancel")}
                </button>
              </form>
            ) : (
              <div key={s.session_id} className={`session-row ${s.session_id === current ? "active" : ""}`}>
                <button className="session-open" onClick={() => onOpen(s.session_id)}>
                  <span className="session-name">
                    {unread?.has(s.session_id) && <span className="new-dot" aria-label={t("New")} />}
                    {sessionTitle(s)}
                  </span>
                  <span className="muted small">{when(s.updated_at)}</span>
                </button>
                {s.messages > 0 && (
                  <span className="session-actions">
                    <button
                      className="btn sm ghost"
                      title={t("Rename")}
                      aria-label={t("Rename")}
                      onClick={() => {
                        setEditing(s.session_id);
                        setName(s.renamed ? s.title : "");
                      }}
                    >
                      <Icon name="edit" size={16} />
                    </button>
                    <button className="btn sm ghost" title={t("Delete")} aria-label={t("Delete")} disabled={busy} onClick={() => remove(s)}>
                      <Icon name="trash" size={16} />
                    </button>
                  </span>
                )}
              </div>
            ),
          )
        )}
      </div>
        </>
      )}
    </div>
  );
}

const PUSH_LABEL: Record<PushState, string> = {
  unsupported: t("This browser can't show notifications"),
  "needs-install": t("On iPhone/iPad, add this site to your Home Screen first (Share → Add to Home Screen), then turn notifications on from there"),
  denied: t("Notifications are blocked for this site. Allow them in the browser's site settings"),
  off: t("Notify me on this device when the agent answers"),
  on: t("Notifications are on for this device. Tap to turn off"),
};

// Bell: push notifications on this device when an answer arrives while the
// chat isn't open (phone locked, app in the background).
function NotifyButton() {
  const [state, setState] = useState<PushState | null>(null);
  const [busy, setBusy] = useState(false);
  const [msg, setMsg] = useState<string | null>(null);
  useEffect(() => {
    pushState().then(setState).catch(() => setState("unsupported"));
  }, []);
  if (state === null || state === "unsupported") return null;
  return (
    <span className="install">
      <button
        className={`btn sm ${state === "on" ? "" : "ghost"}`}
        title={PUSH_LABEL[state]}
        aria-label={PUSH_LABEL[state]}
        aria-pressed={state === "on"}
        disabled={busy}
        onClick={async () => {
          if (state === "needs-install" || state === "denied") return setMsg(PUSH_LABEL[state]);
          setBusy(true);
          setMsg(null);
          try {
            if (state === "on") {
              setState(await disablePush());
              setMsg(t("Notifications are off for this device."));
            } else {
              const next = await enablePush();
              setState(next);
              if (next === "on") {
                await api.pushTest();
                setMsg(t("Done. You'll get a notification when the agent answers and this chat isn't open."));
              } else setMsg(PUSH_LABEL[next]);
            }
          } catch (e) {
            setMsg((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        <Icon name={state === "on" ? "bell" : "bellOff"} />
      </button>
      {msg && (
        <div className="popover right" role="status" onClick={() => setMsg(null)}>
          {msg}
        </div>
      )}
    </span>
  );
}

const isReply = (a: ChatAttachment) => a.type === "reply";
const isAudio = (a: ChatAttachment) => a.type === "audio" || (a.content_type ?? "").startsWith("audio/");

function Attachment({ a }: { a: ChatAttachment }) {
  if (a.error || !a.url) return <span className="file-chip muted"><Icon name="alert" size={14} /> {a.filename}: {a.error ?? "unavailable"}</span>;
  const url = absUrl(a.url);
  if (isAudio(a)) {
    const src = url.startsWith("blob:") ? url : `${url}${url.includes("?") ? "&" : "?"}inline=1`;
    return (
      <audio
        className="voice"
        controls
        preload="metadata"
        src={src}
        // Chrome's recordings have no duration in their header ("Infinity"):
        // seeking to the end once makes the browser work it out.
        onLoadedMetadata={(e) => {
          const el = e.currentTarget;
          if (el.duration !== Infinity) return;
          const reset = () => {
            el.removeEventListener("durationchange", reset);
            el.currentTime = 0;
          };
          el.addEventListener("durationchange", reset);
          el.currentTime = 1e7;
        }}
      />
    );
  }
  const isImage = a.type === "image" || IMAGE_TYPES.includes(a.content_type ?? "");
  if (isImage) {
    const src = url.startsWith("blob:") ? url : `${url}${url.includes("?") ? "&" : "?"}inline=1`;
    return (
      <a
        href={url}
        target="_blank"
        rel="noreferrer"
        className="img-attachment"
        onClick={(e) => {
          e.preventDefault();
          openImage(src, a.filename, url);
        }}
      >
        <img src={src} alt={a.filename} loading="lazy" />
      </a>
    );
  }
  return (
    <a className="file-chip" href={url} download={a.filename}>
      <Icon name="file" size={15} /> {a.filename}
      {a.size ? <span className="muted small"> · {fmtBytes(a.size)}</span> : null}
    </a>
  );
}

// Full-screen image: tap the picture to zoom in and out, pinch also works.
function Lightbox({ src, name, href, onClose }: { src: string; name: string; href: string; onClose: () => void }) {
  const [zoom, setZoom] = useState(false);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    const prev = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => {
      window.removeEventListener("keydown", onKey);
      document.body.style.overflow = prev;
    };
  }, [onClose]);
  return (
    <div className="lightbox" role="dialog" aria-label={name} onClick={onClose}>
      <div className="lightbox-bar" onClick={(e) => e.stopPropagation()}>
        <span className="lightbox-name">{name}</span>
        {!href.startsWith("blob:") && (
          <a className="btn sm" href={href} download={name}>
            <Icon name="install" size={16} /> {t("Download")}
          </a>
        )}
        <button className="btn sm" onClick={onClose} aria-label={t("Close")}>
          <Icon name="close" size={16} />
        </button>
      </div>
      <div className={`lightbox-stage ${zoom ? "zoomed" : ""}`}>
        <img
          src={src}
          alt={name}
          onClick={(e) => {
            e.stopPropagation();
            setZoom((z) => !z);
          }}
        />
      </div>
    </div>
  );
}

// "+" next to the text box: a small menu to attach files or record a voice
// message. Without voice messages it opens the file picker directly.
function PlusMenu({ onFile, onVoice }: { onFile: () => void; onVoice?: () => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: Event) => ref.current && !ref.current.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("pointerdown", away);
    window.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("pointerdown", away);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  const pick = (f: () => void) => {
    setOpen(false);
    f();
  };
  return (
    <div className="plus-menu" ref={ref}>
      <button
        className={`btn plus ${open ? "open" : ""}`}
        onClick={() => (onVoice ? setOpen((o) => !o) : onFile())}
        onPointerDown={(e) => e.preventDefault()}
        title={onVoice ? t("Attach a file or record a voice message") : t("Attach files")}
        aria-label={onVoice ? t("Attach a file or record a voice message") : t("Attach files")}
        aria-haspopup={onVoice ? "menu" : undefined}
        aria-expanded={onVoice ? open : undefined}
      >
        <Icon name="plus" />
      </button>
      {open && onVoice && (
        <div className="plus-pop" role="menu">
          <button role="menuitem" onClick={() => pick(onVoice)}>
            <Icon name="mic" /> {t("Voice message")}
          </button>
          <button role="menuitem" onClick={() => pick(onFile)}>
            <Icon name="attach" /> {t("Attach file")}
          </button>
        </div>
      )}
    </div>
  );
}

const DAY_NAMES = (n: number) => new Date(2024, 0, 7 + n).toLocaleDateString(locale, { weekday: "short" });

/** "Every day at 08:00" for the cron schedules people ask for; the raw
 *  expression otherwise. */
function scheduleText(s: Reminder["schedule"]): string {
  if (s.kind === "at") return t("Once");
  if (s.kind === "every" && s.everyMs) {
    const min = Math.round(s.everyMs / 60000);
    if (min < 60) return t("Every {n} minutes", { n: min });
    if (min % 1440 === 0) return min === 1440 ? t("Every day") : t("Every {n} days", { n: min / 1440 });
    if (min % 60 === 0) return min === 60 ? t("Every hour") : t("Every {n} hours", { n: min / 60 });
    return t("Every {n} minutes", { n: min });
  }
  const parts = (s.expr || "").trim().split(/\s+/);
  if (parts.length === 5 && /^\d+$/.test(parts[0]) && /^\d+$/.test(parts[1]) && parts[3] === "*") {
    const time = `${parts[1].padStart(2, "0")}:${parts[0].padStart(2, "0")}`;
    const [, , dom, , dow] = parts;
    if (dom === "*" && dow === "*") return t("Every day at {time}", { time });
    if (dom === "*" && /^[0-7](,[0-7])*$|^[0-7]-[0-7]$/.test(dow)) {
      let days: number[] = [];
      if (dow.includes("-")) {
        const [a, b] = dow.split("-").map(Number);
        for (let d = a; d <= b; d++) days.push(d % 7);
      } else days = dow.split(",").map((d) => Number(d) % 7);
      return t("Every {days} at {time}", { days: days.map(DAY_NAMES).join(", "), time });
    }
    if (/^\d+$/.test(dom) && dow === "*") return t("Every month on day {day} at {time}", { day: dom, time });
  }
  return t("Repeats ({expr})", { expr: s.expr || "?" });
}

// Scheduled reminders and repeating tasks, with a Cancel button each.
function Reminders({ agentId, canOpen, onOpen }: { agentId: string; canOpen: (sid: string) => boolean; onOpen: (sid: string) => void }) {
  const [list, setList] = useState<Reminder[] | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    api
      .reminders(agentId)
      .then(setList)
      .catch((e) => setError(friendly(e.message)));
  }, [agentId]);
  useEffect(load, [load]);

  async function cancel(r: Reminder) {
    if (!confirm(t("Cancel this reminder? The assistant restarts for a few seconds."))) return;
    setBusy(r.id);
    setError(null);
    try {
      await api.cancelReminder(agentId, r.id);
      setList((l) => (l ?? []).filter((x) => x.id !== r.id));
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(null);
    }
  }

  return (
    <div className="sessions-list">
      <ErrorBox error={error} />
      {list === null && !error && <p className="muted small pad">{t("Loading…")}</p>}
      {list?.length === 0 && <p className="muted small pad">{t('No reminders right now. Ask the assistant, e.g. "Remind me tomorrow at 9 to call mom".')}</p>}
      {list?.map((r) => (
        <div key={r.id} className="reminder-row">
          <div className="reminder-main">
            <div className="reminder-text" dir="auto">
              {r.name || r.message}
            </div>
            {r.name && r.message && r.message !== r.name && (
              <div className="muted small" dir="auto">
                {r.message}
              </div>
            )}
            <div className="muted small">
              {scheduleText(r.schedule)}
              {r.next_run_ms ? ` · ${t("Next: {when}", { when: msgTime(new Date(r.next_run_ms).toISOString()) })}` : ""}
              {!r.enabled ? ` · ${t("Paused")}` : ""}
              {r.channel === "telegram" ? ` · ${t("In Telegram")}` : ""}
            </div>
            {r.session_id && canOpen(r.session_id) && (
              <button className="link-btn small" onClick={() => onOpen(r.session_id)}>
                {t("Open conversation")}
              </button>
            )}
          </div>
          <button className="btn sm" onClick={() => cancel(r)} disabled={busy !== null}>
            {busy === r.id ? "…" : t("Cancel reminder")}
          </button>
        </div>
      ))}
    </div>
  );
}

// A new conversation: the assistant's welcome and a few suggestions to start.
function Intro({ name, intro, onPick }: { name: string; intro: ChatIntro; onPick: (text: string) => void }) {
  const starters = intro.starters.length
    ? intro.starters
    : [t("What can you do?"), t("Remind me tomorrow at 9:00 to …"), t("Help me write a message to …"), t("Summarize a file I'll send you")];
  return (
    <div className="intro">
      <div className="msg agent">
        <div className="bubble">
          <div className="pre-wrap" dir="auto">
            {intro.welcome || t("Hi! I'm {name}. How can I help?", { name })}
          </div>
        </div>
      </div>
      <div className="starters">
        <span className="muted small">{t("Try one of these:")}</span>
        {starters.map((s) => (
          <button key={s} className="starter" dir="auto" onClick={() => onPick(s)}>
            {s}
          </button>
        ))}
      </div>
      <p className="muted small intro-hint">{t("Use + to attach a file or record a voice message.")}</p>
    </div>
  );
}

// How long the agent has been working on the last message: "0:12", "3:05", "1:02:03".
function Elapsed({ since }: { since?: string }) {
  const [now, setNow] = useState(Date.now());
  useEffect(() => {
    const id = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(id);
  }, []);
  if (!since) return null;
  const s = Math.max(0, Math.floor((now - new Date(since).getTime()) / 1000));
  const hms = s >= 3600 ? [Math.floor(s / 3600), Math.floor(s / 60) % 60, s % 60] : [Math.floor(s / 60), s % 60];
  const text = hms.map((v, i) => (i === 0 ? String(v) : String(v).padStart(2, "0"))).join(":");
  return (
    <span className="elapsed" title={new Date(since).toLocaleTimeString(locale)} dir="ltr">
      {text}
    </span>
  );
}
