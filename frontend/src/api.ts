export type Agent = {
  id: string;
  name: string;
  description: string;
  status: "creating" | "starting" | "running" | "stopped" | "error" | "deleting";
  status_detail: string;
  image: string;
  provider: string;
  model: string;
  api_base: string;
  telegram_bot_username: string;
  allow_from: string[];
  exec_enabled: boolean;
  mem_limit: string;
  cpus: number;
  api_key_masked: string;
  telegram_token_masked: string;
  created_at: string;
  updated_at: string;
};

export type Provider = { id: string; label: string; default_model: string };
export type Meta = {
  providers: Provider[];
  image: string;
  max_agents: number;
  default_mem_limit: string;
  default_cpus: number;
};
export type AgentEvent = {
  id: number;
  agent_id: string | null;
  agent_name: string;
  action: string;
  details: string;
  created_at: string;
};
export type Stats = {
  stats: { memory_bytes: number; memory_limit_bytes: number; cpu_percent: number } | null;
  container: { status: string; health: string | null; started_at: string; restart_count: number } | null;
};

// Set by the backend in index.html when served under a sub-path, e.g. "/manager".
export const BASE: string = (window as unknown as { __BASE__?: string }).__BASE__ ?? "";

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const res = await fetch(`${BASE}/api${path}`, {
    method,
    credentials: "same-origin",
    headers: {
      "X-Requested-With": "agent-manager",
      ...(body !== undefined ? { "Content-Type": "application/json" } : {}),
    },
    body: body !== undefined ? JSON.stringify(body) : undefined,
  });
  if (res.status === 204) return undefined as T;
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    let msg = data?.detail ?? res.statusText;
    if (Array.isArray(msg)) msg = msg.map((d: { loc?: string[]; msg: string }) => `${d.loc?.slice(-1)[0] ?? ""}: ${d.msg}`).join("; ");
    if (res.status === 401 && path !== "/login") window.dispatchEvent(new Event("am:unauthorized"));
    throw new ApiError(res.status, String(msg));
  }
  return data as T;
}

export const api = {
  login: (username: string, password: string) => request<{ user: string }>("POST", "/login", { username, password }),
  logout: () => request("POST", "/logout"),
  me: () => request<{ user: string }>("GET", "/me"),
  meta: () => request<Meta>("GET", "/meta"),
  agents: () => request<Agent[]>("GET", "/agents"),
  agent: (id: string) => request<Agent>("GET", `/agents/${id}`),
  create: (body: Record<string, unknown>) => request<Agent>("POST", "/agents", body),
  update: (id: string, body: Record<string, unknown>) => request<Agent>("PATCH", `/agents/${id}`, body),
  power: (id: string, action: "start" | "stop" | "restart") => request<Agent>("POST", `/agents/${id}/${action}`),
  remove: (id: string) => request<void>("DELETE", `/agents/${id}`),
  logs: (id: string, tail = 300) => request<{ logs: string }>("GET", `/agents/${id}/logs?tail=${tail}`),
  stats: (id: string) => request<Stats>("GET", `/agents/${id}/stats`),
  events: (agentId?: string) => request<AgentEvent[]>("GET", `/events${agentId ? `?agent_id=${agentId}` : ""}`),
};

export function fmtBytes(n: number): string {
  if (n < 1024) return `${n} B`;
  if (n < 1024 ** 2) return `${(n / 1024).toFixed(0)} KB`;
  return `${(n / 1024 ** 2).toFixed(1)} MB`;
}

export function fmtTime(iso: string): string {
  const d = new Date(iso.endsWith("Z") || iso.includes("+") ? iso : iso + "Z");
  return d.toLocaleString();
}
