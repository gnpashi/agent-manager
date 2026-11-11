import { useEffect, useState } from "react";
import { AlertSettings, api } from "../api";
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
    </>
  );
}
