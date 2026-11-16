import { useEffect, useState } from "react";
import { AlertSettings, NetlifySettings, VoiceSettings, api } from "../api";
import { ErrorBox, Field } from "../components";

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
            <input
              type="password"
              value={token}
              onChange={(e) => setToken(e.target.value)}
              autoComplete="off"
              className="mono"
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
          <input type="password" value={token} onChange={(e) => setToken(e.target.value)} autoComplete="off" className="mono" />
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
          <input type="password" value={key} onChange={(e) => setKey(e.target.value)} autoComplete="off" className="mono" placeholder="gsk_…" />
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
