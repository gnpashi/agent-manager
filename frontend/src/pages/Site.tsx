import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Agent, SiteStatus, api, fmtTime } from "../api";
import { ErrorBox } from "../components";
import { Icon } from "../icons";

// Website settings in the agent's Settings tab. The admin doesn't see or
// publish the site's files (they are the user's); the agent publishes them
// itself with its publish_website tool when the user asks.
export default function WebsiteCard({ agent, onAgent }: { agent: Agent; onAgent: (a: Agent) => void }) {
  const [toggling, setToggling] = useState(false);
  const [target, setTarget] = useState(false); // shown while the restart is in progress
  const [st, setSt] = useState<SiteStatus | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    api.site(agent.id).then(setSt).catch((e) => setError(e.message));
  }, [agent.id]);
  useEffect(load, [load]);

  async function unpublish() {
    if (!confirm(`Take ${st?.published?.url} offline? The Netlify site is deleted. The agent can publish again later.`)) return;
    setBusy(true);
    setError(null);
    try {
      setSt(await api.unpublishSite(agent.id));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }

  const pub = st?.published;
  return (
    <div className="card form" style={{ marginTop: 20 }}>
      <section>
        <h3>Website</h3>
        {pub ? (
          <div className="small">
            <a href={pub.url} target="_blank" rel="noreferrer">
              {pub.url} <Icon name="external" size={13} />
            </a>
            <span className="muted"> · published {pub.published_at ? fmtTime(pub.published_at) : ""}</span>
          </div>
        ) : (
          <p className="muted small" style={{ margin: 0 }}>
            Not published.
          </p>
        )}
        <label className="check">
          <input
            type="checkbox"
            checked={toggling ? target : agent.self_publish}
            disabled={toggling || agent.status === "creating"}
            onChange={async (e) => {
              const enabled = e.target.checked;
              setTarget(enabled);
              setToggling(true);
              setError(null);
              try {
                onAgent(await api.setSelfPublish(agent.id, enabled));
              } catch (err) {
                setError((err as Error).message);
              } finally {
                setToggling(false);
              }
            }}
          />
          <span>
            The agent can publish a website{" "}
            <span className="muted small">
              {toggling
                ? "(restarting the agent…)"
                : "(the user asks in chat; changing this restarts the agent for a few seconds)"}
            </span>
          </span>
        </label>
        {st && !st.configured && (
          <div className="info">
            Publishing needs a Netlify token in <Link to="/settings">Settings</Link>.
          </div>
        )}
      </section>
      <ErrorBox error={error} />
      {pub && (
        <div className="row end">
          <button className="btn danger-ghost" onClick={unpublish} disabled={busy}>
            {busy ? "Taking offline…" : "Take the site offline"}
          </button>
        </div>
      )}
    </div>
  );
}
