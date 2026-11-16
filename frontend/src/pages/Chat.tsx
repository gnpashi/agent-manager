import DOMPurify from "dompurify";
import { marked } from "marked";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Agent, BASE, ChatAttachment, ChatMessage, ChatSearchHit, ChatSession, Uploaded, api, fmtBytes } from "../api";
import { ErrorBox } from "../components";
import { PushState, disablePush, enablePush, pushState } from "../pwa";

const MAX_UPLOAD = 25 * 1024 * 1024;
const IMAGE_TYPES = ["image/png", "image/jpeg", "image/gif", "image/webp"];

marked.setOptions({ gfm: true, breaks: true });

// Agent output is untrusted: render markdown, then sanitize. Links open in a new tab.
function renderMarkdown(text: string): string {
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
  const time = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const today = new Date();
  if (d.toDateString() === today.toDateString()) return time;
  if (today.getTime() - d.getTime() < 6 * 86_400_000) return `${d.toLocaleDateString([], { weekday: "short" })} ${time}`;
  return `${d.toLocaleDateString([], { day: "numeric", month: "short" })}, ${time}`;
}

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

type Pending = { key: string; file: File; status: "uploading" | "done" | "error"; result?: Uploaded; error?: string; preview?: string };

export type ChatAgent = Pick<Agent, "id" | "name" | "status" | "chat_enabled">;

