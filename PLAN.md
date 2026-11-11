# Agent Manager — Development Plan

A web app, running on a single server, that lets an admin create, manage and delete **PicoClaw** agents. Each agent runs in its own Docker container.

## 0. Decisions

| Topic | Decision |
|---|---|
| Users | Single admin only (no registration, no multi-tenancy) |
| Channels | Telegram only (for now) |
| API keys | Separate LLM API key per agent |
| Scale | ~10 concurrent agents |
| Language | English UI, no RTL/i18n |

## Status

MVP is implemented (milestones 1–5 and most of 6): backend, React UI, compose deployment, unit/API/real-Docker integration tests. Not yet done: a run against the real PicoClaw image with a real bot (blocked in the dev sandbox), Playwright E2E in CI, and backups.

Implementation notes that differ from the original plan:
- The frontend is built into the backend image and served by FastAPI. There is no separate frontend container.
- Image: `ghcr.io/sipeed/picoclaw:v0.3.1` (config schema v3). PicoClaw **does** expose `GET /health` on 18790, which the container health check uses.
- Secrets are written inline in `config.json`, a format v3 accepts. `.security.yml` is overwritten with an empty map so onboarding defaults cannot override them.
- Agent creation returns 202 right away. Image pull, onboard, start and health wait run in the background, and the UI polls.

---

## 1. PicoClaw background

- Lightweight Go AI assistant by Sipeed. Single binary, ~10–20 MB RAM, boots in under 1s.
- Official image: `docker.io/sipeed/picoclaw:<tag>`.
- All agent state lives in `/root/.picoclaw` inside the container:
  - `config.json`: models (`model_list`), channels (`channel_list`), `gateway` settings.
  - `.security.yml`: API keys and tokens (newer config versions).
  - `workspace/`: memory, files, skills.
- Server mode: `picoclaw gateway`. It needs `PICOCLAW_GATEWAY_HOST=0.0.0.0` to listen outside the container (port 18790).
- There is no documented health endpoint. Health is checked from the container state plus a TCP check on 18790.
- PicoClaw is pre-v1.0 and its config format changes (there is a `picoclaw migrate` command). **Pin an image tag**, never use `latest`.

**An "agent" = one `picoclaw gateway` container + one dedicated volume holding a generated `config.json` / `.security.yml`.**

### What Telegram-only buys us
- Telegram uses long polling. Agent containers need **no inbound ports and no public URLs**: no port publishing and no per-agent webhook routing.
- Each agent needs its **own bot token**. Two agents polling the same token conflict (Telegram returns 409). The app enforces token uniqueness.
- The bot token is validated at creation time via `https://api.telegram.org/bot<token>/getMe`, which also shows the bot's `@username` in the UI.

---

## 2. Architecture

```
 Browser ──HTTPS──► Caddy (TLS)
                      └──► App (FastAPI API + React static build) ── SQLite
                                 │
                                 └──► docker-socket-proxy ──► Docker Engine
                                                                │
                                          agent-<id> containers (sipeed/picoclaw:<pinned>)
                                          on network "agents-net" (egress only)
```

| Component | Choice | Why |
|---|---|---|
| Backend | Python 3.12, FastAPI, `docker` SDK | Simple, async, mature Docker SDK |
| DB | SQLite (SQLAlchemy + Alembic) | One server, ~10 agents |
| Frontend | React + Vite + TypeScript + Tailwind | Fast to build |
| Live logs | WebSocket from the backend | Streams `docker logs -f` |
| Reverse proxy | Caddy | Automatic TLS |
| Docker access | `tecnativa/docker-socket-proxy` | Don't hand `docker.sock` to the web app |
| Deploy | One `docker-compose.yml` | |

**Server sizing for ~10 agents:** 2 vCPU / 2–4 GB RAM is plenty. Agents get a 128 MB cap each (~1.3 GB worst case); the manager stack uses about 300 MB.

---

## 3. Data model

**agents**
`id (uuid), name, description, status (creating|running|stopped|error|deleting), image_tag, container_id, volume_name, provider, model, telegram_bot_username, telegram_allow_from (json list of user IDs), mem_limit, cpu_limit, created_at, updated_at`

**agent_secrets**
`agent_id, kind (llm_api_key|telegram_token), value_encrypted`
Encrypted with Fernet. The key comes from the server env (`SECRETS_KEY`). `telegram_token` gets a uniqueness check via a hash column.

**events** (audit log)
`id, agent_id, action, details, created_at`

No users table. The admin login comes from env: `ADMIN_USERNAME` and `ADMIN_PASSWORD_HASH` (argon2).

---

## 4. Agent lifecycle

### Create: `POST /api/agents`
Input: name, provider + model, LLM API key, Telegram bot token, `allow_from` (Telegram user IDs), optional resource limits.

1. Validate input. Call Telegram `getMe` and reject the request if the token is invalid or already used by another agent.
2. Insert a DB row with `status=creating`. Store the encrypted secrets.
3. Create the volume `agent-<id>-data`.
4. Render `config.json` and `.security.yml` from Jinja2 templates matched to the pinned PicoClaw version:
   - `model_list` with a single entry for the chosen provider/model and its API key.
   - `channel_list` with Telegram enabled, the token and `allow_from`.
   - `restrict_to_workspace: true`, `exec` tool **disabled** by default.
