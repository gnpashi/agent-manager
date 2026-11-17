import { useEffect, useState } from "react";
import { AlertSettings, EmailSettings, GoogleSettings, NetlifySettings, VoiceSettings, api } from "../api";
import { ErrorBox, Field, SecretInput } from "../components";

export default function SettingsPage() {
  const [cfg, setCfg] = useState<AlertSettings | null>(null);
  const [token, setToken] = useState("");
  const [chatId, setChatId] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);

  useEffect(() => {
    api
      .alerts()
      .then((c) => {
        setCfg(c);
        setChatId(c.chat_id);
        setEnabled(c.enabled);
      })
      .catch((e) => setError(e.message));
  }, []);

  async function run(name: string, fn: () => Promise<void>) {
    setBusy(name);
    setError(null);
    setInfo(null);
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const save = () =>
    run("save", async () => {
      const c = await api.saveAlerts({ token: token || undefined, chat_id: chatId, enabled });
      setCfg(c);
      setToken("");
      setInfo("Saved.");
    });

  const detect = () =>
    run("detect", async () => {
      const r = await api.detectChat(token || undefined);
      setChatId(r.chat_id);
      setInfo(`Found chat${r.name ? ` with ${r.name}` : ""}: ${r.chat_id}. Click Save to keep it.`);
    });

  const test = () =>
    run("test", async () => {
      await api.testAlert({ token: token || undefined, chat_id: chatId || undefined });
      setInfo("Test message sent. Check Telegram.");
    });

  const hasToken = Boolean(token || cfg?.token_masked);

  return (
    <>
      <div className="page-head">
        <h1>Settings</h1>
      </div>
      <div className="card form">
        <section>
          <h3>Telegram alerts</h3>
          <p className="muted small" style={{ margin: 0 }}>
            Get a Telegram message when an agent goes down, comes back, or an upgrade fails. Use a separate bot for
            alerts, not one of your agents' bots.
          </p>
          <ol className="steps small">
            <li>
              In Telegram, message <span className="mono">@BotFather</span>, send <span className="mono">/newbot</span>{" "}
              and paste the token below.
            </li>
            <li>Open the new bot and press <strong>Start</strong> (or send it any message).</li>
            <li>
              Click <strong>Detect</strong> to fill your chat ID, then <strong>Send test</strong> and <strong>Save</strong>.
            </li>
          </ol>
          <Field
            label="Alert bot token"
            hint={cfg?.token_masked ? `Current: ${cfg.token_masked}. Leave empty to keep it.` : undefined}
          >
            <SecretInput
              
              value={token}
              onChange={(e) => setToken(e.target.value)}
              placeholder="123456789:AA…"
            />
          </Field>
          <Field label="Your chat ID">
            <div className="row gap-sm">
              <input value={chatId} onChange={(e) => setChatId(e.target.value)} className="mono" placeholder="123456789" />
              <button type="button" className="btn" onClick={detect} disabled={!hasToken || busy !== null}>
                {busy === "detect" ? "…" : "Detect"}
              </button>
            </div>
          </Field>
          <label className="check">
            <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
            <span>Send alerts</span>
          </label>
        </section>
        <ErrorBox error={error} />
        {info && <div className="info">{info}</div>}
        <div className="row end">
          <button type="button" className="btn" onClick={test} disabled={!hasToken || !chatId || busy !== null}>
            {busy === "test" ? "Sending…" : "Send test"}
          </button>
          <button type="button" className="btn primary" onClick={save} disabled={busy !== null}>
            {busy === "save" ? "Saving…" : "Save"}
          </button>
        </div>
      </div>
      <NetlifySettingsCard />
      <VoiceSettingsCard />
      <EmailSettingsCard />
      <GoogleSettingsCard />
    </>
  );
}