export default function Chat({
  agent,
  onEnable,
  sessionPrefix = "web-",
  defaultSession = "web",
}: {
  agent: ChatAgent;
  // Admin only: turn on chat for an older agent. Without it, users see a short notice.
  onEnable?: (a: Agent) => void;
  // Conversations this viewer may use (the portal enforces the same prefix server-side).
  sessionPrefix?: string;
  defaultSession?: string;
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
  const [text, setText] = useState("");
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
    history.replaceState(history.state, "", url.toString());
  }, []);
  const wsRef = useRef<WebSocket | null>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const stick = useRef(true);
  const fileInput = useRef<HTMLInputElement>(null);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const running = agent.status === "running" || agent.status === "error";

  const loadSessions = useCallback(() => {
    api.chatSessions(agent.id).then(setSessions).catch(() => {});
  }, [agent.id]);

  // History + live connection for the current session.
  useEffect(() => {
    if (!agent.chat_enabled || !running) return;
    saveSession(agent.id, sessionId);
    let cancelled = false;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;
    setMessages([]);
    setTyping(false);
    setWorking(false);
    stick.current = true;
    api
      .chatHistory(agent.id, sessionId)
      .then((h) => !cancelled && setMessages(h))
      .catch((e) => !cancelled && setError(e.message));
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
            if (p.connected) {
              attempt = 0;
              setWorking(Boolean(p.working));
            }
            break;
          case "turn":
            setWorking(Boolean(p.working));
            break;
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
        attempt += 1;
        retry = setTimeout(connect, Math.min(1000 * 2 ** Math.min(attempt, 4), 15000));
      };
    };
    connect();
    const onVisible = () => {
      sendVisibility();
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
  }, [messages, typing, focusId]);

  function addFiles(files: FileList | File[]) {
    for (let file of Array.from(files)) {
      // Pasted screenshots are all called "image.png"; give them a useful name.
      if (/^image\.(png|jpe?g|gif|webp)$/i.test(file.name)) {
        const stamp = new Date().toISOString().slice(0, 19).replace(/[:T]/g, "-");
        file = new File([file], `pasted-${stamp}.${file.name.split(".").pop()}`, { type: file.type });
      }
      const key = `${file.name}-${file.size}-${Math.random()}`;
      if (file.size > MAX_UPLOAD) {
        setPending((p) => [...p, { key, file, status: "error", error: "Larger than 25 MB" }]);
        continue;
      }
      const preview = IMAGE_TYPES.includes(file.type) ? URL.createObjectURL(file) : undefined;
      setPending((p) => [...p, { key, file, status: "uploading", preview }]);
      api
        .uploadFile(agent.id, file)
        .then((result) => setPending((p) => p.map((x) => (x.key === key ? { ...x, status: "done", result } : x))))
        .catch((e) => setPending((p) => p.map((x) => (x.key === key ? { ...x, status: "error", error: e.message } : x))));
    }
  }

  // While the agent works: only the dots. Its thinking and tool steps are folded
  // into a collapsed "Show steps" above the answer once the turn is done.
  const { items, awaiting } = useMemo(() => groupTurns(messages, typing, working), [messages, typing, working]);

  const uploading = pending.some((p) => p.status === "uploading");
  const ready = pending.filter((p) => p.status === "done");
  const canSend = connected && !uploading && (text.trim().length > 0 || ready.length > 0);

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
      setError("Microphone access was denied. Allow it in the browser's site settings to send voice messages.");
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
      if (Date.now() - started < 700) return setError("Hold on a little longer: that recording was too short.");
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
    const id = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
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
      if (!wsRef.current || wsRef.current.readyState !== WebSocket.OPEN) throw new Error("Not connected to the agent. Try again in a moment.");
      wsRef.current.send(JSON.stringify({ type: "message.send", id, payload: { content: transcript, voice: attachment } }));
      setTimeout(loadSessions, 700);
    } catch (e) {
      setMessages((list) => list.filter((m) => m.message_id !== id));
      setFailedVoice({ blob, error: (e as Error).message });
    }
  }

  function send() {
    if (!canSend || !wsRef.current) return;
    const id = crypto.randomUUID ? crypto.randomUUID() : `${Date.now()}-${Math.random()}`;
    const files = ready.map((p) => p.result!);
    setMessages((list) => [
      ...list,
      {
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
        })),
      },
    ]);
    wsRef.current.send(JSON.stringify({ type: "message.send", id, payload: { content: text, files } }));
    setText("");
    setPending((p) => p.filter((x) => x.status !== "done"));
    stick.current = true;
    // Keep the keyboard open and shrink the box back to one line.
    const ta = textareaRef.current;
    if (ta) {
      ta.style.height = "";
      ta.focus({ preventScroll: true });
    }
    // A new conversation gets its title from the first message.
    setTimeout(loadSessions, 700);
  }

  if (!agent.chat_enabled && !onEnable) {
    return (
      <div className="card empty">
        <p className="muted">Chat isn't available for {agent.name} yet. Please check back later.</p>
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
        <p className="muted">The agent is {agent.status}. Start it to chat.</p>
      </div>
    );
  }

  const firstUser = messages.find((m) => m.role === "user" && m.content.trim())?.content.trim().split("\n")[0].slice(0, 60);
  const sessionOptions = sessions.some((s) => s.session_id === sessionId)
    ? sessions
    : [{ session_id: sessionId, title: firstUser || "New conversation", updated_at: "", messages: messages.length }, ...sessions];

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
        <button className="btn sm chat-title" onClick={() => setPanel((v) => !v)} aria-expanded={panel} title="Conversations: switch, search, rename, delete">
          <span aria-hidden>☰</span>
          <span className="chat-title-text">{sessionTitle(sessionOptions.find((s) => s.session_id === sessionId))}</span>
        </button>
        <button className="btn sm" onClick={() => setSessionId(newSessionId())} title="Start a new conversation (the agent starts without this conversation's context)">
          + New<span className="hide-phone">&nbsp;chat</span>
        </button>
        <span className={`small conn ${connected ? "ok" : "muted"}`} title={reason || "Connected"}>
          {connected ? "●" : "○"}
          <span className="hide-phone"> {connected ? "Connected" : reason || "Connecting…"}</span>
        </span>
        <NotifyButton />
      </div>
      {panel && (
        <SessionsPanel
          agentId={agent.id}
          top={headRef.current?.offsetHeight ?? 49}
          sessions={sessionOptions}
          current={sessionId}
          onClose={() => setPanel(false)}
          onOpen={(sid, mid) => {
            setPanel(false);
            if (mid) setFocusId(mid);
            if (sid !== sessionId) setSessionId(sid);
          }}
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

      <div
        className="chat-list"
        ref={listRef}
        onScroll={(e) => {
          const el = e.currentTarget;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 60;
        }}
      >
        {messages.length === 0 && (
          <div className="chat-empty muted">
            Say hello to <strong>{agent.name}</strong>. You can attach files with 📎, by dragging them here, or by pasting
            an image.
          </div>
        )}
        {items.map((it) =>
          it.type === "steps" ? <Steps key={it.key} steps={it.steps} /> : <Message key={it.m.message_id} m={it.m} />,
        )}
        {(typing || awaiting) && (
          <div className="msg agent">
            <div className="bubble typing-dots">
              <span />
              <span />
              <span />
            </div>
          </div>
        )}
      </div>

      {pending.length > 0 && (
        <div className="chips">
          {pending.map((p) => (
            <span key={p.key} className={`chip ${p.status}`}>
              {p.preview && <img src={p.preview} alt="" />}
              <span className="chip-name">{p.file.name}</span>
              <span className="muted small">
                {p.status === "uploading" ? "uploading…" : p.status === "error" ? p.error : fmtBytes(p.file.size)}
              </span>
              <button className="chip-x" onClick={() => setPending((list) => list.filter((x) => x.key !== p.key))} aria-label="Remove">
                ×
              </button>
            </span>
          ))}
        </div>
      )}

      {failedVoice && (
        <div className="voice-failed">
          <span>🎤 Voice message not sent: {failedVoice.error}</span>
          <button className="btn sm" onClick={() => sendVoice(failedVoice.blob)} disabled={!connected}>
            Try again
          </button>
          <button className="btn sm ghost" onClick={() => setFailedVoice(null)}>
            Discard
          </button>
        </div>
      )}
      {recStart !== null ? (
        <div className="composer recording">
          <button className="btn" onClick={() => stopRecording(false)} title="Cancel" aria-label="Cancel recording">
            ✕
          </button>
          <span className="rec-indicator" aria-live="polite">
            <span className="rec-dot" /> Recording… {fmtDuration(now - recStart)}
            <span className="muted small"> / {fmtDuration(MAX_RECORDING_MS)}</span>
          </span>
          <button className="btn primary" onClick={() => stopRecording(true)} disabled={!connected}>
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
        <button
          className="btn attach"
          onClick={() => fileInput.current?.click()}
          onPointerDown={(e) => e.preventDefault()}
          title="Attach files"
          aria-label="Attach files"
        >
          📎
        </button>
        <textarea
          ref={textareaRef}
          value={text}
          dir="auto"
          rows={1}
          placeholder={connected ? `Message ${agent.name}…` : "Connecting to the agent…"}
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
        {voiceOn && !text.trim() && ready.length === 0 && !uploading ? (
          <button className="btn primary mic" onClick={startRecording} disabled={!connected} title="Record a voice message" aria-label="Record a voice message">
            🎤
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
            {uploading ? "…" : "Send"}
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
  const awaiting = Boolean(u) && !answered && (recent || serverWorking);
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

function Steps({ steps }: { steps: ChatMessage[] }) {
  const tools = steps.filter((s) => s.kind === "tool_calls").length;
  const label = [steps.some((s) => s.kind === "thought") && "thinking", tools && `${tools} tool call${tools > 1 ? "s" : ""}`]
    .filter(Boolean)
    .join(" · ");
  return (
    <div className="msg agent">
      <details className="msg-meta steps">
        <summary>Show steps ({label})</summary>
        {steps.map((s) => (
          <div key={s.message_id} className={`step step-${s.kind}`}>
            <div className="step-label">{s.kind === "thought" ? "Thinking" : "Tools"}</div>
            <div className="small pre-wrap" dir="auto">
              {s.content || "—"}
            </div>
          </div>
        ))}
      </details>
    </div>
  );
}

function Message({ m }: { m: ChatMessage }) {
  const html = useMemo(() => (m.role === "agent" && m.content ? renderMarkdown(m.content) : ""), [m.role, m.content]);
  if (m.role === "system") return <div className="msg-system">{m.content}</div>;
  if (m.kind === "thought" || m.kind === "tool_calls") {
    return (
      <div className="msg agent">
        <details className="msg-meta">
          <summary>{m.kind === "thought" ? "Thinking" : "Used tools"}</summary>
          <div className="small pre-wrap">{m.content}</div>
        </details>
      </div>
    );
  }
  const placeholder = m.role === "agent" && (m.content === "…" || m.content === "") && !m.attachments?.length;
  // A voice message: the player first, its transcription under it.
  const voice = (m.attachments ?? []).filter(isAudio);
  const others = (m.attachments ?? []).filter((a) => !isAudio(a));
  return (
    <div className={`msg ${m.role} ${m.pending ? "pending" : ""}`} data-mid={m.message_id}>
      <div className="bubble">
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
        {m.pending && voice.length > 0 && !m.content ? (
          <span>Transcribing…</span>
        ) : (
          <span title={m.created_at ? new Date(m.created_at).toLocaleString() : undefined}>{msgTime(m.created_at)}</span>
        )}
        {m.content.trim() && !placeholder && !m.pending && <CopyButton text={m.content} className="msg-copy" label="Copy message" />}
      </div>
    </div>
  );
}

function CopyButton({ text, className, label }: { text: string; className: string; label: string }) {
  const [done, setDone] = useState<boolean | null>(null);
  return (
    <button
      type="button"
      className={className}
      title={label}
      aria-label={label}
      onClick={async () => {
        setDone(await copyText(text));
        setTimeout(() => setDone(null), 1500);
      }}
    >
      {done === null ? "⧉ Copy" : done ? "✓ Copied" : "Couldn't copy"}
    </button>
  );
}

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
      btn.textContent = "Copy";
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
        const btn = (e.target as HTMLElement).closest(".copy-code");
        if (!btn) return;
        const code = btn.parentElement?.querySelector("pre")?.innerText ?? "";
        btn.textContent = (await copyText(code)) ? "Copied" : "Couldn't copy";
        setTimeout(() => (btn.textContent = "Copy"), 1500);
      }}
    />
  );
}

const sessionTitle = (s?: ChatSession) =>
  s?.title || (s?.messages ? `Conversation (${s.messages} messages)` : "New conversation");

function when(iso: string): string {
  if (!iso) return "";
  const d = new Date(iso);
  const days = Math.floor((Date.now() - d.getTime()) / 86_400_000);
  if (days < 1 && d.getDate() === new Date().getDate()) return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (days < 7) return d.toLocaleDateString([], { weekday: "short" });
  return d.toLocaleDateString([], { day: "numeric", month: "short" });
}

function SessionsPanel({
  agentId,
  top,
  sessions,
  current,
  onClose,
  onOpen,
  onChanged,
  onDeleted,
}: {
  agentId: string;
  top: number;
  sessions: ChatSession[];
  current: string;
  onClose: () => void;
  onOpen: (sessionId: string, messageId?: string) => void;
  onChanged: () => void;
  onDeleted: (sessionId: string) => void;
}) {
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
        .catch((e) => !stale && setError(e.message));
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
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function remove(s: ChatSession) {
    if (!confirm(`Delete "${sessionTitle(s)}"? Its messages and the files the agent sent in it are removed. This can't be undone.`)) return;
    setBusy(true);
    setError(null);
    try {
      await api.deleteChat(agentId, s.session_id);
      onDeleted(s.session_id);
    } catch (e) {
      setError((e as Error).message);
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
    <div className="sessions-panel" role="dialog" aria-label="Conversations" style={{ top }}>
      <div className="sessions-search">
        <input type="search" placeholder="Search all conversations…" value={q} onChange={(e) => setQ(e.target.value)} autoFocus={matchMedia("(pointer: fine)").matches} />
        <button className="btn sm ghost" onClick={onClose} aria-label="Close">
          ✕
        </button>
      </div>
      <ErrorBox error={error} />
      <div className="sessions-list">
        {hits !== null ? (
          hits.length === 0 ? (
            <p className="muted small pad">No messages match “{q.trim()}”.</p>
          ) : (
            hits.map((h) => (
              <button key={h.message_id} className="session-row hit" onClick={() => onOpen(h.session_id, h.message_id)}>
                <span className="session-name">{h.title || "Conversation"}</span>
                <span className="muted small">{when(h.created_at)}</span>
                <span className="hit-snippet small">
                  <b>{h.role === "user" ? "You: " : ""}</b>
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
                <input value={name} maxLength={120} onChange={(e) => setName(e.target.value)} autoFocus placeholder="Conversation name" />
                <button className="btn sm primary" disabled={busy}>
                  Save
                </button>
                <button type="button" className="btn sm ghost" onClick={() => setEditing(null)}>
                  Cancel
                </button>
              </form>
            ) : (
              <div key={s.session_id} className={`session-row ${s.session_id === current ? "active" : ""}`}>
                <button className="session-open" onClick={() => onOpen(s.session_id)}>
                  <span className="session-name">{sessionTitle(s)}</span>
                  <span className="muted small">{when(s.updated_at)}</span>
                </button>
                {s.messages > 0 && (
                  <span className="session-actions">
                    <button
                      className="btn sm ghost"
                      title="Rename"
                      aria-label="Rename"
                      onClick={() => {
                        setEditing(s.session_id);
                        setName(s.renamed ? s.title : "");
                      }}
                    >
                      ✎
                    </button>
                    <button className="btn sm ghost" title="Delete" aria-label="Delete" disabled={busy} onClick={() => remove(s)}>
                      🗑
                    </button>
                  </span>
                )}
              </div>
            ),
          )
        )}
      </div>
    </div>
  );
}

const PUSH_LABEL: Record<PushState, string> = {
  unsupported: "This browser can't show notifications",
  "needs-install": "On iPhone/iPad, add this site to your Home Screen first (Share → Add to Home Screen), then turn notifications on from there",
  denied: "Notifications are blocked for this site. Allow them in the browser's site settings",
  off: "Notify me on this device when the agent answers",
  on: "Notifications are on for this device. Tap to turn off",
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
              setMsg("Notifications are off for this device.");
            } else {
              const next = await enablePush();
              setState(next);
              if (next === "on") {
                await api.pushTest();
                setMsg("Done. You'll get a notification when the agent answers and this chat isn't open.");
              } else setMsg(PUSH_LABEL[next]);
            }
          } catch (e) {
            setMsg((e as Error).message);
          } finally {
            setBusy(false);
          }
        }}
      >
        {state === "on" ? "🔔" : "🔕"}
      </button>
      {msg && (
        <div className="popover right" role="status" onClick={() => setMsg(null)}>
          {msg}
        </div>
      )}
    </span>
  );
}

const isAudio = (a: ChatAttachment) => a.type === "audio" || (a.content_type ?? "").startsWith("audio/");

function Attachment({ a }: { a: ChatAttachment }) {
  if (a.error || !a.url) return <span className="file-chip muted">⚠ {a.filename}: {a.error ?? "unavailable"}</span>;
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
      <a href={url} target="_blank" rel="noreferrer" className="img-attachment">
        <img src={src} alt={a.filename} loading="lazy" />
      </a>
    );
  }
  return (
    <a className="file-chip" href={url} download={a.filename}>
      📄 {a.filename}
      {a.size ? <span className="muted small"> · {fmtBytes(a.size)}</span> : null}
    </a>
  );
}
