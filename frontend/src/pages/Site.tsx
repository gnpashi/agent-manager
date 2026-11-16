import { useCallback, useEffect, useState } from "react";
import { Link } from "react-router-dom";
import { Agent, SiteStatus, api, fmtBytes, fmtTime } from "../api";
import { ErrorBox } from "../components";
import { Icon } from "../icons";

// The agent's website: what's in its site/ folder, and its Netlify copy.
export default function Site({
  agent,
  onAskAgent,
  onAgent,
}: {
  agent: Agent;
  onAskAgent: () => void;
  onAgent: (a: Agent) => void;
}) {
  const [toggling, setToggling] = useState(false);
  const [target, setTarget] = useState(false); // shown while the restart is in progress
  const [st, setSt] = useState<SiteStatus | null>(null);
  const [busy, setBusy] = useState<"publish" | "unpublish" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const load = useCallback(() => {
    api.site(agent.id).then(setSt).catch((e) => setError(e.message));
  }, [agent.id]);
  useEffect(load, [load]);

  async function publish() {
    setBusy("publish");
    setError(null);
    setNotice(null);
    try {
      const r = await api.publishSite(agent.id);
      setSt(r);
      setNotice(
        `Published ${r.published?.files ?? ""} files.` +
          (r.skipped?.length ? ` Skipped (not regular files): ${r.skipped.join(", ")}.` : ""),
      );
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  async function unpublish() {
    if (!confirm(`Take ${st?.published?.url} offline? The Netlify site is deleted; you can publish again later (the address may change if someone else takes the name).`))
      return;
    setBusy("unpublish");
    setError(null);
    setNotice(null);
    try {
      setSt(await api.unpublishSite(agent.id));
      setNotice("The site is offline.");
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  if (!st) return error ? <ErrorBox error={error} /> : <p className="muted">Loading…</p>;
  const pub = st.published;
  const changedSince =
    pub && st.last_modified && pub.published_at ? st.last_modified * 1000 > new Date(pub.published_at).getTime() : false;

  return (
    <div className="card form site-card">
      <section>
        <h3>Live website</h3>
        {pub ? (
          <>
            <a className="site-url" href={pub.url} target="_blank" rel="noreferrer">
              {pub.url} <Icon name="external" size={14} />
            </a>
            <div className="muted small">
              Published {pub.published_at ? fmtTime(pub.published_at) : ""} · {pub.files} files · {fmtBytes(pub.bytes)} ·{" "}
              <a href={pub.admin_url} target="_blank" rel="noreferrer">
                Netlify dashboard
              </a>
            </div>
            {changedSince && <div className="info">The agent changed the site since it was published. Publish again to update it.</div>}
          </>
        ) : (
          <p className="muted" style={{ margin: 0 }}>
            Not published yet.
          </p>
        )}
      </section>

      <section>
        <h3>The agent's site/ folder</h3>
        {st.files === 0 ? (
          <p className="muted" style={{ margin: 0 }}>
            Empty. Ask the agent to build a website, for example: "Build me a one-page site about our bakery, with a menu
            and opening hours". It puts the files in <span className="mono">site/</span>.{" "}
            <button className="link" onClick={onAskAgent}>
              Open chat
            </button>
          </p>
        ) : (
          <div className="small">
            {st.files} files · {fmtBytes(st.bytes)}
            {st.last_modified ? ` · last changed ${new Date(st.last_modified * 1000).toLocaleString()}` : ""}
            {!st.has_index && (
              <div className="field-error" style={{ marginTop: 6 }}>
                site/index.html is missing. Ask the agent to add a home page.
              </div>
            )}
          </div>
        )}
      </section>

      <section>
        <h3>Publishing by the agent</h3>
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
            Let the agent publish by itself{" "}
            <span className="muted small">
              {toggling
                ? "(restarting the agent…)"
                : agent.self_publish
                  ? "(it has a publish_website tool: ask it in chat, for example \"publish the site\")"
                  : "(changing this restarts the agent for a few seconds)"}
            </span>
          </span>
        </label>
      </section>

      {!st.configured && (
        <div className="info">
          To publish, add your Netlify token in <Link to="/settings">Settings</Link>.
        </div>
      )}
      <ErrorBox error={error} />
      {notice && <div className="info">{notice}</div>}
      <div className="row end">
        {pub && (
          <button className="btn danger-ghost" onClick={unpublish} disabled={busy !== null}>
            {busy === "unpublish" ? "Taking offline…" : "Unpublish"}
          </button>
        )}
        <button
          className="btn primary"
          onClick={publish}
          disabled={busy !== null || !st.configured || st.files === 0 || !st.has_index || agent.status === "creating"}
        >
          {busy === "publish" ? "Publishing… (up to a minute)" : pub ? "Publish update" : "Publish"}
        </button>
      </div>
    </div>
  );
}