function NetlifySettingsCard() {
  const [cfg, setCfg] = useState<NetlifySettings | null>(null);
  const [token, setToken] = useState("");
  const [prefix, setPrefix] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);

  useEffect(() => {
    api
      .netlify()
      .then((c) => {
        setCfg(c);
        setPrefix(c.prefix);
      })
      .catch((e) => setError(e.message));
  }, []);

  const validPrefix = /^([a-z0-9]([a-z0-9-]{0,28}[a-z0-9])?)?$/.test(prefix);

  async function save() {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      const c = await api.saveNetlify({ token: token || undefined, prefix });
      setCfg(c);
      setToken("");
      setInfo(c.account ? `Saved. Connected to Netlify as ${c.account.name || "your account"}.` : "Saved.");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Website publishing (Netlify)</h3>
        <p className="muted small" style={{ margin: 0 }}>
          Agents build websites in their <span className="mono">site/</span> folder and, when the user asks, publish
          them on Netlify, each as its own site (turn it on per agent in its Settings tab). The token stays here,
          encrypted; agents never see it.
        </p>
        <ol className="steps small">
          <li>
            In Netlify: <strong>User settings → Applications → Personal access tokens → New access token</strong>.
          </li>
          <li>Paste it below and choose a short prefix for the site names.</li>
        </ol>
        <Field
          label="Netlify personal access token"
          hint={cfg?.token_masked ? `Current: ${cfg.token_masked}. Leave empty to keep it.` : undefined}
        >
          <SecretInput  value={token} onChange={(e) => setToken(e.target.value)} />
        </Field>
        <Field
          label="Site name prefix"
          hint={
            <>
              Sites are named <span className="mono">{prefix || "prefix"}-&lt;agent-name&gt;.netlify.app</span>. Netlify names are
              global, so pick something unique to you.
            </>
          }
          error={validPrefix ? undefined : "Lowercase letters, digits and dashes only."}
        >
          <input value={prefix} onChange={(e) => setPrefix(e.target.value.toLowerCase())} placeholder="e.g. pashi" autoCapitalize="none" />
        </Field>
      </section>
      <ErrorBox error={error} />
      {info && <div className="info">{info}</div>}
      <div className="row end">
        <button className="btn primary" onClick={save} disabled={busy || !validPrefix}>
          {busy ? "Checking…" : "Save"}
        </button>
      </div>
    </div>
  );
}

function VoiceSettingsCard() {
  const [cfg, setCfg] = useState<VoiceSettings | null>(null);
  const [key, setKey] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);

  useEffect(() => {
    api.voiceSettings().then(setCfg).catch((e) => setError(e.message));
  }, []);

  async function save(value: string) {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      setCfg(await api.saveVoiceSettings(value));
      setKey("");
      setInfo(value ? "Saved. Voice messages are on: a microphone button appears in every chat." : "Removed. Voice messages are off.");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Voice messages (Groq)</h3>
        <p className="muted small" style={{ margin: 0 }}>
          With a key here, every user's chat gets a microphone button: the recording is transcribed with Whisper
          ({cfg?.model ?? "whisper-large-v3"}) and the agent receives the text. The recording stays on this server and can be
          played back in the chat. The key stays here, encrypted; agents never see it.
        </p>
        <ol className="steps small">
          <li>
            Create a key at <span className="mono">console.groq.com/keys</span> (there is a free tier).
          </li>
          <li>Paste it below and press Save. It's checked with Groq first.</li>
        </ol>
        <Field label="Groq API key" hint={cfg?.key_masked ? `Current: ${cfg.key_masked}. Voice messages are on.` : "Not set: voice messages are off."}>
          <SecretInput  value={key} onChange={(e) => setKey(e.target.value)} placeholder="gsk_…" />
        </Field>
      </section>
      <ErrorBox error={error} />
      {info && <div className="info">{info}</div>}
      <div className="row end gap">
        {cfg?.key_masked && (
          <button className="btn danger-ghost" onClick={() => save("")} disabled={busy}>
            Remove key
          </button>
        )}
        <button className="btn primary" onClick={() => save(key.trim())} disabled={busy || !key.trim()}>
          {busy ? "Checking…" : "Save"}
        </button>
      </div>
    </div>
  );
}

