import DOMPurify from "dompurify";
import { marked } from "marked";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Agent, BASE, ChatAttachment, ChatMessage, ChatSession, Uploaded, api, fmtBytes } from "../api";
import { ErrorBox } from "../components";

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

const randomId = () => Math.random().toString(36).slice(2, 10);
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
    const saved = loadSession(agent.id);
    return saved && (saved === defaultSession || saved.startsWith(sessionPrefix)) ? saved : defaultSession;
  });
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [connected, setConnected] = useState(false);
  const [reason, setReason] = useState("");
  const [typing, setTyping] = useState(false);
  const [text, setText] = useState("");
  const [pending, setPending] = useState<Pending[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [enabling, setEnabling] = useState(false);
  const [dragging, setDragging] = useState(false);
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
    stick.current = true;
    api
      .chatHistory(agent.id, sessionId)
      .then((h) => !cancelled && setMessages(h))
      .catch((e) => !cancelled && setError(e.message));
    loadSessions();

    // Merge only the fields a protocol message actually carries (an update has no
    // attachments and usually no kind; it must not erase them).
    const upsert = (m: Partial<ChatMessage> & { message_id: string }) =>
      setMessages((list) => {
        const fields = Object.fromEntries(Object.entries(m).filter(([, v]) => v !== undefined)) as Partial<ChatMessage>;
        const i = list.findIndex((x) => x.message_id === m.message_id);
        if (i === -1) return [...list, { role: "agent", kind: "", content: "", attachments: [], ...fields } as ChatMessage];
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
            if (p.connected) attempt = 0;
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
    if (stick.current && listRef.current) listRef.current.scrollTop = listRef.current.scrollHeight;
  }, [messages, typing]);

  function addFiles(files: FileList | File[]) {
    for (const file of Array.from(files)) {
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
  const { items, awaiting } = useMemo(() => groupTurns(messages, typing), [messages, typing]);

  const uploading = pending.some((p) => p.status === "uploading");
  const ready = pending.filter((p) => p.status === "done");
  const canSend = connected && !uploading && (text.trim().length > 0 || ready.length > 0);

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
      onDragOver={(e) => {
        e.preventDefault();
        setDragging(true);
      }}
      onDragLeave={() => setDragging(false)}
      onDrop={(e) => {
        e.preventDefault();
        setDragging(false);
        if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
      }}
    >
      <div className="chat-head">
        <select value={sessionId} onChange={(e) => setSessionId(e.target.value)} className="chat-sessions" aria-label="Conversation">
          {sessionOptions.map((s) => (
            <option key={s.session_id} value={s.session_id}>
              {s.title || (s.messages ? `Conversation (${s.messages} messages)` : "New conversation")}
            </option>
          ))}
        </select>
        <button className="btn sm" onClick={() => setSessionId(newSessionId())} title="Start a new conversation (the agent starts without this conversation's context)">
          + New chat
        </button>
        <span className={`small ${connected ? "ok" : "muted"}`} title={reason}>
          {connected ? "● Connected" : `○ ${reason || "Connecting…"}`}
        </span>
      </div>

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
            const files = Array.from(e.clipboardData.files);
            if (files.length) {
              e.preventDefault();
              addFiles(files);
            }
          }}
        />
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
      </div>
      <ErrorBox error={error} />
    </div>
  );
}

type Item = { type: "msg"; m: ChatMessage } | { type: "steps"; key: string; steps: ChatMessage[] };
const isStep = (m: ChatMessage) => m.role === "agent" && (m.kind === "thought" || m.kind === "tool_calls");
const isPlaceholder = (m: ChatMessage) =>
  m.role === "agent" && (m.kind === "placeholder" || ((m.content === "…" || m.content === "") && !m.attachments?.length));
const AWAIT_LIMIT_MS = 10 * 60 * 1000; // stop showing dots for a reply that never came

function groupTurns(messages: ChatMessage[], typing: boolean): { items: Item[]; awaiting: boolean } {
  const lastUser = messages.map((m) => m.role).lastIndexOf("user");
  const after = lastUser === -1 ? [] : messages.slice(lastUser + 1);
  const answered = after.some((m) => m.role !== "user" && !isStep(m) && !isPlaceholder(m));
  const u = lastUser === -1 ? null : messages[lastUser];
  const recent = u ? u.pending || !u.created_at || Date.now() - new Date(u.created_at).getTime() < AWAIT_LIMIT_MS : false;
  const awaiting = Boolean(u) && !answered && recent;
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
            <div className="small pre-wrap">{s.content || "—"}</div>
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
  return (
    <div className={`msg ${m.role} ${m.pending ? "pending" : ""}`}>
      <div className="bubble">
        {placeholder ? (
          <span className="typing-dots">
            <span />
            <span />
            <span />
          </span>
        ) : m.role === "agent" ? (
          <div className="md" dangerouslySetInnerHTML={{ __html: html }} />
        ) : (
          m.content && <div className="pre-wrap">{m.content}</div>
        )}
        {m.attachments?.length > 0 && (
          <div className="attachments">
            {m.attachments.map((a, i) => (
              <Attachment key={i} a={a} />
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function Attachment({ a }: { a: ChatAttachment }) {
  if (a.error || !a.url) return <span className="file-chip muted">⚠ {a.filename}: {a.error ?? "unavailable"}</span>;
  const url = absUrl(a.url);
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
