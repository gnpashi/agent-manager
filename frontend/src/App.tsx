import { useEffect, useState } from "react";
import { Link, Navigate, Route, Routes, useLocation } from "react-router-dom";
import { api } from "./api";
import { DisplayButton, InstallButton } from "./components";
import Login from "./pages/Login";
import Dashboard from "./pages/Dashboard";
import NewAgent from "./pages/NewAgent";
import AgentPage from "./pages/AgentPage";
import SettingsPage from "./pages/SettingsPage";
import BackupsPage from "./pages/BackupsPage";
import BatchPage from "./pages/BatchPage";
import UsersPage from "./pages/UsersPage";
import UsagePage from "./pages/UsagePage";
import InvitesPage from "./pages/InvitesPage";
import AssistantPage from "./pages/AssistantPage";
import { Icon } from "./icons";

export default function App() {
  const [user, setUser] = useState<string | null | undefined>(undefined);
  const [pendingUsers, setPendingUsers] = useState(0);
  const loc = useLocation();
  const [menu, setMenu] = useState(false);
  useEffect(() => setMenu(false), [loc.pathname]);
  // Badge with sign-ups waiting for approval (refreshes on navigation and every minute).
  useEffect(() => {
    if (!user) return;
    const load = () =>
      api
        .users()
        .then((us) => setPendingUsers(us.filter((u) => u.status === "pending").length))
        .catch(() => {});
    load();
    const t = setInterval(load, 60_000);
    window.addEventListener("am:users-changed", load);
    return () => {
      clearInterval(t);
      window.removeEventListener("am:users-changed", load);
    };
  }, [user, loc.pathname]);

  useEffect(() => {
    api.me().then((r) => setUser(r.user)).catch(() => setUser(null));
    const onUnauth = () => setUser(null);
    window.addEventListener("am:unauthorized", onUnauth);
    return () => window.removeEventListener("am:unauthorized", onUnauth);
  }, []);

  if (user === undefined) return <div className="center muted">Loading…</div>;
  if (user === null) return <Login onLogin={setUser} />;

  return (
    <>
      <header className="topbar">
        <Link to="/" className="brand">
          <Icon name="logo" className="icon logo" /> Agent Manager
        </Link>
        <div className="topbar-right">
          <InstallButton />
          <DisplayButton />
          {/* On a phone the links fold into a menu behind the ☰ button. */}
          <button
            className="btn ghost sm nav-toggle"
            onClick={() => setMenu((m) => !m)}
            aria-expanded={menu}
            aria-label="Menu"
          >
            <Icon name={menu ? "close" : "menu"} />
            {!menu && pendingUsers > 0 && <span className="count">{pendingUsers}</span>}
          </button>
          <nav className={`admin-nav ${menu ? "open" : ""}`} onClick={() => setMenu(false)}>
            <Link to="/assistant" className="muted">
              Assistant
            </Link>
            <Link to="/users" className="muted">
              Users{pendingUsers > 0 && <span className="count">{pendingUsers}</span>}
            </Link>
            <Link to="/invites" className="muted">
              Invites
            </Link>
            <Link to="/usage" className="muted">
              Usage
            </Link>
            <Link to="/backups" className="muted">
              Backups
            </Link>
            <Link to="/settings" className="muted">
              Settings
            </Link>
            <span className="muted nav-user">{user}</span>
            <button className="btn ghost sm" onClick={() => api.logout().finally(() => setUser(null))}>
              Log out
            </button>
          </nav>
        </div>
      </header>
      <main className="container">
        <Routes>
          <Route path="/" element={<Dashboard />} />
          <Route path="/agents/new" element={<NewAgent />} />
          <Route path="/agents/batch" element={<BatchPage />} />
          <Route path="/agents/:id" element={<AgentPage />} />
          <Route path="/settings" element={<SettingsPage />} />
          <Route path="/backups" element={<BackupsPage />} />
          <Route path="/users" element={<UsersPage />} />
          <Route path="/usage" element={<UsagePage />} />
          <Route path="/invites" element={<InvitesPage />} />
          <Route path="/assistant" element={<AssistantPage />} />
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
      </main>
    </>
  );
}
