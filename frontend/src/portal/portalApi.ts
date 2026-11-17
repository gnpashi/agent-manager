// The portal's own API (/api/portal/...), signed in with the portal cookie.
import { ApiError, BASE } from "../api";
import { ChatAgent } from "../pages/Chat";

export type Me = {
  email: string;
  name: string;
  status: "pending" | "approved" | "disabled";
  agents: (ChatAgent & { description: string })[];
  session_prefix: string;
  has_password: boolean;
};

export type Features = { google: boolean; email_reset: boolean };

export async function call<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${BASE}/api/portal${path}`, {
    method,
    credentials: "same-origin",
    headers: { "X-Requested-With": "agent-manager", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body ? JSON.stringify(body) : undefined,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data?.detail ?? res.statusText;
    if (Array.isArray(msg)) msg = msg.map((d: { msg: string }) => d.msg).join("; ");
    throw new ApiError(res.status, String(msg));
  }
  return data as T;
}