function EmailSettingsCard() {
  const [cfg, setCfg] = useState<EmailSettings | null>(null);
  const [form, setForm] = useState({ host: "", port: 587, username: "", from_addr: "", from_name: "", security: "starttls" as EmailSettings["security"] });
  const [password, setPassword] = useState("");
  const [testTo, setTestTo] = useState("");
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);

  useEffect(() => {
    api
      .emailSettings()
      .then((c) => {
        setCfg(c);
        setForm({ host: c.host, port: c.port, username: c.username, from_addr: c.from_addr, from_name: c.from_name, security: c.security });
      })
      .catch((e) => setError(e.message));
  }, []);
  const set = (k: keyof typeof form) => (e: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) =>
    setForm((f) => ({ ...f, [k]: k === "port" ? Number(e.target.value) || 0 : e.target.value }));

  // HTTP API (Resend) for servers whose host blocks the SMTP ports: HTTPS on 443,
  // the API key in the password field, no username.
  const http = form.security === "http";
  function setSecurity(e: React.ChangeEvent<HTMLSelectElement>) {
    const security = e.target.value as EmailSettings["security"];
    if (security === "http")
      setForm((f) => ({ ...f, security, port: 443, username: "", host: !f.host || f.host.startsWith("smtp.") ? "api.resend.com" : f.host }));
    else setForm((f) => ({ ...f, security, port: f.port === 443 ? (security === "ssl" ? 465 : 587) : f.port }));
  }

  function gmail() {
    setForm((f) => ({ ...f, host: "smtp.gmail.com", port: 587, security: "starttls", from_addr: f.from_addr || f.username, username: f.username || f.from_addr }));
  }

  async function run(name: string, fn: () => Promise<void>) {
    setBusy(name);
    setError(null);
    setInfo(null);
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  const save = () =>
    run("save", async () => {
      setCfg(await api.saveEmailSettings({ ...form, ...(password ? { password } : {}) }));
      setPassword("");
      setInfo("Saved. Send a test email to check it.");
    });
  const test = () =>
    run("test", async () => {
      await api.testEmail(testTo.trim());
      setInfo(`Sent. Check ${testTo.trim()} (and its spam folder).`);
    });
  const remove = () =>
    run("remove", async () => {
      const c = await api.saveEmailSettings({ host: "", username: "", from_addr: "", from_name: "", password: "" });
      setCfg(c);
      setForm({ host: "", port: 587, username: "", from_addr: "", from_name: "", security: "starttls" });
      setInfo("Removed. Password reset by email is off.");
    });

  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Email (password reset)</h3>
        <p className="muted small" style={{ margin: 0 }}>
          With an email account here, users who forgot their password get a link by email to choose a new one. The password
          stays here, encrypted.
        </p>
        <ol className="steps small">
          <li>
            Gmail: turn on 2-Step Verification, then create an app password at{" "}
            <span className="mono">myaccount.google.com/apppasswords</span>.{" "}
            <button type="button" className="link-btn" onClick={gmail}>
              Fill in Gmail's server
            </button>
          </li>
          <li>Enter your address and the 16-letter app password (not your Gmail password) and press Save.</li>
          <li>Send a test email.</li>
        </ol>
        <p className="muted small" style={{ margin: 0 }}>
          If your server's host blocks the SMTP ports (25/465/587), choose Security "HTTP API" and use a Resend API key; the
          from address must be on a domain verified in Resend.
        </p>
        <div className="grid-2">
          <Field label={http ? "API server" : "SMTP server"}>
            <input value={form.host} onChange={set("host")} placeholder={http ? "api.resend.com" : "smtp.gmail.com"} autoCapitalize="none" />
          </Field>
          <Field label="Port">
            <input type="number" value={form.port} onChange={set("port")} />
          </Field>
          {!http && (
            <Field label="Username">
              <input value={form.username} onChange={set("username")} placeholder="you@gmail.com" autoCapitalize="none" autoComplete="off" />
            </Field>
          )}
          <Field label={http ? "API key" : "Password / app password"} hint={cfg?.password_masked ? `Current: ${cfg.password_masked}. Leave empty to keep it.` : undefined}>
            <SecretInput value={password} onChange={(e) => setPassword(e.target.value)} />
          </Field>
          <Field label="From address">
            <input value={form.from_addr} onChange={set("from_addr")} placeholder="you@gmail.com" autoCapitalize="none" />
          </Field>
          <Field label="From name (optional)">
            <input value={form.from_name} onChange={set("from_name")} placeholder="My assistants" />
          </Field>
          <Field label="Security">
            <select value={form.security} onChange={setSecurity}>
              <option value="starttls">STARTTLS (port 587)</option>
              <option value="ssl">SSL/TLS (port 465)</option>
              <option value="none">None</option>
              <option value="http">HTTP API (Resend, port 443)</option>
            </select>
          </Field>
        </div>
      </section>
      <ErrorBox error={error} />
      {info && <div className="info">{info}</div>}
      <div className="row end gap wrap">
        {cfg?.configured && (
          <button className="btn danger-ghost" onClick={remove} disabled={busy !== null}>
            Remove
          </button>
        )}
        <button className="btn primary" onClick={save} disabled={busy !== null || !form.host || !form.from_addr}>
          {busy === "save" ? "Saving…" : "Save"}
        </button>
      </div>
      {cfg?.configured && (
        <div className="row gap wrap">
          <input
            type="email"
            value={testTo}
            onChange={(e) => setTestTo(e.target.value)}
            placeholder="Send a test to…"
            style={{ flex: 1, minWidth: 180 }}
            autoCapitalize="none"
          />
          <button className="btn" onClick={test} disabled={busy !== null || !testTo.includes("@")}>
            {busy === "test" ? "Sending…" : "Send test"}
          </button>
        </div>
      )}
    </div>
  );
}

