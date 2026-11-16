import { useEffect, useMemo, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Agent, BatchResult, Meta, api } from "../api";
import { ErrorBox, Field } from "../components";
import { Icon } from "../icons";

const TOKEN_RE = /^\d{5,}:[A-Za-z0-9_-]{30,}$/;

type Line = { line: number; name: string; telegram_token: string; raw: string };

// One agent per line: "name" (web chat only), "TOKEN" (Telegram bot) or "name TOKEN".
// Anything that looks like "123:ABC" is treated as a token, so a typo still gets checked.
function parseLines(text: string): Line[] {
  const out: Line[] = [];
  text.split("\n").forEach((raw, i) => {
    const parts = raw.split(/[\s,;]+/).filter(Boolean);
    if (parts.length === 0 || raw.trim().startsWith("#")) return;
    const token = parts.find((p) => TOKEN_RE.test(p) || /^\d+:/.test(p)) ?? "";
    const name = parts.find((p) => p !== token) ?? "";
    out.push({ line: i + 1, name: name.toLowerCase(), telegram_token: token, raw });
  });
  return out;
}

export default function BatchPage() {
  const nav = useNavigate();
  const [meta, setMeta] = useState<Meta | null>(null);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [templateId, setTemplateId] = useState("");
  const [f, setF] = useState({
    provider: "deepseek",
    model: "deepseek-chat",
    api_key: "",
    allow_from: "",
    description: "",
    name_prefix: "agent",
  });
  const [copyPersona, setCopyPersona] = useState(true);
  const [copyMemory, setCopyMemory] = useState(false);
  const [tokens, setTokens] = useState("");
  const [result, setResult] = useState<BatchResult | null>(null);
  const [checkedKey, setCheckedKey] = useState("");
  const [busy, setBusy] = useState<"check" | "create" | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.meta().then(setMeta).catch((e) => setError(e.message));
    api.agents().then(setAgents).catch(() => {});
  }, []);

  const template = agents.find((a) => a.id === templateId) ?? null;
  const lines = useMemo(() => parseLines(tokens), [tokens]);

  function body(dryRun: boolean) {
    return {
      dry_run: dryRun,
      template_agent_id: templateId || null,
      provider: f.provider || null,
      model: f.model || null,
      api_key: f.api_key,
      allow_from: f.allow_from.split(/[\s,]+/).filter(Boolean),
      description: f.description,
      name_prefix: f.name_prefix || "agent",
      copy_persona: Boolean(template) && copyPersona,
      copy_memory: Boolean(template) && copyMemory,
      items: lines.map(({ line, name, telegram_token }) => ({ line, name, telegram_token })),
    };
  }
  // The Create button only applies to exactly what was last checked.
  const currentKey = JSON.stringify(body(true));
  const canCreate = result?.ok && checkedKey === currentKey && busy === null;

  async function check() {
    setBusy("check");
    setError(null);
    try {
      setResult(await api.batch(body(true)));
      setCheckedKey(currentKey);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function create() {
    setBusy("create");
    setError(null);
    try {
      const r = await api.batch(body(false));
      setResult(r);
      if (r.ok) nav("/");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const set = (k: keyof typeof f) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setF((p) => ({ ...p, [k]: e.target.value }));

  function pickTemplate(id: string) {
    setTemplateId(id);
    const t = agents.find((a) => a.id === id);
    // With a template, empty fields mean "same as template".
    setF((p) => (t ? { ...p, provider: "", model: "", api_key: "", allow_from: "" } : { ...p, provider: "deepseek", model: "deepseek-chat" }));
  }

  const rowsByLine = new Map(result?.items.map((r) => [r.line, r]) ?? []);

  return (
    <>
      <div className="page-head">
        <Link to="/" className="muted small">
          <Icon name="back" size={14} /> Agents
        </Link>
        <h1>Create agents in bulk</h1>
        <p className="muted">
          One agent per line. Write just a <span className="mono">name</span> for an agent you'll talk to on this site,
          or add a Telegram bot token (from <span className="mono">@BotFather</span> → <span className="mono">/newbot</span>
          , one bot per agent): <span className="mono">name token</span>, or only the token and the name comes from the
          bot's username.
        </p>
      </div>

      <div className="card form">
        <section>
          <h3>1. Settings</h3>
          <Field label="Copy settings from (optional)" hint="Model, API key, allowed users and resources of an existing agent.">
            <select value={templateId} onChange={(e) => pickTemplate(e.target.value)}>
              <option value="">No template: enter settings below</option>
              {agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name} ({a.provider}/{a.model})
                </option>
              ))}
            </select>
          </Field>
          {template && (
            <div className="check-row">
              <label className="check">
                <input type="checkbox" checked={copyPersona} onChange={(e) => setCopyPersona(e.target.checked)} />
                <span>Copy persona from {template.name}</span>
              </label>
              <label className="check">
                <input type="checkbox" checked={copyMemory} onChange={(e) => setCopyMemory(e.target.checked)} />
                <span>Copy memory</span>
              </label>
            </div>
          )}
          <div className="grid-2">
            <Field label="Provider">
              <select value={f.provider} onChange={set("provider")}>
                {template && <option value="">Same as {template.name} ({template.provider})</option>}
                {meta?.providers.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.label}
                  </option>
                ))}
              </select>
            </Field>
            <Field label="Model">
              <input value={f.model} onChange={set("model")} className="mono" placeholder={template?.model ?? ""} required={!template} />
            </Field>
          </div>
          <div className="grid-2">
            <Field label="API key" hint={template ? `Empty = same key as ${template.name}` : "Shared by all agents in this batch."}>
              <input type="password" value={f.api_key} onChange={set("api_key")} className="mono" autoComplete="off" />
            </Field>
            <Field
              label="Allowed Telegram users"
              hint={template ? `Empty = ${template.allow_from.join(", ") || "none"}` : "Needed only for lines with a bot token. IDs or @usernames."}
            >
              <input value={f.allow_from} onChange={set("allow_from")} placeholder={template ? template.allow_from.join(", ") : "123456789, @alice"} />
            </Field>
          </div>
          <div className="grid-2">
            <Field label="Description (optional)">
              <input value={f.description} onChange={set("description")} />
            </Field>
            <Field label="Name prefix" hint="Used when a bot's username can't become a name: prefix-1, prefix-2…">
              <input value={f.name_prefix} onChange={set("name_prefix")} pattern="[a-z][a-z0-9-]{0,20}" />
            </Field>
          </div>
        </section>

        <section>
          <h3>2. Agents ({lines.length})</h3>
          <textarea
            className="mono tokens"
            value={tokens}
            onChange={(e) => setTokens(e.target.value)}
            spellCheck={false}
            placeholder={"research-helper\nwriter\nsupport-bot 555555555:AAE…\n987654321:AAF…"}
          />
        </section>

        {result && (result.error || result.items.length > 0) && (
          <section>
            <h3>3. Check</h3>
            {result.error && <div className={result.ok ? "info" : "alert"}>{result.error}</div>}
            {result.items.length > 0 && (
              <table className="table">
                <thead>
                  <tr>
                    <th>Line</th>
                    <th>Agent name</th>
                    <th>Bot</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {lines.map((l) => {
                    const r = rowsByLine.get(l.line);
                    return (
                      <tr key={l.line}>
                        <td className="small muted">{l.line}</td>
                        <td className="mono small">{r?.name || "—"}</td>
                        <td className="small">{r?.bot_username ? `@${r.bot_username}` : l.telegram_token ? "—" : <span className="muted">web chat only</span>}</td>
                        <td className={`small ${r?.error ? "error-text" : "ok"}`}>{r ? r.error || "OK" : "not checked"}</td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            )}
            {result.ok && result.copied_files.length > 0 && (
              <p className="small muted">Will copy: {result.copied_files.map((x) => x.replace("workspace/", "")).join(", ")}</p>
            )}
          </section>
        )}

        <ErrorBox error={error} />
        <div className="row end">
          <Link to="/" className="btn ghost">
            Cancel
          </Link>
          <button className="btn" onClick={check} disabled={busy !== null || lines.length === 0}>
            {busy === "check" ? "Checking…" : "Check"}
          </button>
          <button className="btn primary" onClick={create} disabled={!canCreate}>
            {busy === "create" ? "Creating…" : `Create ${lines.length} agent${lines.length === 1 ? "" : "s"}`}
          </button>
        </div>
        {result?.ok && checkedKey !== currentKey && <p className="small muted right">Something changed since the check. Check again.</p>}
        {!canCreate && busy === null && !(result?.ok && checkedKey !== currentKey) && (
          <p className="small muted right">
            {lines.length === 0
              ? "Add at least one line to continue."
              : !result || checkedKey !== currentKey
                ? "Click Check first. Create is enabled once every line passes."
                : "Fix the lines marked in red, then Check again."}
          </p>
        )}
      </div>
    </>
  );
}
