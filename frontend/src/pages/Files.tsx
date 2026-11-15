import { useCallback, useEffect, useRef, useState } from "react";
import { Agent, WorkspaceFile, api, fmtBytes } from "../api";
import { ErrorBox } from "../components";

// Everything in the agent's workspace: what you uploaded (uploads/), what the
// agent wrote, its memory and skills.
export default function Files({ agent }: { agent: Agent }) {
  const [files, setFiles] = useState<WorkspaceFile[] | null>(null);
  const [filter, setFilter] = useState("");
  const [showSystem, setShowSystem] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const input = useRef<HTMLInputElement>(null);

  const load = useCallback(() => {
    api
      .files(agent.id)
      .then((f) => {
        setFiles(f);
        setError(null);
      })
      .catch((e) => setError(e.message));
  }, [agent.id]);
  useEffect(load, [load]);

  const isSystem = (p: string) => p.startsWith("skills/") || p.startsWith("sessions/") || p.startsWith("state/") || p.startsWith(".");
  const shown = (files ?? []).filter(
    (f) => (showSystem || !isSystem(f.path)) && f.path.toLowerCase().includes(filter.toLowerCase()),
  );

  async function upload(list: FileList) {
    setBusy(true);
    setError(null);
    try {
      for (const f of Array.from(list)) await api.uploadFile(agent.id, f);
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
      load();
    }
  }

  return (
    <div className="card files-card">
      <div className="files-head">
        <input placeholder="Filter files…" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <label className="check small">
          <input type="checkbox" checked={showSystem} onChange={(e) => setShowSystem(e.target.checked)} />
          <span>Show system files</span>
        </label>
        <input ref={input} type="file" multiple style={{ display: "none" }} onChange={(e) => e.target.files && upload(e.target.files)} />
        <button className="btn sm" onClick={load} disabled={busy}>
          Refresh
        </button>
        <button className="btn sm primary" onClick={() => input.current?.click()} disabled={busy || agent.status === "creating"}>
          {busy ? "Uploading…" : "Upload…"}
        </button>
      </div>
      <ErrorBox error={error} />
      {files === null ? (
        <p className="muted pad">Loading…</p>
      ) : shown.length === 0 ? (
        <p className="muted pad">No files{filter ? " match" : " yet"}. Files you upload go to uploads/; files the agent creates show up here too.</p>
      ) : (
        <table className="table files-table">
          <thead>
            <tr>
              <th>File</th>
              <th>Size</th>
              <th>Modified</th>
              <th className="right">Actions</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((f) => (
              <tr key={f.path}>
                <td className="mono small file-path">{f.path}</td>
                <td className="small nowrap">{fmtBytes(f.size)}</td>
                <td className="small nowrap">{new Date(f.modified * 1000).toLocaleString()}</td>
                <td className="right">
                  <div className="row end gap-sm">
                    <a className="btn sm" href={api.fileUrl(agent.id, f.path)}>
                      Download
                    </a>
                    <button
                      className="btn sm danger-ghost"
                      disabled={agent.status !== "running"}
                      title={agent.status !== "running" ? "Start the agent to delete files" : ""}
                      onClick={async () => {
                        if (!confirm(`Delete ${f.path}?`)) return;
                        try {
                          await api.deleteFile(agent.id, f.path);
                          load();
                        } catch (e) {
                          setError((e as Error).message);
                        }
                      }}
                    >
                      Delete
                    </button>
                  </div>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </div>
  );
}
