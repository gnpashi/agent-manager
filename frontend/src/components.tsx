import { ReactNode, useEffect, useRef, useState } from "react";
import { Agent } from "./api";
import { useInstall } from "./pwa";
import { Display, TextSize, Theme, loadDisplay, saveDisplay } from "./display";
import { Icon } from "./icons";
import { t } from "./i18n";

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
      <button className="btn ghost sm" onClick={() => (mode === "prompt" ? install() : setHelp((h) => !h))} title={t("Install as an app")}>
        <Icon name="install" /> <span className="hide-phone">{t("Install app")}</span>
      </button>
      {help && (
        <div className="popover" role="dialog">
          <strong>{t("Add to your Home Screen")}</strong>
          <ol>
            <li>{t("Tap the Share button in Safari (the square with an arrow pointing up).")}</li>
            <li>{t("Choose Add to Home Screen.")}</li>
            <li>{t("Open it from the new icon. Notifications work only from there.")}</li>
          </ol>
          <button className="btn sm" onClick={() => setHelp(false)}>
            {t("Got it")}
          </button>
        </div>
      )}
    </span>
  );
}

const THEMES: [Theme, string][] = [
  ["system", t("Auto")],
  ["light", t("Light")],
  ["dark", t("Dark")],
];
const SIZES: [TextSize, string][] = [
  ["small", "S"],
  ["normal", "M"],
  ["large", "L"],
  ["xl", "XL"],
];

/** Top bar: light/dark theme and chat text size, remembered on this device. */
export function DisplayButton() {
  const [open, setOpen] = useState(false);
  const [d, setD] = useState<Display>(loadDisplay);
  const ref = useRef<HTMLSpanElement>(null);
  useEffect(() => {
    if (!open) return;
    const away = (e: Event) => ref.current && !ref.current.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("pointerdown", away);
    window.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("pointerdown", away);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  const set = (patch: Partial<Display>) => {
    const next = { ...d, ...patch };
    setD(next);
    saveDisplay(next);
    if (patch.lang && patch.lang !== d.lang) location.reload(); // texts are chosen at load
  };
  return (
    <span className="install" ref={ref}>
      <button className="btn ghost sm" onClick={() => setOpen((o) => !o)} title={t("Display: theme and text size")} aria-label={t("Display: theme and text size")} aria-expanded={open}>
        <Icon name="display" />
      </button>
      {open && (
        <div className="popover display-pop" role="dialog" aria-label="Display">
          <div className="display-row">
            <span className="muted small">{t("Theme")}</span>
            <div className="seg-inline" role="radiogroup" aria-label={t("Theme")}>
              {THEMES.map(([v, label]) => (
                <button key={v} role="radio" aria-checked={d.theme === v} className={d.theme === v ? "active" : ""} onClick={() => set({ theme: v })}>
                  {v === "light" ? <Icon name="sun" size={15} /> : v === "dark" ? <Icon name="moon" size={15} /> : null} {label}
                </button>
              ))}
            </div>
          </div>
          <div className="display-row">
            <span className="muted small">{t("Chat text")}</span>
            <div className="seg-inline" role="radiogroup" aria-label={t("Chat text")}>
              {SIZES.map(([v, label]) => (
                <button key={v} role="radio" aria-checked={d.text === v} className={d.text === v ? "active" : ""} onClick={() => set({ text: v })}>
                  {label}
                </button>
              ))}
            </div>
          </div>
          <div className="display-row">
            <span className="muted small">{t("Language")}</span>
            <div className="seg-inline" role="radiogroup" aria-label={t("Language")}>
              {(
                [
                  ["he", "עברית"],
                  ["en", "English"],
                ] as const
              ).map(([v, label]) => (
                <button key={v} role="radio" aria-checked={d.lang === v} className={d.lang === v ? "active" : ""} onClick={() => set({ lang: v })}>
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </span>
  );
}

/** For API keys and bot tokens. A plain text field drawn with dots: browsers
 *  only fill saved passwords into type="password" fields (and ignore
 *  autocomplete="off" there), so the admin's saved login never ends up here. */
export function SecretInput(props: React.InputHTMLAttributes<HTMLInputElement>) {
  return (
    <input
      {...props}
      type="text"
      autoComplete="off"
      autoCorrect="off"
      autoCapitalize="none"
      spellCheck={false}
      data-1p-ignore="true"
      data-lpignore="true"
      data-bwignore="true"
      data-form-type="other"
      className={`mono secret ${props.className ?? ""}`}
    />
  );
}
