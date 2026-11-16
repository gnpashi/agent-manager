import { FormEvent, useCallback, useEffect, useState } from "react";
import { ApiError, BASE } from "../api";
import { DisplayButton, ErrorBox, Field, InstallButton } from "../components";
import Chat, { ChatAgent } from "../pages/Chat";
import { Icon } from "../icons";

type Me = {
  email: string;
  name: string;
  status: "pending" | "approved" | "disabled";
  agent: (ChatAgent & { description: string }) | null;
  session_prefix: string;
};

async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${BASE}/api/portal${path}`, {
    method,
    credentials: "same-origin",
    headers: { "X-Requested-With": "agent-manager", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data?.detail ?? res.statusText;
    if (Array.isArray(msg)) msg = msg.map((d: { msg: string }) => d.msg).join("; ");
    throw new ApiError(res.status, String(msg));
  }
  return data as T;
}

export default function PortalApp() {
  const [me, setMe] = useState<Me | null | undefined>(undefined);

  const refresh = useCallback(() => {
    call<Me>("GET", "/me")
      .then(setMe)
      .catch(() => setMe(null));
  }, []);

  useEffect(() => {
    refresh();
    const onUnauth = () => setMe(null);
    window.addEventListener("am:unauthorized", onUnauth);
    return () => window.removeEventListener("am:unauthorized", onUnauth);
  }, [refresh]);

  // While waiting for approval or an agent, check every 30s so the page updates by itself.
  useEffect(() => {
    if (!me || (me.status === "approved" && me.agent)) return;
    const t = setInterval(refresh, 30_000);
    return () => clearInterval(t);
  }, [me, refresh]);

  if (me === undefined) return <div className="center muted">Loading…</div>;
  if (me === null) return <Auth onLoggedIn={setMe} />;

  const logout = () => call("POST", "/logout").finally(() => setMe(null));

  return (
    <div className="portal">
      <header className="topbar">
        <span className="brand">
          <Icon name="logo" className="icon logo" /> {me.agent?.name ?? document.title}
        </span>
        <div className="topbar-right">
          <InstallButton />
          <DisplayButton />
          <span className="muted hide-phone">{me.email}</span>
          <button className="btn ghost sm" onClick={logout}>
            Log out
          </button>
        </div>
      </header>
      <main className="portal-main">
        {me.status === "pending" ? (
          <Notice title="Thanks for signing up!" refresh={refresh}>
            Your account is waiting for approval. This page will update by itself once you're approved.
          </Notice>
        ) : me.status === "disabled" ? (
          <Notice title="Account disabled">This account has been disabled.</Notice>
        ) : !me.agent ? (
          <Notice title="You're approved" refresh={refresh}>
            Your assistant is being set up. This page will update by itself when it's ready.
          </Notice>
        ) : (
          <Chat agent={me.agent} sessionPrefix={me.session_prefix} defaultSession={`${me.session_prefix}main`} />
        )}
      </main>
    </div>
  );
}

function Notice({ title, children, refresh }: { title: string; children: React.ReactNode; refresh?: () => void }) {
  return (
    <div className="card empty">
      <h2>{title}</h2>
      <p className="muted">{children}</p>
      {refresh && (
        <button className="btn" onClick={refresh}>
          Check now
        </button>
      )}
    </div>
  );
}

function Auth({ onLoggedIn }: { onLoggedIn: (m: Me) => void }) {
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [password2, setPassword2] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]{2,}$/.test(email.trim())) return setError("Enter a valid email address.");
    if (mode === "signup") {
      if (password.length < 8) return setError("Use a password of at least 8 characters.");
      if (password !== password2) return setError("The passwords don't match.");
    }
    setBusy(true);
    try {
      if (mode === "signup") {
        await call("POST", "/register", { email: email.trim(), name: name.trim(), password });
      }
      onLoggedIn(await call<Me>("POST", "/login", { email: email.trim(), password }));
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="center">
      <form className="card login" onSubmit={submit} noValidate>
        <h1>
          <Icon name="logo" className="icon logo" /> {document.title}
        </h1>
        <div className="seg">
          <button type="button" className={mode === "login" ? "active" : ""} onClick={() => setMode("login")}>
            Log in
          </button>
          <button type="button" className={mode === "signup" ? "active" : ""} onClick={() => setMode("signup")}>
            Create account
          </button>
        </div>
        {mode === "signup" && (
          <Field label="Your name">
            <input value={name} onChange={(e) => setName(e.target.value)} autoComplete="name" />
          </Field>
        )}
        <Field label="Email">
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" autoCapitalize="none" />
        </Field>
        <Field label="Password" hint={mode === "signup" ? "At least 8 characters." : undefined}>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete={mode === "signup" ? "new-password" : "current-password"}
          />
        </Field>
        {mode === "signup" && (
          <Field label="Repeat password">
            <input type="password" value={password2} onChange={(e) => setPassword2(e.target.value)} autoComplete="new-password" />
          </Field>
        )}
        <ErrorBox error={error} />
        {info && <div className="info">{info}</div>}
        <button className="btn primary block" disabled={busy}>
          {busy ? "…" : mode === "signup" ? "Create account" : "Log in"}
        </button>
        {mode === "signup" && <p className="muted small">New accounts are approved by the administrator before they can chat.</p>}
      </form>
    </div>
  );
}
