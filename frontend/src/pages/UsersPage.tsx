import { useCallback, useEffect, useState } from "react";
import { Agent, api, fmtTime } from "../api";
import { ErrorBox } from "../components";

export type PortalUser = {
  id: string;
  email: string;
  name: string;
  status: "pending" | "approved" | "disabled";
  agents: { id: string; name: string }[];
  created_at: string | null;
  approved_at: string | null;
  last_login_at: string | null;
};

export default function UsersPage() {
  const [users, setUsers] = useState<PortalUser[] | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .users()
      .then((us) => {
        setUsers(us);
        window.dispatchEvent(new Event("am:users-changed")); // keeps the top-bar badge in sync
      })
      .catch((e) => setError(e.message));
    api.agents().then(setAgents).catch(() => {});
  }, []);
  useEffect(load, [load]);

  async function update(u: PortalUser, body: { status?: string; agent_ids?: string[] }) {
    setBusy(u.id);
    setError(null);
    try {
      await api.updateUser(u.id, body);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
      load();
    }
  }

  const assigned = new Map((users ?? []).flatMap((u) => u.agents.map((a) => [a.id, u.email] as const)));
  const pending = (users ?? []).filter((u) => u.status === "pending").length;

  return (
    <>
      <div className="page-head">
        <h1>Users</h1>
        <p className="muted">
          People who signed up on the public chat portal. Approve them and assign their agents (one or more); they only see
          the chat with their own agents. You don't see their conversations. {pending > 0 && <strong>{pending} waiting for approval.</strong>}
        </p>
      </div>
      <ErrorBox error={error} />
      {users === null ? (
        <p className="muted">Loading…</p>
      ) : users.length === 0 ? (
        <div className="card empty">
          <h2>No users yet</h2>
          <p className="muted">Share the portal address with people; their sign-ups appear here.</p>
        </div>
      ) : (
        <div className="card table-card">
          <table className="table users-table">
            <thead>
              <tr>
                <th>User</th>
                <th>Status</th>
                <th>Agents</th>
                <th className="right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {users.map((u) => (
                <tr key={u.id}>
                  <td>
                    <div className="strong">{u.name || u.email}</div>
                    {u.name && <div className="small muted">{u.email}</div>}
                    <div className="small muted">
                      Signed up {u.created_at ? fmtTime(u.created_at) : ""}
                      {u.last_login_at ? ` · last seen ${fmtTime(u.last_login_at)}` : ""}
                    </div>
                  </td>
                  <td>
                    <span className={`badge user-${u.status}`}>{u.status}</span>
                  </td>
                  <td>
                    <div className="user-agents">
                      {u.agents.map((a) => (
                        <span key={a.id} className="chip">
                          <span className="chip-name">{a.name}</span>
                          <button
                            className="chip-x"
                            disabled={busy === u.id}
                            aria-label={`Remove ${a.name} from ${u.email}`}
                            onClick={() => update(u, { agent_ids: u.agents.filter((x) => x.id !== a.id).map((x) => x.id) })}
                          >
                            ×
                          </button>
                        </span>
                      ))}
                      <select
                        value=""
                        disabled={busy === u.id}
                        onChange={(e) => e.target.value && update(u, { agent_ids: [...u.agents.map((x) => x.id), e.target.value] })}
                        aria-label={`Add an agent for ${u.email}`}
                      >
                        <option value="">+ Add agent…</option>
                        {agents
                          .filter((a) => !u.agents.some((x) => x.id === a.id))
                          .map((a) => {
                            const owner = assigned.get(a.id);
                            return (
                              <option key={a.id} value={a.id} disabled={Boolean(owner)}>
                                {a.name}
                                {owner ? ` (${owner})` : ""}
                              </option>
                            );
                          })}
                      </select>
                    </div>
                  </td>
                  <td className="right">
                    <div className="row end gap-sm actions">
                      {u.status !== "approved" && (
                        <button className="btn sm primary" disabled={busy === u.id} onClick={() => update(u, { status: "approved" })}>
                          Approve
                        </button>
                      )}
                      {u.status === "approved" && (
                        <button className="btn sm" disabled={busy === u.id} onClick={() => update(u, { status: "disabled" })}>
                          Disable
                        </button>
                      )}
                      <button
                        className="btn sm"
                        disabled={busy === u.id}
                        onClick={async () => {
                          const pw = prompt(`New password for ${u.email} (at least 8 characters). Their current sessions will be signed out.`);
                          if (!pw) return;
                          try {
                            await api.setUserPassword(u.id, pw);
                            alert("Password changed. Tell the user their new password.");
                          } catch (e) {
                            setError((e as Error).message);
                          }
                        }}
                      >
                        Reset password
                      </button>
                      <button
                        className="btn sm danger-ghost"
                        disabled={busy === u.id}
                        onClick={async () => {
                          if (!confirm(`Delete ${u.email}? Their agents stay, without an owner.`)) return;
                          try {
                            await api.deleteUser(u.id);
                          } catch (e) {
                            setError((e as Error).message);
                          }
                          load();
                        }}
                      >
                        Delete
                      </button>
                    </div>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
