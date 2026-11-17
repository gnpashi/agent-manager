// Your account: change the password, download everything, delete the account.
import { FormEvent, useState } from "react";
import { BASE } from "../api";
import { ErrorBox, Field } from "../components";
import { friendly } from "../friendly";
import { t } from "../i18n";
import { Icon } from "../icons";
import { Me, call } from "./portalApi";

const serverMsg = (e: unknown) => {
  const msg = (e as Error).message;
  return t(msg) !== msg ? t(msg) : friendly(msg);
};

export default function Account({ me, onBack, onChanged, onDeleted }: { me: Me; onBack: () => void; onChanged: () => void; onDeleted: () => void }) {
  return (
    <div className="card myspace account">
      <div className="myspace-head">
        <button className="btn sm" onClick={onBack}>
          <Icon name="chat" size={16} /> {t("Back to chat")}
        </button>
        <h2 className="account-title">{t("My account")}</h2>
      </div>
      <div className="myspace-body account-body">
        <p className="muted">
          {me.name ? `${me.name} · ` : ""}
          <span dir="ltr">{me.email}</span>
        </p>
        <PasswordForm hasPassword={me.has_password} onDone={onChanged} />
        <section className="account-section">
          <h3>{t("Download my data")}</h3>
          <p className="muted small">
            {t("One zip file with your conversations, the files you and your assistant exchanged, and your assistant's files, memory and website.")}
          </p>
          <a className="btn" href={`${BASE}/api/portal/export`} download>
            <Icon name="download" size={16} /> {t("Download")}
          </a>
        </section>
        <DeleteAccount me={me} onDeleted={onDeleted} />
      </div>
    </div>
  );
}

function PasswordForm({ hasPassword, onDone }: { hasPassword: boolean; onDone: () => void }) {
  const [current, setCurrent] = useState("");
  const [next, setNext] = useState("");
  const [again, setAgain] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [done, setDone] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setDone(false);
    if (next.length < 8) return setError(t("Use a password of at least 8 characters."));
    if (next !== again) return setError(t("The passwords don't match."));
    setBusy(true);
    try {
      await call("POST", "/password", { current: hasPassword ? current : undefined, new: next });
      setCurrent("");
      setNext("");
      setAgain("");
      setDone(true);
      onDone();
    } catch (err) {
      setError(serverMsg(err));
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="account-section form" onSubmit={submit} noValidate>
      <h3>{hasPassword ? t("Change password") : t("Set a password")}</h3>
      {!hasPassword && <p className="muted small">{t("You sign in with Google. You can also set a password to sign in with your email.")}</p>}
      {hasPassword && (
        <Field label={t("Current password")}>
          <input type="password" value={current} onChange={(e) => setCurrent(e.target.value)} autoComplete="current-password" />
        </Field>
      )}
      <Field label={t("New password")} hint={t("At least 8 characters")}>
        <input type="password" value={next} onChange={(e) => setNext(e.target.value)} autoComplete="new-password" />
      </Field>
      <Field label={t("Repeat password")}>
        <input type="password" value={again} onChange={(e) => setAgain(e.target.value)} autoComplete="new-password" />
      </Field>
      <ErrorBox error={error} />
      {done && <div className="info">{t("Password saved. Other devices were signed out.")}</div>}
      <div>
        <button className="btn primary" disabled={busy}>
          {busy ? "…" : t("Save password")}
        </button>
      </div>
    </form>
  );
}

function DeleteAccount({ me, onDeleted }: { me: Me; onDeleted: () => void }) {
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await call("POST", "/delete-account", me.has_password ? { password: value } : { confirm: value.trim() });
      onDeleted();
    } catch (err) {
      setError(serverMsg(err));
      setBusy(false);
    }
  }

  return (
    <section className="account-section danger-zone">
      <h3>{t("Delete my account")}</h3>
      <p className="muted small">
        {t("Deletes your account, your assistants, all conversations, files, memory and websites. This can't be undone. Download your data first if you want to keep it.")}
      </p>
      {!open ? (
        <div>
          <button className="btn danger" onClick={() => setOpen(true)}>
            {t("Delete my account…")}
          </button>
        </div>
      ) : (
        <form className="form" onSubmit={submit} noValidate>
          <Field label={me.has_password ? t("Your password, to confirm") : t("Type your email to confirm")}>
            {me.has_password ? (
              <input type="password" value={value} onChange={(e) => setValue(e.target.value)} autoComplete="current-password" />
            ) : (
              <input type="email" dir="ltr" value={value} onChange={(e) => setValue(e.target.value)} placeholder={me.email} autoCapitalize="none" />
            )}
          </Field>
          <ErrorBox error={error} />
          <div className="row gap">
            <button className="btn danger" disabled={busy || !value}>
              {busy ? "…" : t("Delete everything")}
            </button>
            <button type="button" className="btn ghost" onClick={() => setOpen(false)}>
              {t("Cancel")}
            </button>
          </div>
        </form>
      )}
    </section>
  );
}
