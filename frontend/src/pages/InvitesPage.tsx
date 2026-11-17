import { FormEvent, useCallback, useEffect, useState } from "react";
import { Agent, Invite, Meta, api, fmtTime } from "../api";
import { ErrorBox, Field, SecretInput } from "../components";
import { Icon } from "../icons";

const blank = {
  label: "",
  max_agents: "10",
  expires_days: "14",
  template: "",
  provider: "",
  model: "",
  api_base: "",
  api_key: "",
  name_prefix: "",
  welcome: "",
  starters: "",
  self_publish: true,
  python: false,
  exec_enabled: false,
};

// Sign-up links that approve the user and give them their own agent at once.
export default function InvitesPage() {
  const [data, setData] = useState<{ portal_url: string; invites: Invite[] } | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [meta, setMeta] = useState<Meta | null>(null);
  const [f, setF] = useState(blank);
  const [portalUrl, setPortalUrl] = useState("");
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [copied, setCopied] = useState<string | null>(null);

  const load = useCallback(() => {
    api
      .invites()
      .then((d) => {
        setData(d);
        setPortalUrl(d.portal_url);
      })
      .catch((e) => setError(e.message));
  }, []);
  useEffect(() => {
    load();
    api.agents().then(setAgents).catch(() => {});
    api.meta().then(setMeta).catch(() => {});
  }, [load]);

  const set = (k: keyof typeof blank) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) =>
    setF((p) => ({ ...p, [k]: e.target.type === "checkbox" ? (e.target as HTMLInputElement).checked : e.target.value }));

  async function create(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      await api.createInvite({
        label: f.label,
        max_agents: Number(f.max_agents) || 1,
        expires_days: f.expires_days ? Number(f.expires_days) : null,
        template_agent_id: f.template || null,
        api_key: f.api_key,
        settings: {
          provider: f.provider || undefined,
          model: f.model || undefined,
          api_base: f.api_base || undefined,
          name_prefix: f.name_prefix || undefined,
          welcome: f.welcome,
          starters: f.starters.split("\n"),
          self_publish: f.self_publish,
          python: f.python,
          exec_enabled: f.exec_enabled,
        },
      });
      setF(blank);
      setCreating(false);
      load();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function act(inv: Invite, body: Record<string, unknown> | "delete") {
    setError(null);
    try {
      if (body === "delete") {
        if (!confirm(`Delete the invite "${inv.label || inv.link}"? The link stops working; agents already created stay.`)) return;
        await api.deleteInvite(inv.id);
      } else await api.updateInvite(inv.id, body);
      load();
    } catch (err) {
      setError((err as Error).message);
    }
  }

  async function copy(inv: Invite) {
    try {
      await navigator.clipboard.writeText(inv.link);
      setCopied(inv.id);
      setTimeout(() => setCopied(null), 1500);
    } catch {
      prompt("Copy the link:", inv.link);
    }
  }

  const tpl = agents.find((a) => a.id === f.template);
  return (
    <>
      <div className="page-head">
        <div className="row between wrap">
          <h1>Invites</h1>
          {!creating && (
            <button className="btn primary" onClick={() => setCreating(true)}>
              + New invite link
            </button>
          )}
        </div>
        <p className="muted">
          Whoever signs up with an invite link is approved at once and gets a new agent of their own, made with the
          settings below. When the link expires or all its agents are used, people who open it sign up the normal way and
          wait for your approval.
        </p>
      </div>
      <ErrorBox error={error} />

      <div className="card form">
        <section>
          <h3>Portal address</h3>
          <p className="muted small" style={{ margin: 0 }}>
            Where users open the portal (your Cloudflare address), so the links can be copied whole.
          </p>
          <div className="row gap">
            <input value={portalUrl} onChange={(e) => setPortalUrl(e.target.value)} placeholder="https://chat.example.com" dir="ltr" style={{ flex: 1 }} />
            <button
              className="btn"
              disabled={portalUrl === data?.portal_url}
              onClick={async () => {
                try {
                  await api.setPortalUrl(portalUrl);
                  load();
                } catch (err) {
                  setError((err as Error).message);
                }
              }}
            >
              Save
            </button>
          </div>
        </section>
      </div>

      {creating && (
        <form className="card form" style={{ marginTop: 20 }} onSubmit={create} noValidate>
          <section>
            <h3>New invite link</h3>
            <div className="grid-2">
              <Field label="Name (for you)" hint="E.g. who it's for.">
                <input value={f.label} onChange={set("label")} placeholder="Course, March" />
              </Field>
              <Field label="Name prefix for the agents" hint="Optional: agents are named prefix-user-xxxx.">
                <input value={f.name_prefix} onChange={(e) => setF((p) => ({ ...p, name_prefix: e.target.value.toLowerCase() }))} placeholder="course" />
              </Field>
              <Field label="How many agents it can create">
                <input type="number" min={1} max={1000} value={f.max_agents} onChange={set("max_agents")} />
              </Field>
              <Field label="Valid for (days)" hint="Empty = no expiry.">
                <input type="number" min={0} step="any" value={f.expires_days} onChange={set("expires_days")} />
              </Field>
            </div>
          </section>
          <section>
            <h3>The new agents</h3>
            <Field label="Copy model and key from" hint="An existing agent's model, API key and resources (copied now, not linked).">
              <select value={f.template} onChange={set("template")}>
                <option value="">Don't copy: enter them below</option>
                {agents.map((a) => (
                  <option key={a.id} value={a.id}>
                    {a.name} ({a.provider}/{a.model})
                  </option>
                ))}
              </select>
            </Field>
            {!tpl && (
              <div className="grid-2">
                <Field label="Provider">
                  <select
                    value={f.provider}
                    onChange={(e) => {
                      const p = meta?.providers.find((x) => x.id === e.target.value);
                      setF((prev) => ({ ...prev, provider: e.target.value, model: p?.default_model ?? prev.model }));
                    }}
                  >
                    <option value="">Choose…</option>
                    {meta?.providers.map((p) => (
                      <option key={p.id} value={p.id}>
                        {p.label}
                      </option>
                    ))}
                  </select>
                </Field>
                <Field label="Model">
                  <input value={f.model} onChange={set("model")} className="mono" />
                </Field>
                <Field label="API key" hint="Shared by all agents from this link.">
                  <SecretInput value={f.api_key} onChange={set("api_key")} />
                </Field>
                <Field label="API base URL (optional)">
                  <input value={f.api_base} onChange={set("api_base")} className="mono" />
                </Field>
              </div>
            )}
            <Field label="Welcome message (optional)" hint="Shown at the start of every new conversation.">
              <textarea rows={2} value={f.welcome} onChange={set("welcome")} dir="auto" />
            </Field>
            <Field label="Suggested first messages (optional)" hint='One per line. A line ending with "…" is put in the text box to finish.'>
              <textarea rows={3} value={f.starters} onChange={set("starters")} dir="auto" />
            </Field>
          </section>
          <section>
            <h3>Tools</h3>
            <label className="check">
              <input type="checkbox" checked={f.self_publish} onChange={set("self_publish")} />
              <span>Publish websites</span>
            </label>
            <label className="check">
              <input type="checkbox" checked={f.python} onChange={set("python")} />
              <span>
                Run Python <span className="muted small">(in a separate sandbox: sees the agent's files, not its keys)</span>
              </span>
            </label>
            <label className="check">
              <input type="checkbox" checked={f.exec_enabled} onChange={set("exec_enabled")} />
              <span>
                Shell commands (exec){" "}
                <span className="muted small">
                  (inside the agent's own container: a user could get it to show the agent's API key. Only for people
                  you trust.)
                </span>
              </span>
            </label>
          </section>
          <div className="row end gap">
            <button type="button" className="btn ghost" onClick={() => setCreating(false)} disabled={busy}>
              Cancel
            </button>
            <button className="btn primary" disabled={busy}>
              {busy ? "Creating…" : "Create link"}
            </button>
          </div>
        </form>
      )}

      <h2 style={{ marginTop: 24 }}>Links</h2>
      {data === null ? (
        <p className="muted">Loading…</p>
      ) : data.invites.length === 0 ? (
        <p className="muted">No invite links yet.</p>
      ) : (
        <div className="invite-list">
          {data.invites.map((inv) => (
            <div key={inv.id} className={`card invite ${inv.state === "active" ? "" : "inactive"}`}>
              <div className="row between wrap gap">
                <div>
                  <strong>{inv.label || "Invite"}</strong>{" "}
                  <span className={`badge invite-${inv.state.replace(" ", "-")}`}>{inv.state}</span>
                  <div className="small muted">
                    {inv.used} of {inv.max_agents} agents created
                    {inv.expires_at ? ` · ${inv.state === "expired" ? "expired" : "expires"} ${fmtTime(inv.expires_at)}` : " · no expiry"}
                    {inv.settings.model ? ` · ${inv.settings.provider}/${inv.settings.model}` : ""}
                    {(() => {
                      const tools = [
                        inv.settings.self_publish !== false && "websites",
                        inv.settings.python && "Python",
                        inv.settings.exec_enabled && "shell",
                      ].filter(Boolean);
                      return tools.length ? ` · tools: ${tools.join(", ")}` : " · no tools";
                    })()}
                  </div>
                </div>
                <div className="row gap-sm actions">
                  {inv.state !== "disabled" ? (
                    <button className="btn sm" onClick={() => act(inv, { disabled: true })}>
                      Disable
                    </button>
                  ) : (
                    <button className="btn sm" onClick={() => act(inv, { disabled: false })}>
                      Enable
                    </button>
                  )}
                  <button
                    className="btn sm"
                    onClick={() => {
                      const v = prompt("How many agents in total can this link create?", String(inv.max_agents));
                      if (v) act(inv, { max_agents: Number(v) });
                    }}
                  >
                    Change limit
                  </button>
                  <button
                    className="btn sm"
                    onClick={() => {
                      const v = prompt("Valid for how many more days from now? (0 = no expiry)", "14");
                      if (v !== null && v !== "") act(inv, { expires_days: Number(v) });
                    }}
                  >
                    Expiry…
                  </button>
                  <button className="btn sm danger-ghost" onClick={() => act(inv, "delete")}>
                    Delete
                  </button>
                </div>
              </div>
              <div className="invite-link">
                <code dir="ltr">{inv.link}</code>
                <button className="btn sm" onClick={() => copy(inv)}>
                  <Icon name={copied === inv.id ? "check" : "copy"} size={14} /> {copied === inv.id ? "Copied" : "Copy"}
                </button>
              </div>
            </div>
          ))}
        </div>
      )}
      {data && !data.portal_url && (
        <p className="small muted">Set the portal address above to copy whole links; until then they start at the portal's path.</p>
      )}
    </>
  );
}
