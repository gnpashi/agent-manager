// Installable app (PWA) + push notifications.
import { useEffect, useState } from "react";
import { BASE, api } from "./api";

let registration: Promise<ServiceWorkerRegistration | null> | null = null;

export function registerServiceWorker(): Promise<ServiceWorkerRegistration | null> {
  if (!registration) {
    registration =
      "serviceWorker" in navigator && window.isSecureContext
        ? navigator.serviceWorker.register(`${BASE}/sw.js`, { scope: `${BASE}/` }).catch(() => null)
        : Promise.resolve(null);
  }
  return registration;
}

// The service worker tells an open page that a notification was tapped.
if ("serviceWorker" in navigator) {
  navigator.serviceWorker.addEventListener("message", (e) => {
    const data = e.data as { type?: string; url?: string } | null;
    if (data?.type !== "am-open" || !data.url) return;
    const target = new URL(data.url, location.href);
    if (target.pathname.replace(/\/$/, "") !== location.pathname.replace(/\/$/, "")) location.assign(target.href);
    else window.dispatchEvent(new CustomEvent("am:open-session", { detail: target.href }));
  });
}

export const isStandalone = () =>
  window.matchMedia("(display-mode: standalone)").matches || (navigator as unknown as { standalone?: boolean }).standalone === true;
export const isIOS = () =>
  /iPad|iPhone|iPod/.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);

type InstallEvent = Event & { prompt: () => Promise<void>; userChoice: Promise<{ outcome: string }> };
let deferred: InstallEvent | null = null;
const listeners = new Set<() => void>();
window.addEventListener("beforeinstallprompt", (e) => {
  e.preventDefault(); // we show our own button
  deferred = e as InstallEvent;
  listeners.forEach((f) => f());
});
window.addEventListener("appinstalled", () => {
  deferred = null;
  listeners.forEach((f) => f());
});

/** "prompt": the browser can install it (Android/desktop Chrome); "ios": show
 *  Add-to-Home-Screen instructions; null: already installed or not possible. */
export function useInstall(): { mode: "prompt" | "ios" | null; install: () => Promise<void> } {
  const [, force] = useState(0);
  useEffect(() => {
    const f = () => force((n) => n + 1);
    listeners.add(f);
    return () => void listeners.delete(f);
  }, []);
  const mode = isStandalone() ? null : deferred ? "prompt" : isIOS() ? "ios" : null;
  return {
    mode,
    install: async () => {
      if (!deferred) return;
      await deferred.prompt();
      await deferred.userChoice.catch(() => null);
      deferred = null;
      listeners.forEach((f) => f());
    },
  };
}

// ---- push
export type PushState = "unsupported" | "needs-install" | "denied" | "off" | "on";

function keyBytes(b64: string): Uint8Array {
  const s = atob(b64.replace(/-/g, "+").replace(/_/g, "/") + "=".repeat((4 - (b64.length % 4)) % 4));
  return Uint8Array.from(s, (c) => c.charCodeAt(0));
}

export async function pushState(): Promise<PushState> {
  if (!("Notification" in window) || !("PushManager" in window) || !("serviceWorker" in navigator)) {
    // iPhone/iPad: web push only works from the Home Screen app.
    return isIOS() && !isStandalone() ? "needs-install" : "unsupported";
  }
  const reg = await registerServiceWorker();
  if (!reg) return "unsupported";
  if (Notification.permission === "denied") return "denied";
  const sub = await reg.pushManager.getSubscription();
  if (!sub || Notification.permission !== "granted") return "off";
  // This device may be subscribed for a different login (or forgotten by the server).
  const { subscribed } = await api.pushStatus(sub.endpoint).catch(() => ({ subscribed: false }));
  return subscribed ? "on" : "off";
}

export async function enablePush(): Promise<PushState> {
  const reg = await registerServiceWorker();
  if (!reg) return "unsupported";
  const perm = await Notification.requestPermission();
  if (perm !== "granted") return perm === "denied" ? "denied" : "off";
  const { public_key } = await api.pushKey();
  let sub = await reg.pushManager.getSubscription();
  if (sub) {
    // A subscription made with another server key can't be reused.
    const current = sub.options.applicationServerKey;
    const same = current && btoa(String.fromCharCode(...new Uint8Array(current))) === btoa(String.fromCharCode(...keyBytes(public_key)));
    if (!same) {
      await sub.unsubscribe();
      sub = null;
    }
  }
  sub ??= await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: keyBytes(public_key) as BufferSource });
  await api.pushSubscribe(sub.toJSON());
  return "on";
}

export async function disablePush(): Promise<PushState> {
  const reg = await registerServiceWorker();
  const sub = await reg?.pushManager.getSubscription();
  if (sub) {
    await api.pushUnsubscribe(sub.endpoint).catch(() => {});
    await sub.unsubscribe().catch(() => {});
  }
  return "off";
}