function GoogleSettingsCard() {
  const [cfg, setCfg] = useState<GoogleSettings | null>(null);
  const [clientId, setClientId] = useState("");
  const [secret, setSecret] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);

  useEffect(() => {
    api
      .googleSettings()
      .then((c) => {
        setCfg(c);
        setClientId(c.client_id);
      })
      .catch((e) => setError(e.message));
  }, []);

  async function save(body: { client_id: string; client_secret?: string }, done: string) {
    setBusy(true);
    setError(null);
    setInfo(null);
    try {
      setCfg(await api.saveGoogleSettings(body));
      setSecret("");
      setInfo(done);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Sign in with Google</h3>
        <p className="muted small" style={{ margin: 0 }}>
          Adds a "Continue with Google" button to the user portal. New Google accounts wait for your approval like any
          sign-up (or are approved at once with an invite link).
        </p>
        {!cfg?.portal_url && (
          <div className="info">First set the portal's public address on the Invites page: Google needs it to send users back.</div>
        )}
        <ol className="steps small">
          <li>
            In <span className="mono">console.cloud.google.com</span>: APIs &amp; Services → OAuth consent screen (External),
            then Credentials → Create credentials → OAuth client ID → Web application.
          </li>
          <li>
            Under Authorized redirect URIs add:{" "}
            {cfg?.redirect_uri ? <span className="mono" style={{ overflowWrap: "anywhere" }}>{cfg.redirect_uri}</span> : "(the portal address first)"}
          </li>
          <li>Copy the client ID and client secret here.</li>
        </ol>
        <Field label="Client ID">
          <input value={clientId} onChange={(e) => setClientId(e.target.value)} placeholder="….apps.googleusercontent.com" autoCapitalize="none" autoComplete="off" />
        </Field>
        <Field label="Client secret" hint={cfg?.secret_masked ? `Current: ${cfg.secret_masked}. Leave empty to keep it.` : undefined}>
          <SecretInput value={secret} onChange={(e) => setSecret(e.target.value)} />
        </Field>
      </section>
      <ErrorBox error={error} />
      {info && <div className="info">{info}</div>}
      <div className="row end gap">
        {cfg?.client_id && (
          <button className="btn danger-ghost" onClick={() => save({ client_id: "", client_secret: "" }, "Removed. The Google button is gone.")} disabled={busy}>
            Remove
          </button>
        )}
        <button
          className="btn primary"
          onClick={() => save({ client_id: clientId.trim(), ...(secret.trim() ? { client_secret: secret.trim() } : {}) }, "Saved. The portal now shows \"Continue with Google\".")}
          disabled={busy || !clientId.trim() || (!secret.trim() && !cfg?.secret_masked)}
        >
          {busy ? "Saving…" : "Save"}
        </button>
      </div>
    </div>
  );
}
