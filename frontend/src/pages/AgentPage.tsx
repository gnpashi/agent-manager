import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Agent, AgentEvent, BASE, Balance, Meta, PersonaFile, Stats, Versions, api, fmtBytes, fmtTime } from "../api";
import { ConfirmDelete, ErrorBox, Field, StatusBadge } from "../components";
import Chat from "./Chat";
import Files from "./Files";
import Site from "./Site";
import { Errors, checkAllowFrom, checkName, checkToken, clean, focusFirstError, normalizeName, required } from "../validate";
import { Icon } from "../icons";

export default function AgentPage() {
  const { id = "" } = useParams();
  const nav = useNavigate();
  const [agent, setAgent] = useState<Agent | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  type Tab = "chat" | "site" | "files" | "logs" | "persona" | "settings" | "events";
  const [chosenTab, setTab] = useState<Tab | null>(null);
  const [deleting, setDeleting] = useState(false);
  const [versions, setVersions] = useState<Versions | null>(null);
  const [upgradeTo, setUpgradeTo] = useState<string | null>(null);
  const [duplicating, setDuplicating] = useState(false);
  const [balance, setBalance] = useState<Balance | null>(null);
  const [balanceBusy, setBalanceBusy] = useState(false);
  const isOpenRouter = agent ? agent.provider === "openrouter" || agent.api_base.includes("openrouter.ai") : false;

  useEffect(() => {
    if (!isOpenRouter) {
      setBalance(null);
      return;
    }
    const loadBalance = () => api.balance(id).then(setBalance).catch(() => {});
    loadBalance();
    const t = setInterval(loadBalance, 60_000);
    return () => clearInterval(t);
    // Re-fetch when the status changes, e.g. a new agent that just finished starting.
  }, [id, isOpenRouter, agent?.status]);

  async function refreshBalance() {
    setBalanceBusy(true);
    try {
      setBalance(await api.balance(id, true));
    } catch {
      /* shown on next poll */
    } finally {
      setBalanceBusy(false);
    }
  }

  useEffect(() => {
    api.versions().then(setVersions).catch(() => {});
  }, []);

  const load = useCallback(async () => {
    try {
      const a = await api.agent(id);
      setAgent(a);
      api.stats(id).then(setStats).catch(() => {});
      api.events(id).then(setEvents).catch(() => {});
    } catch (e) {
      setError((e as Error).message);
    }
  }, [id]);

  useEffect(() => {
    load();
    const t = setInterval(load, 4000);
    return () => clearInterval(t);
  }, [load]);

  async function power(action: "start" | "stop" | "restart") {
    setBusy(true);
    setError(null);
    try {
      setAgent(await api.power(id, action));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
      load();
    }
  }

  if (!agent) {
    return (
      <>
        <ErrorBox error={error} />
        {!error && <p className="muted">Loading…</p>}
      </>
    );
  }

  const transitional = ["creating", "starting", "deleting"].includes(agent.status);
  // Chat is the default view; until the user picks a tab.
  const tab: Tab = chosenTab ?? "chat";
  const s = stats?.stats;
  // Offer the newest known image that differs from what the agent runs.
  const candidate = [versions?.latest?.image, versions?.default_image].find((i) => i && i !== agent.image) ?? null;
  const tagOf = (img: string) => img.split(":").pop() ?? img;

  return (
    <>
      <div className="page-head">
        <Link to="/" className="muted small">
          <Icon name="back" size={14} /> Agents
        </Link>
        <div className="row between wrap">
          <div className="row gap">
            <h1>{agent.name}</h1>
            <StatusBadge status={agent.status} />
          </div>
          <div className="row gap-sm actions">
            {agent.status === "stopped" ? (
              <button className="btn" disabled={busy || transitional} onClick={() => power("start")}>
                Start
              </button>
            ) : (
              <button className="btn" disabled={busy || transitional} onClick={() => power("stop")}>
                Stop
              </button>
            )}
            <button className="btn" disabled={busy || transitional} onClick={() => power("restart")}>
              Restart
            </button>
            <button className="btn" disabled={busy || agent.status === "creating"} onClick={() => setDuplicating(true)}>
              Duplicate…
            </button>
            <button className="btn" disabled={busy || transitional} onClick={() => setUpgradeTo(candidate ?? agent.image)}>
              Upgrade…
            </button>
            <a className={`btn ${transitional ? "disabled" : ""}`} href={`${BASE}/api/agents/${agent.id}/export`}>
              Download data
            </a>
            <button className="btn danger-ghost" disabled={agent.status === "creating"} onClick={() => setDeleting(true)}>
              Delete
            </button>
          </div>
        </div>
        {agent.description && <p className="muted">{agent.description}</p>}
      </div>

      <ErrorBox error={error} />
      {agent.status_detail && <pre className="alert pre">{agent.status_detail}</pre>}
      {transitional && <div className="info">This agent is {agent.status}. This page refreshes automatically.</div>}
      {isOpenRouter && balance?.error && balance.remaining == null && (
        <div className="info">OpenRouter balance: {balance.error}</div>
      )}
      {candidate && !transitional && (
        <div className="update-banner">
          <span>
            PicoClaw <strong className="mono">{tagOf(candidate)}</strong> is available (this agent runs{" "}
            <span className="mono">{tagOf(agent.image)}</span>).
            {versions?.latest?.url && candidate === versions.latest.image && (
              <>
                {" "}
                <a href={versions.latest.url} target="_blank" rel="noreferrer">
                  Release notes
                </a>
              </>
            )}
          </span>
          <button className="btn primary sm" onClick={() => setUpgradeTo(candidate)}>
            Upgrade
          </button>
        </div>
      )}

      <div className="stats">
        <Stat
          label="Telegram bot"
          value={agent.telegram_bot_username ? `@${agent.telegram_bot_username}` : agent.telegram_enabled ? "connected" : "web chat only"}
        />
        <Stat label="Model" value={`${agent.provider}/${agent.model}`} mono />
        <Stat label="Memory" value={s ? `${fmtBytes(s.memory_bytes)} / ${fmtBytes(s.memory_limit_bytes)}` : agent.mem_limit} />
        <Stat label="CPU" value={s ? `${s.cpu_percent.toFixed(1)}%` : `${agent.cpus} cores max`} />
        <Stat label="PicoClaw" value={tagOf(agent.image)} mono />
        {isOpenRouter && (
          <div className="stat card" title={balance?.error || (balance?.source ? `Limited by ${balance.source}` : "")}>
            <div className="row between">
              <span className="muted small">OpenRouter</span>
              <button className="link small" disabled={balanceBusy} title="Refresh now" onClick={refreshBalance}>
                {balanceBusy ? "…" : <Icon name="refresh" size={14} />}
              </button>
            </div>
            <div className={`stat-value ${balance?.remaining != null && balance.remaining < 1 ? "error-text" : ""}`}>
              {balance?.remaining != null ? `$${balance.remaining.toFixed(2)} left` : balance ? "unavailable" : "…"}
            </div>
          </div>
        )}
        <Stat label="Restarts" value={String(stats?.container?.restart_count ?? 0)} />
        <Stat label="Started" value={stats?.container?.started_at && agent.status === "running" ? fmtTime(stats.container.started_at) : "—"} />
      </div>

      <div className="tabs">
        {(["chat", "site", "files", "logs", "persona", "settings", "events"] as const).map((t) => (
          <button key={t} className={`tab ${tab === t ? "active" : ""}`} onClick={() => setTab(t)}>
            {t[0].toUpperCase() + t.slice(1)}
          </button>
        ))}
      </div>

      {tab === "chat" && <Chat agent={agent} onEnable={(a) => setAgent(a)} />}
      {tab === "site" && <Site agent={agent} onAskAgent={() => setTab("chat")} onAgent={(a) => setAgent(a)} />}
      {tab === "files" && <Files agent={agent} />}
      {tab === "logs" && <Logs agentId={agent.id} running={agent.status === "running" || agent.status === "error"} />}
      {tab === "persona" && <Persona agentId={agent.id} disabled={transitional} />}
      {tab === "settings" && <Settings agent={agent} onSaved={(a) => setAgent(a)} />}
      {tab === "events" && (
        <div className="card table-card">
          <table className="table">
            <thead>
              <tr>
                <th>Time</th>
                <th>Action</th>
                <th>Details</th>
              </tr>
            </thead>
            <tbody>
              {events.map((e) => (
                <tr key={e.id}>
                  <td className="small nowrap">{fmtTime(e.created_at)}</td>
                  <td>{e.action}</td>
                  <td className="small muted pre-wrap">{e.details}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {duplicating && (
        <DuplicateDialog
          agent={agent}
          onCancel={() => setDuplicating(false)}
          onDone={(a) => {
            setDuplicating(false);
            nav(`/agents/${a.id}`);
          }}
        />
      )}
      {upgradeTo !== null && (
        <UpgradeDialog
          agent={agent}
          initial={upgradeTo}
          onCancel={() => setUpgradeTo(null)}
          onDone={(a) => {
            setAgent(a);
            setUpgradeTo(null);
            load();
          }}
        />
      )}
      {deleting && (
        <ConfirmDelete
          agent={agent}
          onCancel={() => setDeleting(false)}
          onConfirm={async () => {
            await api.remove(agent.id);
            nav("/");
          }}
        />
      )}
    </>
  );
}

function DuplicateDialog({
  agent,
  onCancel,
  onDone,
}: {
  agent: Agent;
  onCancel: () => void;
  onDone: (a: Agent) => void;
}) {
  const [name, setName] = useState(`${agent.name}-2`.slice(0, 32));
  const [token, setToken] = useState("");
  const [apiKey, setApiKey] = useState("");
  const [copyPersona, setCopyPersona] = useState(true);
  const [copyMemory, setCopyMemory] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [errors, setErrors] = useState<Errors>({});
  return (
    <div className="modal-backdrop" onClick={busy ? undefined : onCancel}>
      <form
        className="modal"
        onClick={(e) => e.stopPropagation()}
        role="dialog"
        aria-modal="true"
        noValidate
        onSubmit={async (e) => {
          e.preventDefault();
          const errs = clean({ name: checkName(name), token: checkToken(token, false) });
          setErrors(errs);
          if (Object.keys(errs).length) {
            focusFirstError();
            return;
          }
          setBusy(true);
          setError(null);
          try {
            onDone(
              await api.duplicate(agent.id, {
                name: name.trim().toLowerCase(),
                telegram_token: token.trim(),
                api_key: apiKey.trim(),
                copy_persona: copyPersona,
                copy_memory: copyMemory,
              }),
            );
          } catch (err) {
            setError((err as Error).message);
            setBusy(false);
          }
        }}
      >
        <h2>Duplicate {agent.name}</h2>
        <p className="small muted">
          Copies the model, API key, allowed users and resources. To use Telegram, the copy needs its own bot (create one
          with <span className="mono">@BotFather</span>).
        </p>
        <Field label="New agent name" error={errors.name}>
          <input value={name} onChange={(e) => setName(normalizeName(e.target.value))} autoCapitalize="none" autoCorrect="off" />
        </Field>
        <Field label="Telegram bot token (optional)" hint="Leave empty for a web-chat-only copy." error={errors.token}>
          <input type="password" value={token} onChange={(e) => setToken(e.target.value)} className="mono" autoComplete="off" placeholder="123456789:AA…" />
        </Field>
        <Field label="API key (optional)" hint={`Leave empty to reuse ${agent.api_key_masked || "the same key"}.`}>
          <input type="password" value={apiKey} onChange={(e) => setApiKey(e.target.value)} className="mono" autoComplete="off" />
        </Field>
        <label className="check">
          <input type="checkbox" checked={copyPersona} onChange={(e) => setCopyPersona(e.target.checked)} />
          <span>Copy persona (AGENT.md, SOUL.md, USER.md, HEARTBEAT.md)</span>
        </label>
        <label className="check">
          <input type="checkbox" checked={copyMemory} onChange={(e) => setCopyMemory(e.target.checked)} />
          <span>Copy memory (MEMORY.md)</span>
        </label>
        <ErrorBox error={error} />
        <div className="row end">
          <button type="button" className="btn ghost" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button className="btn primary" disabled={busy}>
            {busy ? "Creating…" : "Create copy"}
          </button>
        </div>
      </form>
    </div>
  );
}

function UpgradeDialog({
  agent,
  initial,
  onCancel,
  onDone,
}: {
  agent: Agent;
  initial: string;
  onCancel: () => void;
  onDone: (a: Agent) => void;
}) {
  const [image, setImage] = useState(initial);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="modal-backdrop" onClick={onCancel}>
      <div className="modal" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        <h2>Upgrade PicoClaw</h2>
        <p className="small">
          The new image is downloaded first while the agent keeps running. Then the container is recreated with the
          same data, memory and settings, so the bot is offline for a few seconds. If the new version doesn't start,
          the agent is <strong>rolled back automatically</strong>.
        </p>
        <Field label="Image" hint={`Currently: ${agent.image}`}>
          <input value={image} onChange={(e) => setImage(e.target.value)} className="mono" />
        </Field>
        <ErrorBox error={error} />
        <div className="row end">
          <button className="btn ghost" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button
            className="btn primary"
            disabled={busy || !image.trim()}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                onDone(await api.upgrade(agent.id, image.trim()));
              } catch (e) {
                setError((e as Error).message);
                setBusy(false);
              }
            }}
          >
            {busy ? "Starting…" : image.trim() === agent.image ? "Recreate" : "Upgrade"}
          </button>
        </div>
      </div>
    </div>
  );
}

function Persona({ agentId, disabled }: { agentId: string; disabled: boolean }) {
  const [files, setFiles] = useState<PersonaFile[] | null>(null);
  const [current, setCurrent] = useState("AGENT.md");
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    api
      .persona(agentId)
      .then((f) => {
        setFiles(f);
        setDrafts(Object.fromEntries(f.map((x) => [x.name, x.content])));
      })
      .catch((e) => setError(e.message));
  }, [agentId]);

  if (!files) return error ? <ErrorBox error={error} /> : <p className="muted">Loading…</p>;
  const file = files.find((f) => f.name === current)!;
  const draft = drafts[current] ?? "";
  const dirty = draft !== file.content;

  async function save() {
    setBusy(true);
    setError(null);
    try {
      await api.savePersona(agentId, current, draft);
      setFiles((fs) => fs!.map((f) => (f.name === current ? { ...f, content: draft, exists: true } : f)));
      setSaved(current);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card persona">
      <div className="persona-list">
        {files.map((f) => (
          <button
            key={f.name}
            className={`persona-item ${f.name === current ? "active" : ""}`}
            onClick={() => {
              setCurrent(f.name);
              setSaved(null);
            }}
          >
            <span className="mono">
              {f.name}
              {drafts[f.name] !== f.content ? " •" : ""}
            </span>
            <span className="small muted">{f.exists ? f.help.split(":")[0].split(".")[0] : "Not created yet"}</span>
          </button>
        ))}
      </div>
      <div className="persona-editor">
        <div className="muted small">{file.help}</div>
        <textarea
          value={draft}
          spellCheck={false}
          disabled={disabled}
          placeholder={file.exists ? "" : "This file doesn't exist yet. Write something and save to create it."}
          onChange={(e) => {
            setDrafts((d) => ({ ...d, [current]: e.target.value }));
            setSaved(null);
          }}
        />
        <ErrorBox error={error} />
        <div className="row between">
          <span className="muted small">Changes apply to the next message. No restart needed.</span>
          <div className="row gap">
            {saved === current && !dirty && <span className="ok small">Saved</span>}
            {dirty && (
              <button className="btn ghost" onClick={() => setDrafts((d) => ({ ...d, [current]: file.content }))} disabled={busy}>
                Discard
              </button>
            )}
            <button className="btn primary" onClick={save} disabled={!dirty || busy || disabled}>
              {busy ? "Saving…" : "Save"}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}

function Stat({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div className="stat card">
      <div className="muted small">{label}</div>
      <div className={`stat-value ${mono ? "mono" : ""}`} title={value}>
        {value}
      </div>
    </div>
  );
}

// PicoClaw prints a colored banner; drop terminal escape codes for display.
const stripAnsi = (s: string) => s.replace(/\x1b\[[0-9;?]*[A-Za-z]/g, "");

function Logs({ agentId, running }: { agentId: string; running: boolean }) {
  const [text, setText] = useState("");
  const [state, setState] = useState<"live" | "connecting" | "snapshot">(running ? "connecting" : "snapshot");
  const ref = useRef<HTMLPreElement>(null);
  const stick = useRef(true);

  useEffect(() => {
    let cancelled = false;
    let ws: WebSocket | null = null;
    let retry: ReturnType<typeof setTimeout> | undefined;
    let attempt = 0;

    if (!running) {
      setState("snapshot");
      api.logs(agentId).then((r) => !cancelled && setText(r.logs));
      return () => {
        cancelled = true;
      };
    }

    const connect = () => {
      if (cancelled) return;
      setState("connecting");
      const proto = location.protocol === "https:" ? "wss" : "ws";
      ws = new WebSocket(`${proto}://${location.host}${BASE}/api/agents/${agentId}/logs/stream`);
      let fresh = true;
      ws.onopen = () => {
        attempt = 0;
        setState("live");
      };
      ws.onmessage = (m) => {
        if (!m.data) return; // server keepalive
        // Each connection starts with the recent tail, so replace instead of appending.
        if (fresh) {
          fresh = false;
          setText(m.data);
        } else {
          setText((t) => (t + m.data).slice(-200_000));
        }
      };
      ws.onclose = () => {
        if (cancelled) return;
        setState("connecting");
        attempt += 1;
        retry = setTimeout(connect, Math.min(1000 * 2 ** Math.min(attempt, 4), 15000));
      };
    };
    connect();

    // Mobile browsers drop sockets in the background; reconnect when visible again.
    const onVisible = () => {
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
      ws?.close();
    };
  }, [agentId, running]);

  useEffect(() => {
    if (stick.current && ref.current) ref.current.scrollTop = ref.current.scrollHeight;
  }, [text]);

  const label = { live: "● Live", connecting: "○ Connecting…", snapshot: "Snapshot (agent not running)" }[state];

  return (
    <div className="card logs-card">
      <div className="row between logs-head">
        <span className={`small ${state === "live" ? "ok" : "muted"}`}>{label}</span>
      </div>
      <pre
        className="logs"
        ref={ref}
        onScroll={(e) => {
          const el = e.currentTarget;
          stick.current = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
        }}
      >
        {stripAnsi(text) || "No logs yet."}
      </pre>
    </div>
  );
}

function Settings({ agent, onSaved }: { agent: Agent; onSaved: (a: Agent) => void }) {
  const [meta, setMeta] = useState<Meta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  const [errors, setErrors] = useState<Errors>({});
  const [removeTg, setRemoveTg] = useState(false);
  const [connectTg, setConnectTg] = useState(false);
  // Will a Telegram bot be connected after saving?
  const telegramActive = (agent.telegram_enabled && !removeTg) || (!agent.telegram_enabled && connectTg);
  const [busy, setBusy] = useState(false);
  const [f, setF] = useState({
    description: agent.description,
    provider: agent.provider,
    model: agent.model,
    api_base: agent.api_base,
    api_key: "",
    telegram_token: "",
    allow_from: agent.allow_from.join(", "),
    exec_enabled: agent.exec_enabled,
    openrouter_management_key: "",
  });

  useEffect(() => {
    api.meta().then(setMeta).catch(() => {});
  }, []);

  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
    const value = e.target.type === "checkbox" ? (e.target as HTMLInputElement).checked : e.target.value;
    setF((p) => ({ ...p, [k]: value }));
    setSaved(false);
  };

  async function submit(e: FormEvent) {
    e.preventDefault();
    const errs = clean({
      model: required(f.model, "Enter the model name."),
      allow_from: telegramActive ? checkAllowFrom(f.allow_from) : "",
      telegram_token: connectTg && !agent.telegram_enabled ? checkToken(f.telegram_token, true) : checkToken(f.telegram_token, false),
    });
    setErrors(errs);
    if (Object.keys(errs).length) {
      setError("Please fix the highlighted fields.");
      focusFirstError();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const a = await api.update(agent.id, {
        description: f.description,
        provider: f.provider,
        model: f.model,
        api_base: f.api_base,
        api_key: f.api_key || null,
        telegram_token: telegramActive && f.telegram_token ? f.telegram_token : null,
        remove_telegram: removeTg,
        allow_from: telegramActive ? f.allow_from.split(/[\s,]+/).filter(Boolean) : null,
        exec_enabled: f.exec_enabled,
        openrouter_management_key: f.openrouter_management_key || null,
      });
      onSaved(a);
      setSaved(true);
      setF((p) => ({ ...p, api_key: "", telegram_token: "", openrouter_management_key: "" }));
      setRemoveTg(false);
      setConnectTg(false);
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
    <form className="card form" onSubmit={submit} noValidate>
      <p className="muted small">Saving rewrites the agent's config and restarts it (unless it is stopped).</p>
      <Field label="Description">
        <input value={f.description} onChange={set("description")} />
      </Field>
      <div className="grid-2">
        <Field label="Provider">
          <select value={f.provider} onChange={set("provider")}>
            {meta?.providers.map((p) => (
              <option key={p.id} value={p.id}>
                {p.label}
              </option>
            ))}
          </select>
        </Field>
        <Field label="Model" error={errors.model}>
          <input value={f.model} onChange={set("model")} className="mono" />
        </Field>
      </div>
      <Field label="API base URL (optional)">
        <input value={f.api_base} onChange={set("api_base")} className="mono" />
      </Field>
      <Field label="API key" hint={agent.api_key_masked ? `Current: ${agent.api_key_masked}. Leave empty to keep.` : "Leave empty to keep."}>
        <input type="password" value={f.api_key} onChange={set("api_key")} autoComplete="off" className="mono" />
      </Field>

      <div className="subsection">
        <div className="row between">
          <strong>Telegram</strong>
          {agent.telegram_enabled && !removeTg && (
            <button type="button" className="btn sm danger-ghost" onClick={() => setRemoveTg(true)}>
              Disconnect bot
            </button>
          )}
        </div>
        {agent.telegram_enabled && removeTg && (
          <div className="info">
            @{agent.telegram_bot_username || "the bot"} will be disconnected when you save. Web chat keeps working.{" "}
            <button type="button" className="link" onClick={() => setRemoveTg(false)}>
              Undo
            </button>
          </div>
        )}
        {!agent.telegram_enabled && (
          <label className="check">
            <input type="checkbox" checked={connectTg} onChange={(e) => setConnectTg(e.target.checked)} />
            <span>Connect a Telegram bot</span>
          </label>
        )}
        {telegramActive && (
          <>
            <Field
              label="Bot token"
              hint={agent.telegram_enabled ? `Current: ${agent.telegram_token_masked}. Leave empty to keep.` : "From @BotFather → /newbot."}
              error={errors.telegram_token}
            >
              <input type="password" value={f.telegram_token} onChange={set("telegram_token")} autoComplete="off" className="mono" placeholder="123456789:AA…" />
            </Field>
            <Field label="Allowed Telegram users" hint="IDs or @usernames. The bot ignores everyone else." error={errors.allow_from}>
              <input value={f.allow_from} onChange={set("allow_from")} placeholder="123456789, @alice" />
            </Field>
          </>
        )}
      </div>
      {(f.provider === "openrouter" || f.api_base.includes("openrouter.ai")) && (
        <Field
          label="OpenRouter management key (optional)"
          hint={
            "Only needed to show the account balance when this agent's key has no spending limit. " +
            "Create one at openrouter.ai → Settings → Management keys." +
            (agent.has_openrouter_management_key ? " A key is saved; leave empty to keep it." : "")
          }
        >
          <input
            type="password"
            value={f.openrouter_management_key}
            onChange={set("openrouter_management_key")}
            autoComplete="off"
            className="mono"
          />
        </Field>
      )}
      <label className="check">
        <input type="checkbox" checked={f.exec_enabled} onChange={set("exec_enabled")} />
        <span>
          Enable shell <span className="mono">exec</span> tool
        </span>
      </label>
      <div className="muted small">
        Image <span className="mono">{agent.image}</span> · Memory {agent.mem_limit} · CPUs {agent.cpus}
      </div>
      <ErrorBox error={error} />
      <div className="row end gap">
        {saved && <span className="ok small">Saved</span>}
        <button className="btn primary" disabled={busy}>
          {busy ? "Saving…" : "Save & restart"}
        </button>
      </div>
    </form>
    <ChatIntroCard agentId={agent.id} />
    </>
  );
}

// What a new conversation shows (here and in the user portal): no restart needed.
function ChatIntroCard({ agentId }: { agentId: string }) {
  const [welcome, setWelcome] = useState("");
  const [starters, setStarters] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [saved, setSaved] = useState(false);
  useEffect(() => {
    api
      .chatIntro(agentId)
      .then((i) => {
        setWelcome(i.welcome);
        setStarters(i.starters.join("\n"));
      })
      .catch((e) => setError(e.message));
  }, [agentId]);
  async function save() {
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const i = await api.saveChatIntro(agentId, { welcome, starters: starters.split("\n") });
      setStarters(i.starters.join("\n"));
      setSaved(true);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Chat welcome</h3>
        <p className="muted small" style={{ margin: 0 }}>
          Shown at the start of every new conversation, here and in the user portal. Leave empty for a short default
          greeting and general suggestions in the user's language. Saving doesn't restart the agent.
        </p>
        <Field label="Welcome message" hint="E.g. what the assistant is for and a tip on how to ask.">
          <textarea rows={3} value={welcome} onChange={(e) => setWelcome(e.target.value)} dir="auto" maxLength={2000} />
        </Field>
        <Field
          label="Suggested first messages"
          hint='One per line, up to 6. A line ending with "…" is put in the text box to finish; other lines are sent as they are.'
        >
          <textarea rows={5} value={starters} onChange={(e) => setStarters(e.target.value)} dir="auto" placeholder={"What can you do?\nRemind me tomorrow at 9:00 to …"} />
        </Field>
      </section>
      <ErrorBox error={error} />
      <div className="row end gap">
        {saved && <span className="ok small">Saved</span>}
        <button className="btn primary" onClick={save} disabled={busy}>
          {busy ? "Saving…" : "Save"}
        </button>
      </div>
    </div>
  );
}
