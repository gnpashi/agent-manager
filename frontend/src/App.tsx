import { useEffect, useState } from "react";
import { Link, Navigate, Route, Routes } from "react-router-dom";
import { api } from "./api";
import Login from "./pages/Login";
import Dashboard from "./pages/Dashboard";
import NewAgent from "./pages/NewAgent";
import AgentPage from "./pages/AgentPage";
import SettingsPage from "./pages/SettingsPage";
import BackupsPage from "./pages/BackupsPage";
import BatchPage from "./pages/BatchPage";

export default function App() {
  const [user, setUser] = useState<string | null | undefined>(undefined);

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
          <span className="logo">◆</span> Agent Manager
        </Link>
        <div className="topbar-right">
          <Link to="/backups" className="muted">
            Backups
          </Link>
          <Link to="/settings" className="muted">
            Settings
          </Link>
          <span className="muted hide-phone">{user}</span>
          <button className="btn ghost sm" onClick={() => api.logout().finally(() => setUser(null))}>
            Log out
          </button>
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
          <Route path="*" element={<Navigate to="/" />} />
        </Routes>
      </main>
    </>
  );
}
