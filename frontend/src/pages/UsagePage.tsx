import { useCallback, useEffect, useState } from "react";
import { UsageReport, api, fmtTime } from "../api";
import { ErrorBox } from "../components";

const money = (v: number | null) => (v == null ? "—" : `$${v < 1 ? v.toFixed(3) : v.toFixed(2)}`);

// Counts and costs only: what was said stays private.
export default function UsagePage() {
  const [rep, setRep] = useState<UsageReport | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [def, setDef] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    api
      .usage()
      .then((r) => {
        setRep(r);
        setDef(r.default_limit ? String(r.default_limit) : "");
      })
      .catch((e) => setError(e.message));
  }, []);
  useEffect(load, [load]);

  async function save(defaultLimit: number, users: Record<string, number | null> = {}) {
    setBusy(true);
    setError(null);
    try {
      const r = await api.saveLimits(defaultLimit, users);
      setRep(r);
      setDef(r.default_limit ? String(r.default_limit) : "");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  if (!rep) return error ? <ErrorBox error={error} /> : <p className="muted">Loading…</p>;
  const n = (s: string) => Math.max(0, Math.floor(Number(s) || 0));
  return (
    <>
      <div className="page-head">
        <h1>Usage</h1>
        <p className="muted">
          Messages users sent in the web chat (today since midnight, {rep.timezone}; the last 7 and 30 days), and what each
          agent's OpenRouter key spent. Counts only: conversations stay private. Telegram messages aren't counted.
        </p>
      </div>
      <ErrorBox error={error} />

      <div className="card form">
        <section>
          <h3>Daily message limit</h3>
          <p className="muted small" style={{ margin: 0 }}>
            How many messages each user may send per day, across all their agents (voice messages included). Empty = no
            limit. A different limit per user can be set below.
          </p>
          <div className="row gap">
            <input type="number" min={0} value={def} onChange={(e) => setDef(e.target.value)} placeholder="No limit" style={{ maxWidth: 160 }} />
            <button className="btn primary" disabled={busy || n(def) === rep.default_limit} onClick={() => save(n(def))}>
              Save
            </button>
          </div>
        </section>
      </div>

      <h2 style={{ marginTop: 24 }}>Agents</h2>
      <div className="card table-card">
        <table className="table">
          <thead>
            <tr>
              <th>Agent</th>
              <th className="right">Today</th>
              <th className="right">7 days</th>
              <th className="right">30 days</th>
              <th className="right">Cost today</th>
              <th className="right">Cost this month</th>
            </tr>
          </thead>
          <tbody>
            {rep.agents.map((a) => (
              <tr key={a.id}>
                <td>
                  <div className="strong">{a.name}</div>
                  <div className="small muted">
                    {a.owner ?? "no user"}
                    {a.last_message_at ? ` · last message ${fmtTime(a.last_message_at)}` : ""}
                  </div>
                </td>
                <td className="right">{a.messages.today}</td>
                <td className="right">{a.messages.week}</td>
                <td className="right">{a.messages.month}</td>
                <td className="right">{money(a.cost_today)}</td>
                <td className="right">{money(a.cost_month)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <p className="small muted">Costs are known for agents on OpenRouter only. Agents that share one key show that key's total.</p>

      <h2 style={{ marginTop: 24 }}>Users</h2>
      {rep.users.length === 0 ? (
        <p className="muted">No users yet.</p>
      ) : (
        <div className="card table-card">
          <table className="table">
            <thead>
              <tr>
                <th>User</th>
                <th className="right">Today</th>
                <th className="right">7 days</th>
                <th className="right">30 days</th>
                <th className="right">Daily limit</th>
              </tr>
            </thead>
            <tbody>
              {rep.users.map((u) => {
                const effective = u.limit ?? rep.default_limit;
                const over = effective > 0 && u.messages.today >= effective;
                return (
                  <tr key={u.id}>
                    <td>
                      <div className="strong">{u.email}</div>
                      <div className="small muted">{u.agents.join(", ") || "no agent"}</div>
                    </td>
                    <td className={`right ${over ? "danger-text" : ""}`}>{u.messages.today}</td>
                    <td className="right">{u.messages.week}</td>
                    <td className="right">{u.messages.month}</td>
                    <td className="right">
                      <input
                        type="number"
                        min={0}
                        className="limit-input"
                        defaultValue={u.limit ?? ""}
                        placeholder={rep.default_limit ? `${rep.default_limit} (default)` : "default"}
                        aria-label={`Daily limit for ${u.email}`}
                        disabled={busy}
                        onBlur={(e) => {
                          const v = e.target.value.trim();
                          const next = v === "" ? null : n(v);
                          if (next !== u.limit) save(rep.default_limit, { [u.id]: next });
                        }}
                      />
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}
    </>
  );
}
