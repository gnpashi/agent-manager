import { ReactNode, useEffect, useRef, useState } from "react";
import { Agent } from "./api";
import { useInstall } from "./pwa";

export function StatusBadge({ status }: { status: Agent["status"] }) {
  return (
    <span className={`badge badge-${status}`}>
      <span className="dot" />
      {status}
    </span>
  );
}

export function ErrorBox({ error }: { error: string | null }) {
  const ref = useRef<HTMLDivElement>(null);
  // Make sure a new error is seen, even if it appears below the fold on a phone.
  useEffect(() => {
    if (error) ref.current?.scrollIntoView({ behavior: "smooth", block: "nearest" });
  }, [error]);
  if (!error) return null;
  return (
    <div className="alert" role="alert" ref={ref}>
      {error}
    </div>
  );
}

export function Field({
  label,
  hint,
  error,
  children,
}: {
  label: string;
  hint?: ReactNode;
  error?: string;
  children: ReactNode;
}) {
  return (
    <label className={`field ${error ? "has-error" : ""}`}>
      <span className="field-label">{label}</span>
      {children}
      {error ? <span className="field-error">{error}</span> : hint && <span className="field-hint">{hint}</span>}
    </label>
  );
}

export function ConfirmDelete({
  agent,
  onCancel,
  onConfirm,
}: {
  agent: Agent;
  onCancel: () => void;
  onConfirm: () => Promise<void>;
}) {
  const [typed, setTyped] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  return (
    <div className="modal-backdrop" onClick={onCancel}>
      <div className="modal" onClick={(e) => e.stopPropagation()} role="dialog" aria-modal="true">
        <h2>Delete agent</h2>
        <p>
          This stops and removes the container and <strong>permanently deletes its data</strong> (memory, workspace,
          config). To keep a copy, download it from the agent page first.
        </p>
        <Field label={`Type "${agent.name}" to confirm`}>
          <input autoFocus value={typed} onChange={(e) => setTyped(e.target.value)} />
        </Field>
        <ErrorBox error={error} />
        <div className="row end">
          <button className="btn ghost" onClick={onCancel} disabled={busy}>
            Cancel
          </button>
          <button
            className="btn danger"
            disabled={typed !== agent.name || busy}
            onClick={async () => {
              setBusy(true);
              setError(null);
              try {
                await onConfirm();
              } catch (e) {
                setError((e as Error).message);
                setBusy(false);
              }
            }}
          >
            {busy ? "Deleting…" : "Delete agent"}
          </button>
        </div>
      </div>
    </div>
  );
}

/** "Install app" in the top bar: the browser's own prompt where it exists
 *  (Android/desktop Chrome), Add-to-Home-Screen steps on iPhone/iPad. */
export function InstallButton() {
  const { mode, install } = useInstall();
  const [help, setHelp] = useState(false);
  if (!mode) return null;
  return (
    <span className="install">
      <button className="btn ghost sm" onClick={() => (mode === "prompt" ? install() : setHelp((h) => !h))} title="Install as an app">
        📲 <span className="hide-phone">Install app</span>
      </button>
      {help && (
        <div className="popover" role="dialog">
          <strong>Add to your Home Screen</strong>
          <ol>
            <li>
              Tap the <b>Share</b> button <span aria-hidden>⬆︎</span> in Safari.
            </li>
            <li>
              Choose <b>Add to Home Screen</b>.
            </li>
            <li>Open it from the new icon. Notifications work only from there.</li>
          </ol>
          <button className="btn sm" onClick={() => setHelp(false)}>
            Got it
          </button>
        </div>
      )}
    </span>
  );
}
