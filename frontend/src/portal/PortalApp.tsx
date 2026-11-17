import { FormEvent, useCallback, useEffect, useState } from "react";
import { BASE } from "../api";
import { DisplayButton, ErrorBox, Field, InstallButton } from "../components";
import Chat from "../pages/Chat";
import MySpace from "./MySpace";
import Account from "./Account";
import { Features, Me, call } from "./portalApi";
import { Activity, initSeen, unreadSessions } from "../unread";
import { Icon } from "../icons";
import { t } from "../i18n";
import { friendly } from "../friendly";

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

export default function PortalApp() {
  const [me, setMe] = useState<Me | null | undefined>(undefined);
  const [agentId, setAgentId] = useState<string | null>(rememberedAgent);
  const [view, setView] = useState<"chat" | "space" | "account">("chat");
  const [activity, setActivity] = useState<Activity | undefined>(undefined);
  const [, setSeenTick] = useState(0);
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

  // "New" markers: when each conversation last got an answer.
  const canChat = Boolean(me && me.status === "approved" && me.agents.length);
  useEffect(() => {
    if (!canChat) return;
    let first = true;
    const load = () => {
      if (document.visibilityState !== "visible") return;
      call<Activity>("GET", "/activity")
        .then((a) => {
          if (first) initSeen(a);
          first = false;
          setActivity(a);
        })
        .catch(() => {});
    };
    load();
    const timer = setInterval(load, 20_000);
    const bump = () => setSeenTick((n) => n + 1);
    document.addEventListener("visibilitychange", load);
    window.addEventListener("am:seen", bump);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", load);
      window.removeEventListener("am:seen", bump);
    };
  }, [canChat]);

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
                  {unreadSessions(activity, a.id).size > 0 && a.id !== agent.id ? `● ${a.name}` : a.name}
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
          <button
            className={`btn sm ${view === "account" ? "" : "ghost"}`}
            onClick={() => setView((v) => (v === "account" ? "chat" : "account"))}
            title={t("My account")}
            aria-label={t("My account")}
            aria-pressed={view === "account"}
          >
            <Icon name="user" /> <span className="muted hide-phone">{me.email}</span>
          </button>
          <button className="btn ghost sm" onClick={logout}>
            {t("Log out")}
          </button>
        </div>
      </header>
      <main className="portal-main">
        {view === "account" && (
          <Account
            me={me}
            onBack={() => setView("chat")}
            onChanged={refresh}
            onDeleted={() => {
              setView("chat");
              setMe(null);
            }}
          />
        )}
        {view === "account" && (me.status !== "approved" || !agent) ? null : me.status === "pending" ? (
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
            <div hidden={view !== "chat"} className="portal-chat">
              <Chat
                key={agent.id}
                agent={agent}
                sessionPrefix={me.session_prefix}
                defaultSession={`${me.session_prefix}main`}
                activity={activity}
              />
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
const params = new URLSearchParams(location.search);
const inviteToken = params.get("invite") ?? "";
// A password reset link from the email (?reset=...), or the way back from Google (?signin=...).
const resetToken = params.get("reset") ?? "";
const signinResult = params.get("signin") ?? "";

function cleanUrl(...names: string[]) {
  const url = new URL(location.href);
  names.forEach((n) => url.searchParams.delete(n));
  history.replaceState(history.state, "", url.pathname + url.search);
}

type Mode = "login" | "signup" | "forgot" | "reset";

function Auth({ onLoggedIn }: { onLoggedIn: (m: Me) => void }) {
  const [mode, setMode] = useState<Mode>(resetToken ? "reset" : inviteToken ? "signup" : "login");
  const [invite, setInvite] = useState<"checking" | "valid" | "invalid" | null>(inviteToken ? "checking" : null);
  const [features, setFeatures] = useState<Features>({ google: false, email_reset: false });
  useEffect(() => {
    call<Features>("GET", "/features").then(setFeatures).catch(() => {});
    if (signinResult) cleanUrl("signin");
    if (!inviteToken) return;
    call<{ valid: boolean }>("GET", `/invite/${encodeURIComponent(inviteToken)}`)
      .then((r) => setInvite(r.valid ? "valid" : "invalid"))
      .catch(() => setInvite("invalid"));
  }, []);
  const [email, setEmail] = useState("");
  const [name, setName] = useState("");
  const [password, setPassword] = useState("");
  const [password2, setPassword2] = useState("");
  const [error, setError] = useState<string | null>(
    signinResult === "disabled"
      ? t("This account has been disabled.")
      : signinResult
        ? t("Signing in with Google didn't work. Try again.")
        : null,
  );
  const [info, setInfo] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const switchTo = (m: Mode) => {
    setMode(m);
    setError(null);
    setInfo(null);
  };

  async function submit(e: FormEvent) {
    e.preventDefault();
    setError(null);
    setInfo(null);
    if (mode !== "reset" && !/^[^@\s]+@[^@\s]+\.[^@\s]{2,}$/.test(email.trim())) return setError(t("Enter a valid email address."));
    if (mode === "signup" || mode === "reset") {
      if (password.length < 8) return setError(t("Use a password of at least 8 characters."));
      if (password !== password2) return setError(t("The passwords don't match."));
    }
    setBusy(true);
    try {
      if (mode === "forgot") {
        await call("POST", "/forgot", { email: email.trim() });
        setInfo(t("If there's an account with this email, we've sent it a link to choose a new password. It works for an hour."));
        return;
      }
      if (mode === "reset") {
        const me = await call<Me>("POST", "/reset", { token: resetToken, password });
        cleanUrl("reset");
        onLoggedIn(me);
        return;
      }
      if (mode === "signup") {
        await call("POST", "/register", { email: email.trim(), name: name.trim(), password, invite: invite === "valid" ? inviteToken : "" });
      }
      const me = await call<Me>("POST", "/login", { email: email.trim(), password });
      if (inviteToken) cleanUrl("invite"); // the link is used
      onLoggedIn(me);
    } catch (err) {
      // Messages from the server, in the user's language when we know them.
      const msg = (err as Error).message;
      setError(t(msg) !== msg ? t(msg) : /fetch|network/i.test(msg) ? friendly(msg) : msg);
    } finally {
      setBusy(false);
    }
  }

  const googleHref = `${BASE}/api/portal/google/start${invite === "valid" ? `?invite=${encodeURIComponent(inviteToken)}` : ""}`;
  const single = mode === "forgot" || mode === "reset";

  return (
    <div className="center">
      <form className="card login" onSubmit={submit} noValidate>
        <h1>
          <Icon name="logo" className="icon logo" /> {document.title}
        </h1>
        {single ? (
          <h2 className="auth-sub">{mode === "forgot" ? t("Forgot your password?") : t("Choose a new password")}</h2>
        ) : (
          <div className="seg">
            <button type="button" className={mode === "login" ? "active" : ""} onClick={() => switchTo("login")}>
              {t("Log in")}
            </button>
            <button type="button" className={mode === "signup" ? "active" : ""} onClick={() => switchTo("signup")}>
              {t("Create account")}
            </button>
          </div>
        )}
        {invite === "valid" && mode === "signup" && (
          <div className="info">{t("You've been invited: your assistant is ready right after you create your account.")}</div>
        )}
        {invite === "invalid" && !single && (
          <div className="info">{t("This invitation link has expired or is used up. You can still sign up; your account will be approved by the administrator.")}</div>
        )}
        {features.google && !single && (
          <>
            <a className="btn block google-btn" href={googleHref}>
              <Icon name="google" /> {t("Continue with Google")}
            </a>
            <div className="or">
              <span>{t("or")}</span>
            </div>
          </>
        )}
        {mode === "forgot" && <p className="muted small">{t("Enter your email and we'll send you a link to choose a new password.")}</p>}
        {mode === "signup" && (
          <Field label={t("Your name (optional)")}>
            <input value={name} onChange={(e) => setName(e.target.value)} autoComplete="name" />
          </Field>
        )}
        {mode !== "reset" && (
          <Field label={t("Email")}>
            <input type="email" value={email} onChange={(e) => setEmail(e.target.value)} autoComplete="email" autoCapitalize="none" />
          </Field>
        )}
        {mode !== "forgot" && (
          <Field label={mode === "reset" ? t("New password") : t("Password")} hint={mode === "login" ? undefined : t("At least 8 characters")}>
            <input
              type="password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              autoComplete={mode === "login" ? "current-password" : "new-password"}
            />
          </Field>
        )}
        {(mode === "signup" || mode === "reset") && (
          <Field label={t("Repeat password")}>
            <input type="password" value={password2} onChange={(e) => setPassword2(e.target.value)} autoComplete="new-password" />
          </Field>
        )}
        <ErrorBox error={error} />
        {info && <div className="info">{info}</div>}
        <button className="btn primary block" disabled={busy || (mode === "forgot" && info !== null)}>
          {busy
            ? "…"
            : mode === "signup"
              ? t("Create account")
              : mode === "forgot"
                ? t("Send me a link")
                : mode === "reset"
                  ? t("Save and log in")
                  : t("Log in")}
        </button>
        {mode === "login" && features.email_reset && (
          <button type="button" className="link-btn small" onClick={() => switchTo("forgot")}>
            {t("Forgot your password?")}
          </button>
        )}
        {single && (
          <button
            type="button"
            className="link-btn small"
            onClick={() => {
              if (mode === "reset") cleanUrl("reset");
              switchTo("login");
            }}
          >
            {t("Back to log in")}
          </button>
        )}
        {mode === "signup" && invite !== "valid" && <p className="muted small">{t("New accounts are approved by the administrator before they can chat.")}</p>}
      </form>
    </div>
  );
}
