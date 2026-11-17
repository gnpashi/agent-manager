import { useEffect, useMemo, useRef, useState } from "react";
import { Agent, AssistantView, api } from "../api";
import { ErrorBox } from "../components";
import { Icon } from "../icons";
import { renderMarkdown } from "./Chat";

const EXAMPLES = [
  "Which agents are down or have errors?",
  "Who used the most messages this week?",
  "Create an invite link for 10 people, valid for a week, copying bot-one, with Python",
  "Approve all pending users",
];

// The manager assistant: ask about agents, users and invites in plain words.
// Changes wait for Confirm; it can't delete and has no internet.
export default function AssistantPage() {
  const [view, setView] = useState<AssistantView | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [pick, setPick] = useState("");
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    api
      .assistant()
      .then((v) => {
        setView(v);
        setPick(v.config.agent_id ?? "");
      })
      .catch((e) => setError(e.message));
    api.agents().then(setAgents).catch(() => {});
  }, []);
  useEffect(() => {
    listRef.current?.scrollTo({ top: listRef.current.scrollHeight });
  }, [view, busy]);

  async function run(kind: string, fn: () => Promise<AssistantView>) {
    setBusy(kind);
    setError(null);
    try {
      setView(await fn());
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function send(t = text) {
    if (!t.trim() || busy) return;
    setText("");
    // Show the question right away while the assistant works.
    setView((v) => (v ? { ...v, messages: [...v.messages, { id: -1, role: "user", content: t, action: null, created_at: null }] } : v));
    await run("send", () => api.assistantSend(t));
  }

  const pending = useMemo(() => view?.messages.some((m) => m.action?.status === "pending"), [view]);
  if (!view) return error ? <ErrorBox error={error} /> : <p className="muted">Loading…</p>;
  const configured = Boolean(view.config.agent_id);

  return (
    <>
      <div className="page-head">
        <div className="row between wrap">
          <h1>Assistant</h1>
          {view.messages.length > 0 && (
            <button className="btn sm" disabled={busy !== null} onClick={() => run("reset", api.assistantReset)}>
              New conversation
            </button>
          )}
        </div>
        <p className="muted">
          Ask about your agents, users and invite links, or ask for changes. Every change waits for your Confirm. It can't
          delete anything, has no internet, and like you it sees only technical information, not conversations.
        </p>
      </div>

      <div className="card form assistant-config">
        <div className="row gap wrap">
          <label className="small muted" htmlFor="assistant-model">
            Uses the model and API key of
          </label>
          <select id="assistant-model" value={pick} onChange={(e) => setPick(e.target.value)} style={{ flex: 1, minWidth: 180 }}>
            <option value="">Choose an agent…</option>
            {agents.map((a) => (
              <option key={a.id} value={a.id}>
                {a.name} ({a.provider}/{a.model})
              </option>
            ))}
          </select>
          <button
            className="btn"
            disabled={!pick || pick === view.config.agent_id || busy !== null}
            onClick={async () => {
              try {
                const config = await api.assistantConfig(pick);
                setView((v) => (v ? { ...v, config } : v));
              } catch (e) {
                setError((e as Error).message);
              }
            }}
          >
            Save
          </button>
        </div>
        <p className="small muted" style={{ margin: 0 }}>
          A model that's good at using tools works best (e.g. deepseek-chat, GPT, Claude, Gemini).
        </p>
      </div>

      <div className="card assistant">
        <div className="assistant-list" ref={listRef}>
          {view.messages.length === 0 && (
            <div className="assistant-empty">
              <p className="muted">For example:</p>
              {EXAMPLES.map((e) => (
                <button key={e} className="starter" disabled={!configured || busy !== null} onClick={() => send(e)}>
                  {e}
                </button>
              ))}
            </div>
          )}
          {view.messages.map((m, i) => (
            <div key={`${m.id}-${i}`} className={`msg ${m.role}`}>
              <div className="bubble">
                {m.role === "assistant" ? (
                  m.content && <div className="md" dir="auto" dangerouslySetInnerHTML={{ __html: renderMarkdown(m.content) }} />
                ) : (
                  <div className="pre-wrap" dir="auto">
                    {m.content}
                  </div>
                )}
                {m.action && (
                  <div className={`action-card action-${m.action.status}`}>
                    <div className="action-summary">{m.action.summary}</div>
                    {m.action.status === "pending" ? (
                      <div className="row gap">
                        <button
                          className="btn sm primary"
                          disabled={busy !== null}
                          onClick={() => run("confirm", () => api.assistantConfirm(m.action!.id, true))}
                        >
                          <Icon name="check" size={14} /> {busy === "confirm" ? "Doing it…" : "Confirm"}
                        </button>
                        <button
                          className="btn sm"
                          disabled={busy !== null}
                          onClick={() => run("cancel", () => api.assistantConfirm(m.action!.id, false))}
                        >
                          Cancel
                        </button>
                      </div>
                    ) : (
                      <div className="small muted">
                        {m.action.status === "done" ? "✓ Done" : m.action.status === "declined" ? "Cancelled" : "Failed"}
                        {m.action.result && m.action.status !== "declined" ? `: ${m.action.result}` : ""}
                      </div>
                    )}
                  </div>
                )}
              </div>
            </div>
          ))}
          {busy === "send" || busy === "confirm" || busy === "cancel" ? (
            <div className="msg agent working">
              <div className="typing-dots">
                <span />
                <span />
                <span />
              </div>
            </div>
          ) : null}
        </div>
        <ErrorBox error={error} />
        <div className="composer">
          <textarea
            rows={1}
            value={text}
            dir="auto"
            disabled={!configured}
            placeholder={!configured ? "Choose the assistant's model above first" : pending ? "Or write something else…" : "Ask the assistant…"}
            onChange={(e) => setText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing && window.matchMedia("(pointer: fine)").matches) {
                e.preventDefault();
                send();
              }
            }}
          />
          <button className="btn primary" onClick={() => send()} disabled={!configured || !text.trim() || busy !== null}>
            Send
          </button>
        </div>
      </div>
    </>
  );
}
