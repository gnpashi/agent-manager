import { useCallback, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Agent, Versions, api } from "../api";
import { ConfirmDelete, ErrorBox, StatusBadge } from "../components";

export default function Dashboard() {
  const [agents, setAgents] = useState<Agent[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [toDelete, setToDelete] = useState<Agent | null>(null);
  const nav = useNavigate();
  const [versions, setVersions] = useState<Versions | null>(null);
  useEffect(() => {
    api.versions().then(setVersions).catch(() => {});
  }, []);
  const hasUpdate = (a: Agent) =>
    [versions?.latest?.image, versions?.default_image].some((i) => i && i !== a.image);

  const load = useCallback(() => {
    api.agents().then(setAgents).catch((e) => setError(e.message));
  }, []);

  useEffect(() => {
    load();
    const t = setInterval(load, 5000);
    return () => clearInterval(t);
  }, [load]);

  async function power(a: Agent, action: "start" | "stop" | "restart") {
    setBusy(a.id);
    setError(null);
    try {
      await api.power(a.id, action);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
      load();
    }
  }

  return (
    <>
      <div className="row between page-head">
        <div>
          <h1>Agents</h1>
          <p className="muted">PicoClaw agents running in isolated Docker containers, connected to Telegram.</p>
        </div>
        <div className="row gap-sm actions">
          <Link to="/agents/batch" className="btn">
            + Batch
          </Link>
          <Link to="/agents/new" className="btn primary">
            + New agent
          </Link>
        </div>
      </div>
      <ErrorBox error={error} />
      {agents === null ? (
        <p className="muted">Loading…</p>
      ) : agents.length === 0 ? (
        <div className="card empty">
          <h2>No agents yet</h2>
          <p className="muted">Create your first agent: pick a model, paste a Telegram bot token, and you're live.</p>
          <Link to="/agents/new" className="btn primary">
            Create agent
          </Link>
        </div>
      ) : (
        <div className="card table-card">
          <table className="table agents-table">
            <thead>
              <tr>
                <th>Name</th>
                <th>Status</th>
                <th>Telegram bot</th>
                <th>Model</th>
                <th className="right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {agents.map((a) => {
                const transitional = ["creating", "starting", "deleting"].includes(a.status);
                return (
                  <tr key={a.id} onClick={() => nav(`/agents/${a.id}`)} className="clickable">
                    <td>
                      <div className="strong">
                        {a.name}
                        {hasUpdate(a) && <span className="tag" title="A newer PicoClaw version is available">update</span>}
                      </div>
                      {a.description && <div className="muted small">{a.description}</div>}
                    </td>
                    <td>
                      <StatusBadge status={a.status} />
                    </td>
                    <td>
                      {a.telegram_bot_username ? `@${a.telegram_bot_username}` : <span className="muted">{a.telegram_enabled ? "connected" : "web chat only"}</span>}
                    </td>
                    <td className="mono small">
                      {a.provider}/{a.model}
                    </td>
                    <td className="right" onClick={(e) => e.stopPropagation()}>
                      <div className="row end gap-sm">
                        {a.status === "stopped" ? (
                          <button className="btn sm" disabled={busy === a.id || transitional} onClick={() => power(a, "start")}>
                            Start
                          </button>
                        ) : (
                          <button className="btn sm" disabled={busy === a.id || transitional} onClick={() => power(a, "stop")}>
                            Stop
                          </button>
                        )}
                        <button className="btn sm" disabled={busy === a.id || transitional} onClick={() => power(a, "restart")}>
                          Restart
                        </button>
                        <button className="btn sm danger-ghost" disabled={a.status === "creating"} onClick={() => setToDelete(a)}>
                          Delete
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
      {toDelete && (
        <ConfirmDelete
          agent={toDelete}
          onCancel={() => setToDelete(null)}
          onConfirm={async () => {
            await api.remove(toDelete.id);
            setToDelete(null);
            load();
          }}
        />
      )}
    </>
  );
}
