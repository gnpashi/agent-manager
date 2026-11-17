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
  has_openrouter_management_key: boolean;
  telegram_enabled: boolean;
  chat_enabled: boolean;
  self_publish: boolean;
  python: boolean;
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

export type PersonaFile = { name: string; help: string; exists: boolean; content: string };
export type AlertSettings = { enabled: boolean; chat_id: string; token_masked: string };
export type Versions = {
  default_image: string;
  latest: { tag: string; image: string; published_at: string; url: string } | null;
};

export type BackupInfo = {
  name: string;
  size: number;
  created_at: string;
  reason?: string;
  uploaded?: boolean;
  agents: { name: string; has_data: boolean; image: string }[];
  warnings?: string[];
};
export type BackupList = { backups: BackupInfo[]; schedule: { enabled: boolean; hour_utc: number; keep: number } };
export type RestoreResult = { restored: string[]; errors: Record<string, string> };

export type BatchRow = { line: number; name: string; bot_username: string; error: string };
export type BatchResult = {
  ok: boolean;
  error: string;
  items: BatchRow[];
  settings: { provider: string; model: string; allow_from: string[]; mem_limit: string; cpus: number };
  copied_files: string[];
  created?: Agent[];
};

export type Balance = {
  applicable: boolean;
  remaining?: number | null;
  source?: string;
  error?: string;
  fetched_at?: string;
  stale_since?: string;
};

export type ChatAttachment = {
  type?: string;
  url: string;
  filename: string;
  content_type?: string;
  size?: number;
  path?: string;
  error?: string;
  // A reply quote ({type: "reply"}): which message this one answers.
  message_id?: string;
  role?: string;
  excerpt?: string;
};
export type AssistantAction = {
  id: string;
  tool: string;
  summary: string;
  status: "pending" | "done" | "declined" | "failed";
  result?: string;
};
export type AssistantView = {
  config: { agent_id: string | null; agent_name: string | null; model: string; effective_model: string };
  messages: { id: number; role: "user" | "assistant"; content: string; action: AssistantAction | null; created_at: string | null }[];
};
export type Invite = {
  id: string;
  label: string;
  link: string;
  max_agents: number;
  used: number;
  expires_at: string | null;
  state: "active" | "used up" | "expired" | "disabled";
  settings: Record<string, unknown>;
  api_key_masked: string;
  created_at: string | null;
};
export type Counts ={ today: number; week: number; month: number };
export type UsageReport = {
  default_limit: number;
  timezone: string;
  agents: {
    id: string;
    name: string;
    owner: string | null;
    messages: Counts;
    last_message_at: string | null;
    cost_today: number | null;
    cost_month: number | null;
  }[];
  users: { id: string; email: string; status: string; agents: string[]; messages: Counts; limit: number | null }[];
};
export type ChatMessage = {
  message_id: string;
  role: "user" | "agent" | "system";
  kind: string;
  content: string;
  attachments: ChatAttachment[];
  created_at?: string;
  pending?: boolean;
  queued?: boolean; // written offline, waiting to be sent
};
export type ChatSession = { session_id: string; title: string; updated_at: string; messages: number; renamed?: boolean };
export type ChatIntro = { welcome: string; starters: string[] };
export type Reminder = {
  id: string;
  name: string;
  message: string;
  enabled: boolean;
  schedule: { kind?: string; atMs?: number; everyMs?: number; expr?: string; tz?: string };
  next_run_ms: number | null;
  channel: string;
  session_id: string;
};
export type ChatSearchHit = { session_id: string; title: string; message_id: string; role: string; snippet: string; created_at: string };
export type Uploaded = { path: string; name: string; size: number; content_type: string };
export type WorkspaceFile = { path: string; size: number; modified: number };

