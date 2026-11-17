// The user's own space with their assistant: its files, the website it built,
// and what it remembers. Only the user sees this; the admin has no access.
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PersonaFile, SiteStatus, WorkspaceFile, api, fmtBytes } from "../api";
import { ErrorBox } from "../components";
import { friendly } from "../friendly";
import { locale, t } from "../i18n";
import { Icon } from "../icons";

type Tab = "files" | "site" | "memory";

export default function MySpace({ agentId, onBack }: { agentId: string; onBack: () => void }) {
  const [tab, setTab] = useState<Tab>("files");
  return (
    <div className="card myspace">
      <div className="myspace-head">
        <button className="btn sm" onClick={onBack}>
          <Icon name="chat" size={16} /> {t("Back to chat")}
        </button>
        <div className="seg-inline" role="tablist">
          {(
            [
              ["files", "folder", t("Files")],
              ["site", "globe", t("Website")],
              ["memory", "memory", t("Memory")],
            ] as const
          ).map(([id, icon, label]) => (
            <button key={id} role="tab" aria-selected={tab === id} className={tab === id ? "active" : ""} onClick={() => setTab(id)}>
              <Icon name={icon} size={15} /> {label}
            </button>
          ))}
        </div>
      </div>
      <div className="myspace-body">
        {tab === "files" && <Files agentId={agentId} />}
        {tab === "site" && <Website agentId={agentId} />}
        {tab === "memory" && <Memory agentId={agentId} />}
      </div>
    </div>
  );
}

