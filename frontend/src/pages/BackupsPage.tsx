import { useCallback, useEffect, useRef, useState } from "react";
import { BackupInfo, BackupList, RestoreResult, api, fmtBytes, fmtTime } from "../api";
import { ErrorBox } from "../components";

export default function BackupsPage() {
  const [data, setData] = useState<BackupList | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [info, setInfo] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [restoring, setRestoring] = useState<BackupInfo | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const load = useCallback(() => {
    api.backups().then(setData).catch((e) => setError(e.message));
  }, []);
  useEffect(load, [load]);

  async function run(name: string, fn: () => Promise<void>) {
    setBusy(name);
    setError(null);
    setInfo(null);
    try {
      await fn();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(null);
      load();
    }
  }

  const latest = data?.backups[0];
  const stale = latest ? Date.now() - new Date(latest.created_at).getTime() > 2 * 24 * 3600 * 1000 : true;

  return (
    <>
      <div className="row between page-head wrap">
        <div>
          <h1>Backups</h1>
          <p className="muted">
            Each backup holds every agent: settings, keys, persona, memory and workspace. Files are encrypted with this
            server's <span className="mono">SECRETS_KEY</span>, so restoring on another server needs the same{" "}
            <span className="mono">.env</span>.
          </p>
        </div>
        <div className="row gap-sm actions">
          <input
            ref={fileRef}
            type="file"
            accept=".amb"
            style={{ display: "none" }}
            onChange={(e) => {
              const f = e.target.files?.[0];
              e.target.value = "";
              if (f)
                run("upload", async () => {
                  const b = await api.uploadBackup(f);
                  setInfo(`Uploaded ${b.name} (${b.agents.length} agents). Click Restore to use it.`);
                });
            }}
          />
          <button className="btn" disabled={busy !== null} onClick={() => fileRef.current?.click()}>
            {busy === "upload" ? "Uploading…" : "Upload…"}
          </button>
          <button
            className="btn primary"
            disabled={busy !== null}
            onClick={() =>
              run("now", async () => {
                const b = await api.backupNow();
                setInfo(`Created ${b.name}.` + (b.warnings?.length ? ` Warnings: ${b.warnings.join("; ")}` : ""));
              })
            }
          >
            {busy === "now" ? "Backing up…" : "Back up now"}
          </button>
        </div>
      </div>

      {data && (
        <div className={stale ? "alert" : "info"}>
          {data.schedule.enabled
            ? `Automatic backup every night at ${String(data.schedule.hour_utc).padStart(2, "0")}:00 UTC, keeping the last ${data.schedule.keep}.`
            : "Automatic backups are off (BACKUPS_ENABLED=false)."}{" "}
          {latest ? `Last backup: ${fmtTime(latest.created_at)}.` : "No backups yet."}
          {stale && latest && " That is more than 2 days ago."}
        </div>
      )}
      <ErrorBox error={error} />
      {info && <div className="info">{info}</div>}

      {data && data.backups.length > 0 && (
        <div className="card table-card">
          <table className="table backups-table">
            <thead>
              <tr>
                <th>Created</th>
                <th>Agents</th>
                <th>Size</th>
                <th className="right">Actions</th>
              </tr>
            </thead>
            <tbody>
              {data.backups.map((b) => (
                <tr key={b.name}>
                  <td>
                    <div className="nowrap">{fmtTime(b.created_at)}</div>
                    <div className="muted small">
                      {b.uploaded ? "uploaded" : b.reason ?? ""}
                      {b.warnings?.length ? ` · ${b.warnings.length} warning(s)` : ""}
                    </div>
                  </td>
                  <td className="small">{b.agents.map((a) => a.name).join(", ") || "—"}</td>
                  <td className="small nowrap">{fmtBytes(b.size)}</td>
                  <td className="right">
                    <div className="row end gap-sm actions">
                      <button className="btn sm" disabled={busy !== null || b.agents.length === 0} onClick={() => setRestoring(b)}>
                        Restore…
                      </button>
                      <a className="btn sm" href={api.backupUrl(b.name)}>
                        Download
                      </a>
                      <button
                        className="btn sm danger-ghost"
                        disabled={busy !== null}
                        onClick={() => {
                          if (confirm(`Delete ${b.name}?`)) run("del", () => api.deleteBackup(b.name));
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
        </div>
      )}

      <details className="card help">
        <summary>Moving to a new server</summary>
        <ol className="steps small">
          <li>Here: click <strong>Back up now</strong>, then <strong>Download</strong>.</li>
          <li>
            Copy <span className="mono">~/agent-manager/.env</span> from this server to the same path on the new one
            (it holds the key that decrypts the backup).
          </li>
          <li>
            On the new server: clone the repo and run <span className="mono">./setup.sh</span>. Keep the existing .env when asked.
          </li>
          <li>Stop the agents here (two copies of a bot conflict), then on the new server: Backups → Upload… → Restore.</li>
        </ol>
      </details>

      {restoring && (
        <RestoreDialog
          backup={restoring}
          onClose={() => {
            setRestoring(null);
            load();
          }}
        />
      )}
    </>
  );
}

function RestoreDialog({ backup, onClose }: { backup: BackupInfo; onClose: () => void }) {
  const [selected, setSelected] = useState<string[]>(backup.agents.map((a) => a.name));
  const [withSettings, setWithSettings] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<RestoreResult | null>(null);

  return (
    <div className="modal-backdrop" onClick={busy ? undefined : onClose}>
      <div className="modal" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        <h2>Restore from backup</h2>
        <p className="small muted">{fmtTime(backup.created_at)}</p>
        {result ? (
          <>
            {result.restored.length > 0 && <div className="info">Restored: {result.restored.join(", ")}</div>}
            {Object.entries(result.errors).map(([n, e]) => (
              <div className="alert" key={n}>
                {n}: {e}
              </div>
            ))}
            <div className="row end">
              <button className="btn primary" onClick={onClose}>
                Done
              </button>
            </div>
          </>
        ) : (
          <>
            <p className="small">
              Agents that already exist here are <strong>replaced</strong> by the backup copy (settings, persona and memory).
              Others are created. Each agent is offline for a few seconds while it restarts.
            </p>
            <div className="restore-list">
              {backup.agents.map((a) => (
                <label className="check" key={a.name}>
                  <input
                    type="checkbox"
                    checked={selected.includes(a.name)}
                    onChange={(e) =>
                      setSelected((s) => (e.target.checked ? [...s, a.name] : s.filter((x) => x !== a.name)))
                    }
                  />
                  <span>
                    {a.name}
                    {!a.has_data && <span className="muted small"> (settings only, no data in this backup)</span>}
                  </span>
                </label>
              ))}
              <label className="check">
                <input type="checkbox" checked={withSettings} onChange={(e) => setWithSettings(e.target.checked)} />
                <span>Also restore alert settings</span>
              </label>
            </div>
            <ErrorBox error={error} />
            <div className="row end">
              <button className="btn ghost" onClick={onClose} disabled={busy}>
                Cancel
              </button>
              <button
                className="btn primary"
                disabled={busy || selected.length === 0}
                onClick={async () => {
                  setBusy(true);
                  setError(null);
                  try {
                    setResult(await api.restoreBackup(backup.name, selected, withSettings));
                  } catch (e) {
                    setError((e as Error).message);
                  } finally {
                    setBusy(false);
                  }
                }}
              >
                {busy ? "Restoring…" : `Restore ${selected.length} agent${selected.length === 1 ? "" : "s"}`}
              </button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