export type SiteStatus = {
  configured: boolean;
  warning?: string;
  files: number;
  bytes: number;
  has_index: boolean;
  last_modified: number | null;
  published: {
    url: string;
    site_name: string;
    admin_url: string;
    files: number;
    bytes: number;
    published_at: string | null;
  } | null;
  skipped?: string[];
};
export type VoiceSettings = { key_masked: string; model: string };
export type EmailSettings = {
  host: string;
  port: number;
  username: string;
  password_masked: string;
  from_addr: string;
  from_name: string;
  security: "starttls" | "ssl" | "none" | "http";
  configured: boolean;
};
export type GoogleSettings = { client_id: string; secret_masked: string; redirect_uri: string; portal_url: string };
export type NetlifySettings = { token_masked: string; prefix: string; account?: { name: string } | null };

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
  balance: (id: string, refresh = false) =>
    request<Balance>("GET", `/agents/${id}/balance${refresh ? "?refresh=1" : ""}`),
  chatSessions: (id: string) => request<ChatSession[]>("GET", `/agents/${id}/chat/sessions`),
  chatHistory: (id: string, session: string, before = "") =>
    request<ChatMessage[]>(
      "GET",
      `/agents/${id}/chat/history?session_id=${encodeURIComponent(session)}${before ? `&before=${encodeURIComponent(before)}` : ""}`,
    ),
  enableChat: (id: string) => request<Agent>("POST", `/agents/${id}/chat/enable`),
  renameChat: (id: string, session: string, title: string) =>
    request<void>("PATCH", `/agents/${id}/chat/sessions/${encodeURIComponent(session)}`, { title }),
  deleteChat: (id: string, session: string) => request<void>("DELETE", `/agents/${id}/chat/sessions/${encodeURIComponent(session)}`),
  searchChat: (id: string, q: string) => request<ChatSearchHit[]>("GET", `/agents/${id}/chat/search?q=${encodeURIComponent(q)}`),
  chatIntro: (id: string) => request<ChatIntro>("GET", `/agents/${id}/chat/intro`),
  saveChatIntro: (id: string, body: ChatIntro) => request<ChatIntro>("PUT", `/agents/${id}/chat/intro`, body),
  reminders: (id: string) => request<Reminder[]>("GET", `/agents/${id}/reminders`),
  cancelReminder: (id: string, jobId: string) => request<void>("DELETE", `/agents/${id}/reminders/${encodeURIComponent(jobId)}`),
  assistant: () => request<AssistantView>("GET", "/assistant"),
  assistantConfig: (agent_id: string, model = "") => request<AssistantView["config"]>("PUT", "/assistant/config", { agent_id, model }),
  assistantSend: (text: string) => request<AssistantView>("POST", "/assistant/message", { text }),
  assistantConfirm: (id: string, approve: boolean) => request<AssistantView>("POST", `/assistant/actions/${id}`, { approve }),
  assistantReset: () => request<AssistantView>("POST", "/assistant/reset"),
  invites: () => request<{ portal_url: string; invites: Invite[] }>("GET", "/invites"),
  createInvite: (body: Record<string, unknown>) => request<Invite>("POST", "/invites", body),
  updateInvite: (id: string, body: Record<string, unknown>) => request<Invite>("PATCH", `/invites/${id}`, body),
  deleteInvite: (id: string) => request<void>("DELETE", `/invites/${id}`),
  setPortalUrl: (url: string) => request<{ portal_url: string }>("PUT", "/invites/portal-url", { url }),
  usage: () => request<UsageReport>("GET", "/usage"),
  saveLimits: (default_limit: number, users: Record<string, number | null>) =>
    request<UsageReport>("PUT", "/usage/limits", { default_limit, users }),
  voiceStatus: () => request<{ enabled: boolean }>("GET", "/voice/status"),
  voiceMessage: async (id: string, audio: Blob) => {
    const res = await fetch(`${BASE}/api/agents/${id}/chat/voice`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "agent-manager", "Content-Type": audio.type || "audio/webm" },
      body: audio,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(res.status, String(data?.detail ?? res.statusText));
    return data as { attachment: ChatAttachment; transcript: string };
  },
  voiceSettings: () => request<VoiceSettings>("GET", "/settings/voice"),
  saveVoiceSettings: (api_key: string) => request<VoiceSettings>("PUT", "/settings/voice", { api_key }),
  pushKey: () => request<{ public_key: string }>("GET", "/push/key"),
  pushSubscribe: (sub: PushSubscriptionJSON) => request<void>("POST", "/push/subscribe", sub),
  pushUnsubscribe: (endpoint: string) => request<void>("POST", "/push/unsubscribe", { endpoint }),
  pushStatus: (endpoint: string) => request<{ subscribed: boolean }>("POST", "/push/status", { endpoint }),
  pushTest: () => request<{ sent: number }>("POST", "/push/test"),
  files: (id: string) => request<WorkspaceFile[]>("GET", `/agents/${id}/files`),
  deleteFile: (id: string, path: string) => request<void>("DELETE", `/agents/${id}/files?path=${encodeURIComponent(path)}`),
  uploadFile: async (id: string, file: File, folder = "uploads") => {
    const res = await fetch(
      `${BASE}/api/agents/${id}/files/upload?filename=${encodeURIComponent(file.name)}&folder=${folder}`,
      {
        method: "POST",
        credentials: "same-origin",
        headers: { "X-Requested-With": "agent-manager", "Content-Type": "application/octet-stream" },
        body: file,
      },
    );
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(res.status, String(data?.detail ?? res.statusText));
    return data as Uploaded;
  },
  fileUrl: (id: string, path: string, inline = false) =>
    `${BASE}/api/agents/${id}/files/download?path=${encodeURIComponent(path)}${inline ? "&inline=1" : ""}`,
  site: (id: string) => request<SiteStatus>("GET", `/agents/${id}/site`),
  publishSite: (id: string) => request<SiteStatus>("POST", `/agents/${id}/site/publish`),
  setSelfPublish: (id: string, enabled: boolean) => request<Agent>("POST", `/agents/${id}/site/self-publish`, { enabled }),
  setPython: (id: string, enabled: boolean) => request<Agent>("POST", `/agents/${id}/tools/python`, { enabled }),
  sandboxStatus: () => request<{ ready: boolean; building: boolean; error: string; image: string }>("GET", "/sandbox/status"),
  unpublishSite: (id: string) => request<SiteStatus>("POST", `/agents/${id}/site/unpublish`),
  emailSettings: () => request<EmailSettings>("GET", "/settings/email"),
  saveEmailSettings: (body: Partial<Omit<EmailSettings, "password_masked" | "configured">> & { password?: string }) =>
    request<EmailSettings>("PUT", "/settings/email", body),
  testEmail: (to: string) => request<{ ok: boolean }>("POST", "/settings/email/test", { to }),
  googleSettings: () => request<GoogleSettings>("GET", "/settings/google"),
  saveGoogleSettings: (body: { client_id: string; client_secret?: string }) => request<GoogleSettings>("PUT", "/settings/google", body),
  netlify: () => request<NetlifySettings>("GET", "/settings/netlify"),
  saveNetlify: (body: { token?: string; prefix?: string }) => request<NetlifySettings>("PUT", "/settings/netlify", body),
  users: () => request<import("./pages/UsersPage").PortalUser[]>("GET", "/users"),
  updateUser: (id: string, body: { status?: string; agent_ids?: string[]; name?: string }) =>
    request("PATCH", `/users/${id}`, body),
  setUserPassword: (id: string, password: string) => request("PUT", `/users/${id}/password`, { password }),
  deleteUser: (id: string) => request<void>("DELETE", `/users/${id}`),
  // User portal: the assistant's memory and instructions (the admin has no access).
  memory: (id: string) => request<{ files: PersonaFile[]; notes: WorkspaceFile[] }>("GET", `/agents/${id}/memory`),
  saveMemory: (id: string, name: string, content: string) => request("PUT", `/agents/${id}/memory/${name}`, { content }),
  clearMemory: (id: string) => request("POST", `/agents/${id}/memory/clear`),
  upgrade: (id: string, image: string) => request<Agent>("POST", `/agents/${id}/upgrade`, { image }),
  versions: () => request<Versions>("GET", "/picoclaw/versions"),
  alerts: () => request<AlertSettings>("GET", "/settings/alerts"),
  saveAlerts: (body: { token?: string; chat_id?: string; enabled?: boolean }) =>
    request<AlertSettings>("PUT", "/settings/alerts", body),
  detectChat: (token?: string) => request<{ chat_id: string; name: string }>("POST", "/settings/alerts/detect-chat", token ? { token } : {}),
  testAlert: (body: { token?: string; chat_id?: string }) => request("POST", "/settings/alerts/test", body),
  backups: () => request<BackupList>("GET", "/backups"),
  backupNow: () => request<BackupInfo>("POST", "/backups"),
  deleteBackup: (name: string) => request<void>("DELETE", `/backups/${name}`),
  restoreBackup: (name: string, agents: string[] | null, restoreSettings: boolean) =>
    request<RestoreResult>("POST", `/backups/${name}/restore`, { agents, restore_settings: restoreSettings }),
  uploadBackup: async (file: File) => {
    const res = await fetch(`${BASE}/api/backups/upload?filename=${encodeURIComponent(file.name)}`, {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "agent-manager", "Content-Type": "application/octet-stream" },
      body: file,
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new ApiError(res.status, String(data?.detail ?? res.statusText));
    return data as BackupInfo;
  },
  backupUrl: (name: string) => `${BASE}/api/backups/${name}`,
  batch: (body: Record<string, unknown>) => request<BatchResult>("POST", "/agents/batch", body),
  duplicate: (id: string, body: Record<string, unknown>) => request<Agent>("POST", `/agents/${id}/duplicate`, body),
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
