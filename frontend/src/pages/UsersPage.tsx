import { useCallback, useEffect, useState } from "react";
import { Agent, api, fmtTime } from "../api";
import { ErrorBox } from "../components";

export type PortalUser = {
  id: string;
  email: string;
  name: string;
  status: "pending" | "approved" | "disabled";
  agent_id: string | null;
  agent_name: string | null;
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

  async function update(u: PortalUser, body: { status?: string; agent_id?: string }) {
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

  const assigned = new Map((users ?? []).filter((u) => u.agent_id).map((u) => [u.agent_id!, u.email]));
  const pending = (users ?? []).filter((u) => u.status === "pending").length;

  return (
    <>
      <div className="page-head">
        <h1>Users</h1>
        <p className="muted">
          People who signed up on the public chat portal. Approve them and assign one agent each; they only see the chat
          with that agent. {pending > 0 && <strong>{pending} waiting for approval.</strong>}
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
                <th>Agent</th>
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
                    <select
                      value={u.agent_id ?? ""}
                      disabled={busy === u.id}
                      onChange={(e) => update(u, { agent_id: e.target.value })}
                      aria-label={`Agent for ${u.email}`}
                    >
                      <option value="">— none —</option>
                      {agents.map((a) => {
                        const owner = assigned.get(a.id);
                        const taken = owner && owner !== u.email;
                        return (
                          <option key={a.id} value={a.id} disabled={Boolean(taken)}>
                            {a.name}
                            {taken ? ` (${owner})` : ""}
                          </option>
                        );
                      })}
                    </select>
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
                          if (!confirm(`Delete ${u.email}? Their agent and its chat history stay.`)) return;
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
