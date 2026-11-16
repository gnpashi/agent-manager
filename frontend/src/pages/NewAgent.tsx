import { FormEvent, useEffect, useState } from "react";
import { Link, useNavigate } from "react-router-dom";
import { Meta, api } from "../api";
import { ErrorBox, Field } from "../components";
import { Icon } from "../icons";
import {
  Errors,
  checkAllowFrom,
  checkCpus,
  checkMem,
  checkName,
  checkToken,
  clean,
  focusFirstError,
  normalizeName,
  required,
} from "../validate";

export default function NewAgent() {
  const nav = useNavigate();
  const [meta, setMeta] = useState<Meta | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [errors, setErrors] = useState<Errors>({});
  const [busy, setBusy] = useState(false);
  const [showAdvanced, setShowAdvanced] = useState(false);
  const [useTelegram, setUseTelegram] = useState(false);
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
    let value: string | boolean = e.target.type === "checkbox" ? (e.target as HTMLInputElement).checked : e.target.value;
    if (k === "name" && typeof value === "string") value = normalizeName(value);
    setF((p) => ({ ...p, [k]: value }));
    if (errors[k]) setErrors(({ [k]: _, ...rest }) => rest); // clear the message once the user edits the field
  };

  function onProvider(e: React.ChangeEvent<HTMLSelectElement>) {
    const p = meta?.providers.find((x) => x.id === e.target.value);
    setF((prev) => ({ ...prev, provider: e.target.value, model: p?.default_model ?? prev.model }));
  }

  function validate(): Errors {
    return clean({
      name: checkName(f.name),
      model: required(f.model, "Enter the model name."),
      api_key: f.provider === "ollama" ? "" : required(f.api_key, "Paste the API key for this provider."),
      telegram_token: useTelegram ? checkToken(f.telegram_token) : "",
      allow_from: useTelegram ? checkAllowFrom(f.allow_from) : "",
      mem_limit: checkMem(f.mem_limit),
      cpus: checkCpus(f.cpus),
    });
  }

  async function submit(e: FormEvent) {
    e.preventDefault();
    const errs = validate();
    setErrors(errs);
    if (Object.keys(errs).length) {
      if (errs.mem_limit || errs.cpus) setShowAdvanced(true);
      setError(`Please fix ${Object.keys(errs).length === 1 ? "the highlighted field" : "the highlighted fields"}.`);
      focusFirstError();
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const a = await api.create({
        name: f.name.trim(),
        description: f.description,
        provider: f.provider,
        model: f.model.trim(),
        api_key: f.api_key.trim(),
        api_base: f.api_base.trim(),
        telegram_token: useTelegram ? f.telegram_token.trim() : "",
        allow_from: useTelegram ? f.allow_from.split(/[\s,]+/).filter(Boolean) : [],
        exec_enabled: f.exec_enabled,
        mem_limit: f.mem_limit.trim().toLowerCase() || null,
        cpus: f.cpus ? Number(f.cpus) : null,
      });
      nav(`/agents/${a.id}`);
    } catch (err) {
      const msg = (err as Error).message;
      // Point server-side complaints at the right field when we can tell.
      if (/name/i.test(msg) && /exists|name:/i.test(msg)) setErrors({ name: msg.replace(/^name:\s*/, "") });
      else if (/token/i.test(msg)) setErrors({ telegram_token: msg });
      setError(msg);
      setBusy(false);
      focusFirstError();
    }
  }

  return (
    <>
      <div className="page-head">
        <Link to="/" className="muted small">
          <Icon name="back" size={14} /> Agents
        </Link>
        <h1>New agent</h1>
      </div>
      <form className="card form" onSubmit={submit} noValidate>
        <section>
          <h3>1. Basics</h3>
          <div className="grid-2">
            <Field label="Name" hint="Lowercase letters, digits and dashes (3–32)." error={errors.name}>
              <input value={f.name} onChange={set("name")} placeholder="support-bot" autoCapitalize="none" autoCorrect="off" />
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
            <Field label="Model" error={errors.model}>
              <input value={f.model} onChange={set("model")} className="mono" autoCapitalize="none" autoCorrect="off" />
            </Field>
          </div>
          <Field label="API key" hint="Stored encrypted. Used only by this agent." error={errors.api_key}>
            <input type="password" value={f.api_key} onChange={set("api_key")} autoComplete="off" className="mono" />
          </Field>
        </section>

        <section>
          <h3>3. How to talk to it</h3>
          <p className="muted small" style={{ margin: 0 }}>
            Users chat with the agent in the user portal once you assign it to them (Users page). You can also connect a Telegram bot, now or later.
          </p>
          <label className="check">
            <input type="checkbox" checked={useTelegram} onChange={(e) => setUseTelegram(e.target.checked)} />
            <span>Also connect a Telegram bot</span>
          </label>
          {useTelegram && (
            <>
              <Field
                label="Bot token"
                error={errors.telegram_token}
                hint={
                  <>
                    Create a bot with <span className="mono">@BotFather</span> → <span className="mono">/newbot</span>. Each agent needs its own bot.
                  </>
                }
              >
                <input type="password" value={f.telegram_token} onChange={set("telegram_token")} autoComplete="off" className="mono" placeholder="123456789:AA…" />
              </Field>
              <Field
                label="Allowed Telegram users"
                error={errors.allow_from}
                hint={
                  <>
                    Numeric user IDs or usernames, comma or space separated. The bot ignores everyone else. Get your ID from{" "}
                    <span className="mono">@userinfobot</span>.
                  </>
                }
              >
                <input value={f.allow_from} onChange={set("allow_from")} placeholder="123456789, @alice" autoCapitalize="none" autoCorrect="off" />
              </Field>
            </>
          )}
        </section>

        <section>
          <button type="button" className="link" onClick={() => setShowAdvanced((v) => !v)}>
            <Icon name={showAdvanced ? "chevronDown" : "chevronRight"} size={14} /> Advanced
          </button>
          {showAdvanced && (
            <div className="advanced">
              <Field label="API base URL (optional)" hint="Override the provider endpoint, e.g. for a proxy or self-hosted Ollama.">
                <input value={f.api_base} onChange={set("api_base")} placeholder="https://…" className="mono" autoCapitalize="none" />
              </Field>
              <div className="grid-2">
                <Field label="Memory limit" hint={`Default ${meta?.default_mem_limit ?? ""}`} error={errors.mem_limit}>
                  <input value={f.mem_limit} onChange={set("mem_limit")} placeholder={meta?.default_mem_limit} />
                </Field>
                <Field label="CPUs" hint={`Default ${meta?.default_cpus ?? ""}`} error={errors.cpus}>
                  <input value={f.cpus} onChange={set("cpus")} placeholder={String(meta?.default_cpus ?? "")} inputMode="decimal" />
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
            {busy ? "Creating… (checking the bot with Telegram)" : "Create agent"}
          </button>
        </div>
      </form>
    </>
  );
}
