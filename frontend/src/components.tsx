import { ReactNode, useState } from "react";
import { Agent } from "./api";

export function StatusBadge({ status }: { status: Agent["status"] }) {
  return (
    <span className={`badge badge-${status}`}>
      <span className="dot" />
      {status}
    </span>
  );
}

export function ErrorBox({ error }: { error: string | null }) {
  if (!error) return null;
  return <div className="alert">{error}</div>;
}

export function Field({ label, hint, children }: { label: string; hint?: ReactNode; children: ReactNode }) {
  return (
    <label className="field">
      <span className="field-label">{label}</span>
      {children}
      {hint && <span className="field-hint">{hint}</span>}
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
