import { FormEvent, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Meta, api } from "../api";
import { ErrorBox, Field } from "../components";

export default function NewAgent() {
  const nav = useNavigate();
  const [meta, setMeta] = useState<Meta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [f, setF] = useState({
    name: "",
    description: "",
    provider: "deepseek",
    model: "deepseek-chat",
    api_key: "",
    api_base: "",
    telegram_token: "",
    allow_from: "",
    exec_enabled: false,
    mem_limit: "",
    cpus: "",
  });

  useEffect(() => {
    api.meta().then(setMeta).catch((e) => setError(e.message));
  }, []);

  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement | HTMLTextAreaElement>) => {
    const value = e.target.type === "checkbox" ? (e.target as HTMLInputElement).checked : e.target.value;
    setF((p) => ({ ...p, [k]: value }));
  };

  function onProvider(e: React.ChangeEvent<HTMLSelectElement>) {
    const p = meta?.providers.find((x) => x.id === e.target.value);
    setF((prev) => ({ ...prev, provider: e.target.value, model: p?.default_model ?? prev.model }));
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError(null);
    try {
      const a = await api.create({
        name: f.name.trim().toLowerCase(),
        description: f.description,
        provider: f.provider,
        model: f.model,
        api_key: f.api_key,
        api_base: f.api_base,
        telegram_token: f.telegram_token.trim(),
        allow_from: f.allow_from.split(/[\s,]+/).filter(Boolean),
        exec_enabled: f.exec_enabled,
        mem_limit: f.mem_limit || null,
        cpus: f.cpus ? Number(f.cpus) : null,
      });
      nav(`/agents/${a.id}`);
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  }

  return (
    <>
      <div className="page-head">
        <Link to="/" className="muted small">
          ← Agents
        </Link>
        <h1>New agent</h1>
      </div>
      <form className="card form" onSubmit={submit}>
        <section>
          <h3>1. Basics</h3>
          <div className="grid-2">
            <Field label="Name" hint="Lowercase letters, digits and dashes (3–32).">
              <input value={f.name} onChange={set("name")} placeholder="support-bot" required pattern="[a-z0-9][a-z0-9-]{1,30}[a-z0-9]" />
            </Field>
            <Field label="Description (optional)">
              <input value={f.description} onChange={set("description")} placeholder="What this agent is for" />
            </Field>
          </div>
        </section>

        <section>
          <h3>2. Model</h3>
          <div className="grid-2">
            <Field label="Provider">
              <select value={f.provider} onChange={onProvider}>
                {meta?.providers.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Model">
              <input value={f.model} onChange={set("model")} required className="mono" />
            </Field>
          </div>
          <Field label="API key" hint="Stored encrypted. Used only by this agent.">
            <input type="password" value={f.api_key} onChange={set("api_key")} required={f.provider !== "ollama"} autoComplete="off" className="mono" />
          </Field>
        </section>

        <section>
          <h3>3. Telegram</h3>
          <Field
            label="Bot token"
            hint={
              <>
                Create a bot with <span className="mono">@BotFather</span> → <span className="mono">/newbot</span>. Each agent needs its own bot.
              </>
            }
          >
            <input type="password" value={f.telegram_token} onChange={set("telegram_token")} required autoComplete="off" className="mono" placeholder="123456789:AA…" />
          </Field>
          <Field
            label="Allowed Telegram users"
            hint={
              <>
                Numeric user IDs or usernames, comma or space separated. The bot ignores everyone else. Get your ID from{" "}
                <span className="mono">@userinfobot</span>.
              </>
            }
          >
            <input value={f.allow_from} onChange={set("allow_from")} required placeholder="123456789, @alice" />
          </Field>
        </section>

        <section>
          <button type="button" className="link" onClick={() => setShowAdvanced((v) => !v)}>
            {showAdvanced ? "▾" : "▸"} Advanced
          </button>
          {showAdvanced && (
            <div className="advanced">
              <Field label="API base URL (optional)" hint="Override the provider endpoint, e.g. for a proxy or self-hosted Ollama.">
                <input value={f.api_base} onChange={set("api_base")} placeholder="https://…" className="mono" />
              </Field>
              <div className="grid-2">
                <Field label="Memory limit" hint={`Default ${meta?.default_mem_limit ?? ""}`}>
                  <input value={f.mem_limit} onChange={set("mem_limit")} placeholder={meta?.default_mem_limit} pattern="\d+[mg]" />
                </Field>
                <Field label="CPUs" hint={`Default ${meta?.default_cpus ?? ""}`}>
                  <input value={f.cpus} onChange={set("cpus")} placeholder={String(meta?.default_cpus ?? "")} type="number" step="0.1" min="0.1" max="4" />
                </Field>
              </div>
              <label className="check">
                <input type="checkbox" checked={f.exec_enabled} onChange={set("exec_enabled")} />
                <span>
                  Enable shell <span className="mono">exec</span> tool <span className="muted">(lets the agent run commands inside its container)</span>
                </span>
              </label>
            </div>
          )}
        </section>

        <ErrorBox error={error} />
        <div className="row end">
          <Link to="/" className="btn ghost">
            Cancel
          </Link>
          <button className="btn primary" disabled={busy}>
            {busy ? "Creating…" : "Create agent"}
          </button>
        </div>
      </form>
    </>
  );
}
