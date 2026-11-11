import { FormEvent, useCallback, useEffect, useRef, useState } from "react";
import { Link, useNavigate, useParams } from "react-router-dom";
import { Agent, AgentEvent, BASE, Meta, Stats, api, fmtBytes, fmtTime } from "../api";
import { ConfirmDelete, ErrorBox, Field, StatusBadge } from "../components";

export default function AgentPage() {
  const { id = "" } = useParams();
  const nav = useNavigate();
  const [agent, setAgent] = useState<Agent | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [events, setEvents] = useState<AgentEvent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [tab, setTab] = useState<"logs" | "settings" | "events">("logs");
  const [deleting, setDeleting] = useState(false);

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
  const s = stats?.stats;

  return (
    <>
      <div className="page-head">
        <Link to="/" className="muted small">
          ← Agents
        </Link>
        <div className="row between wrap">
          <div className="row gap">
            <h1>{agent.name}</h1>
            <StatusBadge status={agent.status} />
          </div>
          <div className="row gap-sm">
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

      <div className="stats">
        <Stat label="Telegram bot" value={agent.telegram_bot_username ? `@${agent.telegram_bot_username}` : "—"} />
        <Stat label="Model" value={`${agent.provider}/${agent.model}`} mono />
        <Stat label="Memory" value={s ? `${fmtBytes(s.memory_bytes)} / ${fmtBytes(s.memory_limit_bytes)}` : agent.mem_limit} />
        <Stat label="CPU" value={s ? `${s.cpu_percent.toFixed(1)}%` : `${agent.cpus} cores max`} />
        <Stat label="Restarts" value={String(stats?.container?.restart_count ?? 0)} />
        <Stat label="Started" value={stats?.container?.started_at && agent.status === "running" ? fmtTime(stats.container.started_at) : "—"} />
      </div>

      <div className="tabs">
        {(["logs", "settings", "events"] as const).map((t) => (
          <button key={t} className={`tab ${tab === t ? "active" : ""}`} onClick={() => setTab(t)}>
            {t[0].toUpperCase() + t.slice(1)}
          </button>
        ))}
      </div>

      {tab === "logs" && <Logs agentId={agent.id} running={agent.status === "running" || agent.status === "error"} />}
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
    setBusy(true);
    setError(null);
    try {
      const a = await api.update(agent.id, {
        description: f.description,
        provider: f.provider,
        model: f.model,
        api_base: f.api_base,
        api_key: f.api_key || null,
        telegram_token: f.telegram_token || null,
        allow_from: f.allow_from.split(/[\s,]+/).filter(Boolean),
        exec_enabled: f.exec_enabled,
      });
      onSaved(a);
      setSaved(true);
      setF((p) => ({ ...p, api_key: "", telegram_token: "" }));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="card form" onSubmit={submit}>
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
        <Field label="Model">
          <input value={f.model} onChange={set("model")} className="mono" required />
        </Field>
      </div>
      <Field label="API base URL (optional)">
        <input value={f.api_base} onChange={set("api_base")} className="mono" />
      </Field>
      <div className="grid-2">
        <Field label="API key" hint={agent.api_key_masked ? `Current: ${agent.api_key_masked}. Leave empty to keep.` : "Leave empty to keep."}>
          <input type="password" value={f.api_key} onChange={set("api_key")} autoComplete="off" className="mono" />
        </Field>
        <Field label="Telegram bot token" hint={`Current: ${agent.telegram_token_masked}. Leave empty to keep.`}>
          <input type="password" value={f.telegram_token} onChange={set("telegram_token")} autoComplete="off" className="mono" />
        </Field>
      </div>
      <Field label="Allowed Telegram users">
        <input value={f.allow_from} onChange={set("allow_from")} required />
      </Field>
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
  );
}
