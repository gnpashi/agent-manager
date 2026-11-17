import { FormEvent, useCallback, useEffect, useState } from "react";
import { ApiError, BASE } from "../api";
import { DisplayButton, ErrorBox, Field, InstallButton } from "../components";
import Chat, { ChatAgent } from "../pages/Chat";
import MySpace from "./MySpace";
import { Icon } from "../icons";
import { t } from "../i18n";
import { friendly } from "../friendly";

type Me = {
  email: string;
  name: string;
  status: "pending" | "approved" | "disabled";
  agents: (ChatAgent & { description: string })[];
  session_prefix: string;
};

const AGENT_KEY = "am-portal-agent";
function rememberedAgent(): string | null {
  // A notification link names the agent: ?agent=...&session=...
  const linked = new URLSearchParams(location.search).get("agent");
  if (linked) return linked;
  try {
    return localStorage.getItem(AGENT_KEY);
  } catch {
    return null;
  }
}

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
  const [agentId, setAgentId] = useState<string | null>(rememberedAgent);
  const [view, setView] = useState<"chat" | "space">("chat");
  useEffect(() => {
    if (!agentId) return;
    try {
      localStorage.setItem(AGENT_KEY, agentId);
    } catch {
      /* private mode */
    }
  }, [agentId]);
  useEffect(() => {
    // A tapped notification for another of the user's agents: switch to it
    // (the conversation is in the URL for the chat to pick up).
    const onOpen = (e: Event) => {
      const url = new URL((e as CustomEvent<string>).detail, location.href);
      const aid = url.searchParams.get("agent");
      if (!aid) return;
      setAgentId((cur) => {
        if (cur !== aid) history.replaceState(history.state, "", url.pathname + url.search);
        return aid;
      });
    };
    window.addEventListener("am:open-session", onOpen);
    return () => window.removeEventListener("am:open-session", onOpen);
  }, []);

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

  // While waiting for approval or an agent, check every 30s so the page updates
  // by itself; every few seconds while a new agent is being set up.
  useEffect(() => {
    if (!me) return;
    const settingUp = me.agents.some((a) => ["creating", "starting"].includes(a.status));
    if (me.status === "approved" && me.agents.length && !settingUp) return;
    const t = setInterval(refresh, settingUp ? 4_000 : 30_000);
    return () => clearInterval(t);
  }, [me, refresh]);

  if (me === undefined) return <div className="center muted">Loading…</div>;
  if (me === null) return <Auth onLoggedIn={setMe} />;

  const logout = () => call("POST", "/logout").finally(() => setMe(null));
  const agent = me.agents.find((a) => a.id === agentId) ?? me.agents[0] ?? null;

  return (
    <div className="portal">
      <header className="topbar">
        <span className="brand">
          <Icon name="logo" className="icon logo" />{" "}
          {me.agents.length > 1 && agent ? (
            <select className="agent-switch" value={agent.id} onChange={(e) => setAgentId(e.target.value)} aria-label={t("Assistant")}>
              {me.agents.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.name}
                </option>
              ))}
            </select>
          ) : (
            (agent?.name ?? document.title)
          )}
        </span>
        <div className="topbar-right">
          {agent && me.status === "approved" && (
            <button
              className={`btn sm ${view === "space" ? "" : "ghost"}`}
              onClick={() => setView((v) => (v === "space" ? "chat" : "space"))}
              title={t("Files, website and memory")}
              aria-pressed={view === "space"}
            >
              <Icon name="folder" /> <span className="hide-phone">{t("My space")}</span>
            </button>
          )}
          <InstallButton />
          <DisplayButton />
          <span className="muted hide-phone">{me.email}</span>
          <button className="btn ghost sm" onClick={logout}>
            {t("Log out")}
          </button>
        </div>
      </header>
      <main className="portal-main">
        {me.status === "pending" ? (
          <Notice title={t("Thanks for signing up!")} refresh={refresh}>
            {t("Your account is waiting for approval. This page will update by itself once you're approved.")}
          </Notice>
        ) : me.status === "disabled" ? (
          <Notice title={t("Account disabled")}>{t("This account has been disabled.")}</Notice>
        ) : !agent ? (
          <Notice title={t("You're approved")} refresh={refresh}>
            {t("Your assistant is being set up. This page will update by itself when it's ready.")}
          </Notice>
        ) : (
          // A fresh chat per agent (its own conversations, connection and state).
          <>
            {view === "space" && <MySpace key={`space-${agent.id}`} agentId={agent.id} onBack={() => setView("chat")} />}
            <div hidden={view === "space"} className="portal-chat">
              <Chat key={agent.id} agent={agent} sessionPrefix={me.session_prefix} defaultSession={`${me.session_prefix}main`} />
            </div>
          </>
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
          {t("Check now")}
        </button>
      )}
    </div>
  );
}