5. Write both files into the volume with `put_archive` on a short-lived helper container.
6. Create the container:
   - image `sipeed/picoclaw:<pinned-tag>`, command `picoclaw gateway`
   - env `PICOCLAW_GATEWAY_HOST=0.0.0.0`, `PICOCLAW_LOG_LEVEL=info`
   - mount `agent-<id>-data:/root/.picoclaw`
   - labels `agent-manager=true`, `agent-manager.id=<id>`
   - `mem_limit=128m`, `nano_cpus=0.5e9`, `pids_limit=256`
   - `restart_policy=unless-stopped`
   - network `agents-net` (internet egress, no access to the manager stack), no published ports
   - `cap_drop=["ALL"]`, `security_opt=["no-new-privileges"]`
7. Start the container and wait up to 30s for a healthy state (running + port 18790 open). On success set `status=running`. On failure set `status=error` and save the last log lines.

### Other operations
- `POST /api/agents/{id}/start|stop|restart`
- `PATCH /api/agents/{id}`: edit model, keys or `allow_from`. Re-renders the config and restarts.
- `GET /api/agents/{id}/logs?tail=200` and `WS /api/agents/{id}/logs/stream`
- `GET /api/agents/{id}/stats`: CPU and memory from `container.stats(stream=False)`
- Optional: `POST /api/agents/{id}/test` runs `picoclaw agent -m "ping"` via `exec` as a quick sanity check.

### Delete: `DELETE /api/agents/{id}`
1. Set `status=deleting`.
2. Stop the container (10s timeout) and remove it.
3. Remove the volume. Optional "export first" downloads the volume as a `.tar.gz`.
4. Delete the secrets, record an event, delete the row.

### Reconciler (background task, every 30s)
- Compares DB rows with containers labelled `agent-manager=true`.
- Updates statuses (for example, a crashed container becomes `error`).
- Flags orphan containers and volumes.
- Retries or cleans up rows stuck in `creating` or `deleting`.

---

## 5. UI (English)

- **Login**: username/password. Session in an httpOnly, Secure, SameSite=Strict cookie.
- **Dashboard**: agents table with name, status badge, `@bot_username`, model, memory/CPU, uptime and Start / Stop / Restart / Delete actions.
- **New agent form** (one page):
  1. Name and description
  2. Provider (OpenAI / Anthropic / DeepSeek / OpenRouter / Ollama…), model, API key
  3. Telegram bot token (validated live, shows `@username`) and allowed Telegram user IDs
  4. Advanced (collapsed): memory/CPU limits, enable the `exec` tool
  5. Create, with live progress
- **Agent page**: details, edit form, live logs, resource usage, event history.
- **Delete**: confirmation dialog in which the admin types the agent name, plus an "export data first" checkbox.

---

## 6. Security

- The backend reaches Docker only through the socket proxy, with minimal permissions (containers, volumes, networks, exec; no build, swarm or images-delete).
- The backend only operates on containers labelled `agent-manager=true`.
- Secrets are encrypted at rest, never logged, and masked in the UI (last 4 characters only).
- Agent containers run with dropped capabilities, `no-new-privileges`, resource limits, an isolated network and no inbound ports.
- The `exec` tool is off by default.
- `allow_from` is required, so a bot only answers the configured Telegram users.
- HTTPS only, login rate limiting, CSRF protection.
- A hard cap on agent count (env `MAX_AGENTS`, default 15).

---

## 7. Repo layout

```
agent-manager/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── api/                 # auth.py, agents.py, logs.py
│   │   ├── services/
│   │   │   ├── docker_service.py    # thin wrapper over the docker SDK
│   │   │   ├── agent_service.py     # lifecycle orchestration
│   │   │   ├── config_renderer.py   # config.json / .security.yml
│   │   │   └── telegram.py          # getMe validation
│   │   ├── templates/picoclaw/<version>/
│   │   ├── models.py  db.py  security.py  settings.py
│   │   └── workers/reconciler.py
│   ├── tests/
│   └── Dockerfile
├── frontend/
│   ├── src/                     # pages, components, api client
│   └── Dockerfile
├── deploy/
│   ├── docker-compose.yml       # caddy, backend, frontend, socket-proxy
│   └── Caddyfile
├── .env.example
└── README.md
```

---

## 8. Milestones

| # | Milestone | Deliverables | Estimate |
|---|---|---|---|
| 0 | POC | Run `picoclaw gateway` in Docker by hand with a minimal config and a Telegram bot; pin the image tag; capture a known-good config template | 1 day |
| 1 | Backend skeleton | FastAPI, settings, DB and migrations, `DockerService` (create/start/stop/remove/logs), unit tests | 2 days |
| 2 | Full lifecycle | Config renderer, Telegram validation, create/delete including volume, health check, reconciler | 2–3 days |
| 3 | Admin auth and secrets | Env-based admin login, sessions, Fernet encryption | 1 day |
| 4 | Frontend | Login, dashboard, new-agent form, agent page, delete flow | 3 days |
| 5 | Logs and stats | WebSocket log streaming, stats | 1 day |
| 6 | Deployment | Production compose, Caddy + TLS, socket proxy, backup of SQLite and volumes | 1 day |
| 7 | Hardening | Rate limiting, audit log view, Playwright E2E | 1–2 days |

**MVP** = milestones 0–3 plus a basic UI (list / create / delete), about one week.

---

## 9. Testing

- **Unit**: config renderer (snapshot tests against the pinned version's example config), validation, encryption.
- **Integration** against a real Docker daemon: create → running → delete → assert no leftover container or volume.
- **E2E**: Playwright through login → create → see running → delete.

---

## 10. Risks

- **PicoClaw config changes before v1.0.** Mitigation: pin the tag, keep templates per version, and run `picoclaw migrate` on upgrade.
- **Shared bot tokens.** Mitigation: uniqueness check plus `getMe` validation.
- **LLM cost.** Each agent uses its own key, so spend is per-key. A later option is to show token usage if PicoClaw exposes it.