const when = (s: number) => new Date(s * 1000).toLocaleString(locale, { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const PROTECTED = new Set(["AGENT.md", "AGENTS.md", "SOUL.md", "USER.md", "HEARTBEAT.md", "IDENTITY.md", "memory/MEMORY.md"]);

function Files({ agentId }: { agentId: string }) {
  const [files, setFiles] = useState<WorkspaceFile[] | null>(null);
  const [q, setQ] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const input = useRef<HTMLInputElement>(null);
  const load = useCallback(() => {
    api
      .files(agentId)
      .then(setFiles)
      .catch((e) => setError(friendly(e.message)));
  }, [agentId]);
  useEffect(load, [load]);

  const shown = useMemo(() => (files ?? []).filter((f) => f.path.toLowerCase().includes(q.trim().toLowerCase())), [files, q]);

  async function upload(list: FileList) {
    setBusy(true);
    setError(null);
    try {
      for (const f of Array.from(list)) await api.uploadFile(agentId, f);
      load();
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(false);
    }
  }

  async function remove(f: WorkspaceFile) {
    if (!confirm(t('Delete "{name}"? This can\'t be undone.', { name: f.path }))) return;
    setError(null);
    try {
      await api.deleteFile(agentId, f.path);
      setFiles((l) => (l ?? []).filter((x) => x.path !== f.path));
    } catch (e) {
      setError(friendly((e as Error).message));
    }
  }

  return (
    <>
      <p className="muted small">{t("Everything your assistant keeps: files you sent, files it made, its notes and its website.")}</p>
      <div className="row gap wrap">
        <input type="search" value={q} onChange={(e) => setQ(e.target.value)} placeholder={t("Search files…")} style={{ flex: 1, minWidth: 160 }} />
        <input ref={input} type="file" multiple hidden onChange={(e) => e.target.files && upload(e.target.files)} />
        <button className="btn" onClick={() => input.current?.click()} disabled={busy}>
          <Icon name="attach" size={16} /> {busy ? t("uploading…") : t("Upload")}
        </button>
      </div>
      <ErrorBox error={error} />
      {files === null && !error ? (
        <p className="muted">{t("Loading…")}</p>
      ) : shown.length === 0 ? (
        <p className="muted">{q ? t("No files match.") : t("No files yet.")}</p>
      ) : (
        <ul className="file-list">
          {shown.map((f) => {
            const i = f.path.lastIndexOf("/");
            return (
              <li key={f.path}>
                <a href={api.fileUrl(agentId, f.path)} download className="file-main">
                  <Icon name="file" size={16} />
                  <span className="file-name" dir="auto">
                    {f.path.slice(i + 1)}
                  </span>
                  <span className="muted small" dir="ltr">
                    {i > 0 ? `${f.path.slice(0, i)} · ` : ""}
                    {fmtBytes(f.size)} · {when(f.modified)}
                  </span>
                </a>
                {!PROTECTED.has(f.path) && (
                  <button className="btn sm ghost" onClick={() => remove(f)} aria-label={t("Delete")} title={t("Delete")}>
                    <Icon name="trash" size={15} />
                  </button>
                )}
              </li>
            );
          })}
        </ul>
      )}
    </>
  );
}

function Website({ agentId }: { agentId: string }) {
  const [st, setSt] = useState<SiteStatus | null>(null);
  const [busy, setBusy] = useState<"publish" | "unpublish" | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  useEffect(() => {
    api
      .site(agentId)
      .then(setSt)
      .catch((e) => setError(friendly(e.message)));
  }, [agentId]);

  async function run(kind: "publish" | "unpublish") {
    if (kind === "unpublish" && !confirm(t("Take the website offline? You can publish it again later."))) return;
    setBusy(kind);
    setError(null);
    setNotice(null);
    try {
      const r = kind === "publish" ? await api.publishSite(agentId) : await api.unpublishSite(agentId);
      setSt(r);
      setNotice(kind === "publish" ? (r.warning ? r.warning : t("Published.")) : t("The website is offline."));
    } catch (e) {
      // Explanations from publishing (e.g. "the home page is missing") are worth showing as they are.
      setError((e as Error).message);
    } finally {
      setBusy(null);
    }
  }

  if (!st) return error ? <ErrorBox error={error} /> : <p className="muted">{t("Loading…")}</p>;
  const pub = st.published;
  return (
    <>
      {pub ? (
        <div className="site-live">
          <span className="muted small">{t("Your website:")}</span>
          <a className="site-url" href={pub.url} target="_blank" rel="noreferrer" dir="ltr">
            {pub.url} <Icon name="external" size={14} />
          </a>
        </div>
      ) : (
        <p className="muted">{t("Not published yet.")}</p>
      )}
      {st.files === 0 ? (
        <p className="muted">
          {t('Your assistant can build you a website. Ask it in the chat, for example: "Build me a one-page site about my bakery, with a menu and opening hours".')}
        </p>
      ) : (
        <p className="muted small">
          {t("{n} files in the site folder", { n: st.files })}
          {!st.has_index && ` · ${t("the home page (index.html) is missing: ask your assistant to add it")}`}
        </p>
      )}
      {!st.configured && <div className="info">{t("Publishing websites isn't set up on this service yet.")}</div>}
      <ErrorBox error={error} />
      {notice && <div className="info">{notice}</div>}
      <div className="row end gap">
        {pub && (
          <button className="btn danger-ghost" onClick={() => run("unpublish")} disabled={busy !== null}>
            {busy === "unpublish" ? "…" : t("Take offline")}
          </button>
        )}
        <button className="btn primary" onClick={() => run("publish")} disabled={busy !== null || !st.configured || !st.has_index}>
          {busy === "publish" ? t("Publishing… (up to a minute)") : pub ? t("Publish changes") : t("Publish")}
        </button>
      </div>
    </>
  );
}

const MEMORY_SECTIONS: { name: string; title: string; help: string }[] = [
  { name: "USER.md", title: "About you", help: "What the assistant knows about you: name, preferences, language." },
  { name: "memory/MEMORY.md", title: "Long-term memory", help: "Things it decided to remember. It also writes here by itself." },
];
const BEHAVIOUR: { name: string; title: string; help: string }[] = [
  { name: "AGENT.md", title: "Instructions", help: "What the assistant does and how it should behave." },
  { name: "SOUL.md", title: "Personality", help: "Its tone and character." },
  { name: "HEARTBEAT.md", title: "Regular tasks", help: "Things it checks every 30 minutes. Leave empty for none." },
];

function Memory({ agentId }: { agentId: string }) {
  const [files, setFiles] = useState<Record<string, PersonaFile> | null>(null);
  const [notes, setNotes] = useState<WorkspaceFile[]>([]);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [busy, setBusy] = useState<string | null>(null);
  const [saved, setSaved] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const load = useCallback(() => {
    api
      .memory(agentId)
      .then((m) => {
        const map = Object.fromEntries(m.files.map((f) => [f.name, f]));
        setFiles(map);
        setDrafts(Object.fromEntries(m.files.map((f) => [f.name, f.content])));
        setNotes(m.notes);
      })
      .catch((e) => setError(friendly(e.message)));
  }, [agentId]);
  useEffect(load, [load]);

  async function save(name: string) {
    setBusy(name);
    setError(null);
    setSaved(null);
    try {
      await api.saveMemory(agentId, name, drafts[name] ?? "");
      setFiles((f) => (f ? { ...f, [name]: { ...f[name], content: drafts[name] ?? "", exists: true } } : f));
      setSaved(name);
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(null);
    }
  }

  async function forget() {
    if (!confirm(t("Forget everything the assistant knows about you (its memory, the facts about you and its daily notes)? Its instructions and personality stay.")))
      return;
    setBusy("clear");
    setError(null);
    try {
      await api.clearMemory(agentId);
      load();
      setSaved("clear");
    } catch (e) {
      setError(friendly((e as Error).message));
    } finally {
      setBusy(null);
    }
  }

  if (!files) return error ? <ErrorBox error={error} /> : <p className="muted">{t("Loading…")}</p>;
  const editor = (s: { name: string; title: string; help: string }) => {
    const changed = (drafts[s.name] ?? "") !== (files[s.name]?.content ?? "");
    return (
      <section key={s.name} className="memory-section">
        <h3>{t(s.title)}</h3>
        <p className="muted small">{t(s.help)}</p>
        <textarea rows={5} dir="auto" value={drafts[s.name] ?? ""} onChange={(e) => setDrafts((d) => ({ ...d, [s.name]: e.target.value }))} placeholder={t("Empty")} />
        <div className="row end gap">
          {saved === s.name && !changed && <span className="ok small">{t("Saved")}</span>}
          <button className="btn sm primary" disabled={!changed || busy !== null} onClick={() => save(s.name)}>
            {busy === s.name ? "…" : t("Save")}
          </button>
        </div>
      </section>
    );
  };
  return (
    <>
      <ErrorBox error={error} />
      {MEMORY_SECTIONS.map(editor)}
      <section className="memory-section">
        <h3>{t("Daily notes")}</h3>
        <p className="muted small">{t("Notes the assistant writes for itself during the day.")}</p>
        {notes.length === 0 ? (
          <p className="muted small">{t("None.")}</p>
        ) : (
          <ul className="file-list">
            {notes.map((n) => (
              <li key={n.path}>
                <a href={api.fileUrl(agentId, n.path)} target="_blank" rel="noreferrer" className="file-main">
                  <Icon name="file" size={16} />
                  <span className="file-name" dir="ltr">
                    {n.path.split("/").pop()}
                  </span>
                  <span className="muted small">{fmtBytes(n.size)}</span>
                </a>
              </li>
            ))}
          </ul>
        )}
      </section>
      <details className="memory-section">
        <summary>{t("How the assistant behaves")}</summary>
        {BEHAVIOUR.map(editor)}
      </details>
      <div className="row end">
        <button className="btn danger-ghost" onClick={forget} disabled={busy !== null}>
          {busy === "clear" ? "…" : saved === "clear" ? t("Forgotten.") : t("Forget everything about me")}
        </button>
      </div>
    </>
  );
}