// An invite link (?invite=...): sign up and get your own assistant at once.
const inviteToken = new URLSearchParams(location.search).get("invite") ?? "";

function Auth({ onLoggedIn }: { onLoggedIn: (m: Me) => void }) {
  const [mode, setMode] = useState<"login" | "signup">(inviteToken ? "signup" : "login");
  const [invite, setInvite] = useState<"checking" | "valid" | "invalid" | null>(inviteToken ? "checking" : null);
  useEffect(() => {
    if (!inviteToken) return;
    call<{ valid: boolean }>("GET", `/invite/${encodeURIComponent(inviteToken)}`)
      .then((r) => setInvite(r.valid ? "valid" : "invalid"))
      .catch(() => setInvite("invalid"));
  }, []);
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
    if (!/^[^@\s]+@[^@\s]+\.[^@\s]{2,}$/.test(email.trim())) return setError(t("Enter a valid email address."));
    if (mode === "signup") {
      if (password.length < 8) return setError(t("Use a password of at least 8 characters."));
      if (password !== password2) return setError(t("The passwords don't match."));
    }
    setBusy(true);
    try {
      if (mode === "signup") {
        await call("POST", "/register", { email: email.trim(), name: name.trim(), password, invite: invite === "valid" ? inviteToken : "" });
      }
      const me = await call<Me>("POST", "/login", { email: email.trim(), password });
      if (inviteToken) history.replaceState(history.state, "", location.pathname); // the link is used
      onLoggedIn(me);
    } catch (err) {
      // Messages from the server, in the user's language when we know them.
      const msg = (err as Error).message;
      setError(t(msg) !== msg ? t(msg) : /fetch|network/i.test(msg) ? friendly(msg) : msg);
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
            {t("Log in")}
          </button>
          <button type="button" className={mode === "signup" ? "active" : ""} onClick={() => setMode("signup")}>
            {t("Create account")}
          </button>
        </div>
        {invite === "valid" && mode === "signup" && (
          <div className="info">{t("You've been invited: your assistant is ready right after you create your account.")}</div>
        )}
        {invite === "invalid" && (
          <div className="info">{t("This invitation link has expired or is used up. You can still sign up; your account will be approved by the administrator.")}</div>
        )}
        {mode === "signup" && (
          <Field label={t("Your name (optional)")}>
            <input value={name} onChange={(e) => setName(e.target.value)} autoComplete="name" />
          </Field>
        )}
        <Field label={t("Email")}>
          <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" autoCapitalize="none" />
        </Field>
        <Field label={t("Password")} hint={mode === "signup" ? t("At least 8 characters") : undefined}>
          <input
            type="password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete={mode === "signup" ? "new-password" : "current-password"}
          />
        </Field>
        {mode === "signup" && (
          <Field label={t("Repeat password")}>
            <input type="password" value={password2} onChange={(e) => setPassword2(e.target.value)} autoComplete="new-password" />
          </Field>
        )}
        <ErrorBox error={error} />
        {info && <div className="info">{info}</div>}
        <button className="btn primary block" disabled={busy}>
          {busy ? "…" : mode === "signup" ? t("Create account") : t("Log in")}
        </button>
        {mode === "signup" && <p className="muted small">{t("New accounts are approved by the administrator before they can chat.")}</p>}
      </form>
    </div>
  );
}
