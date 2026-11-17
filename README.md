# Agent Manager

A small web app for running [PicoClaw](https://github.com/sipeed/picoclaw) AI agents in Docker. Each agent gets its own container, its own Telegram bot and its own LLM API key. A single admin creates, edits, starts, stops and deletes agents from the browser.

- **Backend:** FastAPI, Docker SDK, SQLite. Secrets are encrypted with Fernet.
- **Frontend:** React + Vite, served by the backend.
- **Deploy:** Caddy (automatic HTTPS), the app, and `docker-socket-proxy`, all in one compose file.

See [PLAN.md](PLAN.md) for the design.

## Install on a fresh cloud server (Ubuntu)

This repository is private, so the server reads it with a **deploy key**: a read-only key for this repository only.

```bash
# On the server, as your normal user:
ssh-keygen -t ed25519 -N "" -f ~/.ssh/agent_manager -C "agent-manager deploy key"
cat ~/.ssh/agent_manager.pub
```

Add the printed key in GitHub under **Settings → Deploy keys → Add deploy key**. Leave "Allow write access" unchecked. Then run:

```bash
printf 'Host github.com\n  IdentityFile ~/.ssh/agent_manager\n  IdentitiesOnly yes\n' >> ~/.ssh/config
git clone git@github.com:gnpashi/agent-manager.git ~/agent-manager
cd ~/agent-manager
sudo ./server-prep.sh        # Docker, Tailscale, firewall, auto security updates, swap
sudo tailscale up            # add the server to your tailnet
exit                         # log back in so the docker group applies
cd ~/agent-manager && ./setup.sh
```

To move from an existing server, copy `.env` into `~/agent-manager/` before running `./setup.sh`, then restore a backup. See [Moving to a new server](#moving-to-a-new-server).

## Deploy on a server

Requirements: a Linux server with Docker and Compose, plus a DNS name pointing at it.

```bash
git clone https://github.com/gnpashi/agent-manager.git && cd agent-manager
./setup.sh
```

`setup.sh` asks for the site address and an admin password. It then generates `.env` (password hash, session secret, encryption key), builds the image and starts the stack. The default address is a free `<ip>.sslip.io` hostname, so no domain is required. Ports 80 and 443 must be open.

To edit `.env` by hand instead, start from `.env.example`.

### Updating

```bash
~/agent-manager/update.sh
```

`update.sh` pulls the latest code, rebuilds, restarts the app and waits until it is healthy. It detects Tailscale or public mode on its own. Running agents and their data are not affected.

### Tailscale-only access

Choose option 1 in `setup.sh`. The app is published on `127.0.0.1:8000` only, Caddy is not started, and `tailscale serve` provides HTTPS at `https://<server>.<tailnet>.ts.net`. No ports are opened to the internet. This needs **MagicDNS** and **HTTPS Certificates** enabled in the Tailscale admin console (DNS page).

To do it by hand:

```bash
docker compose -f deploy/docker-compose.yml -f deploy/docker-compose.tailscale.yml --env-file .env up -d app
sudo tailscale serve --bg --set-path /manager 8000
```

### Sub-path

`BASE_PATH=/manager` in `.env` serves the whole site (UI, API, live logs) under `/manager/`. Leave it empty to serve at the root. The app also accepts requests whose prefix was already stripped by a proxy, so it works behind both kinds of reverse proxy.

Open `https://<SITE_ADDRESS>` and sign in.

### Creating an agent

1. In Telegram, message **@BotFather**, send `/newbot` and copy the token. Each agent needs its own bot.
2. Get your numeric Telegram user ID, for example from **@userinfobot**.
3. In the app, click **New agent**, choose the provider and model (for example DeepSeek / `deepseek-chat`), and paste the API key, bot token and your user ID.
4. The agent is ready when its status is **Running**. Message your bot.

The bot answers only the users in "Allowed Telegram users".

## Features

- **Privacy: the admin sees technical information only.** For every agent the admin panel has the status, resources, settings (model, keys, Telegram), events and logs, and nothing of its content: no chat, files, persona, memory, website files, reminders or data export. The API enforces this too: the admin app has no such routes. Duplicating an agent never copies its persona or memory. Agent logs are warnings and errors only (`log_level: warn`), because at "info" PicoClaw logs parts of answers and tool calls. Users chat with their agents in the user portal; one user can have several agents.
  - **My space (user portal):** users manage what's theirs. **Files** lists the agent's workspace (except the manager's `skills/`), with download, upload and delete. **Website** shows the site's address, with Publish and Take offline. **Memory** shows what the agent knows about them (`USER.md`, `memory/MEMORY.md`) and its daily notes, with editing and a "Forget everything about me" button. Its instructions and personality (`AGENT.md`, `SOUL.md`, `HEARTBEAT.md`) are there too.
  - **Usage (admin):** messages per agent and per user (today, 7 and 30 days), the last activity, and the OpenRouter spend per agent (today and this month, from the key's own figures). Counts only, never content.
  - **Invite links (admin → Invites):** a link that approves whoever signs up with it and creates their own agent at once. You choose the agents' model and API key (or copy them from an existing agent), a name prefix, the welcome message and suggestions, and whether they may publish websites. You also set how many agents the link can create and how long it's valid. After that, or once disabled, people who open it sign up the normal way and wait for approval. Set the portal's public address on the same page so links can be copied whole.
  - **Daily message limit:** a default for everyone and an optional limit per user, counted across all their agents from midnight in `AGENT_TIMEZONE`. Over the limit, the message isn't sent: the user sees why, and the text stays in the box. Voice messages count too. Telegram messages aren't counted.
  - **Limits:** this is enforced by the software, not by encryption. Whoever controls the server (and the nightly backups, which are encrypted with the server's key) can still read the data on disk.

- **Agents:** create, start, stop, restart, edit and delete; live logs; CPU and memory usage; event history.
- **Web chat (Chat tab):** talk to any agent from the site, with live streamed replies, separate conversations and history kept on the server. If the phone disconnects mid-reply, the reply is still saved.
  - **How it connects:** it uses PicoClaw's built-in `pico` channel. The manager reaches each agent over an internal Docker network (`picoclaw-chat`, no internet access), and each agent has its own random token. Agents created before this feature get an **Enable chat** button, which restarts them once.
  - **Files to the agent:** attach with 📎, drag-and-drop or paste. Files are saved in the agent's workspace under `uploads/`, and the agent is told their paths. Images are also sent inline, so vision models can see them.
  - **Files from the agent:** the agent sends files with its `send_file` tool. The manager keeps a copy under `/data/chat-files`, because PicoClaw deletes its own copy after about 30 minutes.
  - **Backups** include the chat history, conversation names, files sent in chat, voice recordings, the portal users and which agents are theirs. Restoring an agent brings its conversations back.
  - **While the agent works:** only the typing dots show. Once the answer is in, its thinking and tool calls are folded into **Show steps** above it.
  - **Conversations (☰):** switch, rename or delete conversations, and search all of them. A search result opens the conversation at that message. Deleting removes the transcript and the files the agent sent in it. The agent's own memory of the conversation, inside its workspace, stays.
  - **Copy:** every code block has a Copy button.
  - **Time:** every message shows when it was sent.
  - **Jump to the end:** when you scroll up, an arrow button takes you back down, and it says "New" if an answer arrived meanwhile.
  - **Retry / Edit:** under your last message, once the agent is done. Retry sends it again; Edit puts it back in the box (files included) to change and send. The agent keeps the earlier message in its memory.
  - **Welcome and suggestions:** a new conversation shows a welcome message and a few suggested first messages. Set them per agent in the agent's **Settings** tab (Chat welcome); a line ending with "…" is put in the text box to finish. Without them, a short greeting and general suggestions are shown.
  - **Stop:** while the agent works, Send becomes Stop. It sends PicoClaw's `/stop` for that conversation, which cancels the task in progress.
  - **Reminders tab (☰ → Reminders):** the scheduled reminders and repeating tasks, in plain words ("Every day at 09:00"), with Cancel. Users see only the ones from their own conversations. Cancelling restarts the agent for a few seconds, because PicoClaw keeps its jobs in memory.
  - **Hebrew:** the chat and the user portal are in Hebrew (right to left) or English, chosen per device in the Aa menu. The portal defaults to Hebrew, and the admin pages stay in English.
  - **Clear errors:** technical errors are shown as a plain explanation of what to do, with the original under "Details".
  - **Scheduled messages (reminders):** PicoClaw delivers a scheduled message only to an open connection of the conversation it was set in. The manager reads each agent's `workspace/cron/jobs.json` every minute and keeps those conversations connected, so a reminder is saved in the chat and sent as a push notification even when no chat page is open. Telegram reminders never needed this.
  - **Offline:** messages written without a connection wait ("Waiting for connection…"), also across a reload, and are sent in order when the connection is back.
  - **Images:** tap an image to see it full screen; tap again to zoom, or download it.
- **Display (Aa in the top bar):** light, dark or automatic theme, and chat text size, remembered per device. Icons are drawn in the text color, so they look the same on every device.
  - **"+" next to the text box:** a small menu to attach a file or record a voice message.
  - **Voice messages:** record in the chat; the recording is transcribed with Whisper on Groq (`whisper-large-v3`, `TRANSCRIBE_MODEL`). The agent receives the text, and the chat shows a player and the transcript. Turn it on by adding a Groq API key in **Settings**. The key stays encrypted on the server. Recordings are kept with the chat files, are deleted with the conversation, and can be up to 5 minutes long. Portal users can send up to 60 voice messages per hour, because transcription uses your key.
- **Install as an app:** the admin site and the portal can be installed on a phone's home screen (📲 in the top bar). On Android the browser installs it directly. On iPhone, use Safari's Share → **Add to Home Screen**.
- **Notifications (🔔 in the chat):** a push notification arrives when an agent finishes answering and the conversation isn't open on any screen, for example when the phone is locked. The setting is per device. Each portal user gets notified only about their own conversations, and the admin about the admin's.
  - **iPhone:** notifications work only from the installed app (iOS 16.4 or later).
  - **How it works:** standard Web Push, sent directly from the server to the browser's push service (Google, Apple, Mozilla or Microsoft). The message is end-to-end encrypted to the device. The signing keys are generated on first use and stored in the database.
  - **Contact address:** push services ask for one; set it with `PUSH_CONTACT` (default `mailto:admin@example.com`).
  - **While the agent is still working:** the manager keeps its connection to the agent for up to 30 minutes after you close the page, so the answer is saved and you're notified.
- **Websites on Netlify (Site tab):** ask an agent to build a website. It writes static files to `site/` in its workspace; a `website` skill tells every agent this convention.
  - **Publishing:** **Publish** puts the site on Netlify as that agent's own site, `https://<prefix>-<agent>.netlify.app`. Each agent's site is separate (isolated) and at the root of its address.
  - **Snapshots:** nothing goes live until you press Publish again. Unpublish, or deleting the agent, removes the Netlify site.
  - **Setup:** add a Netlify personal access token and a name prefix in **Settings**. The token stays encrypted on the server, and agents never see it.
  - **Static sites only:** HTML, CSS, JavaScript and assets. No server-side code.
- **Agents publish their own website:** every new agent gets a `publish_website` tool, and you can ask it in chat to "publish the site". The tool is an MCP server inside the admin app, at `/internal/mcp`.
  - **How the agent reaches it:** over the internal chat network, at `http://agent-manager:8000`.
  - **Security:** each agent has its own token and can publish only its own site. The Netlify token never leaves the manager.
  - **Limits:** at most one publish per 20 seconds, and 50 per day, per agent.
  - **Existing agents:** turn it on in the Site tab, under "Let the agent publish by itself" (this restarts the agent).
  - **Self-healing:** PicoClaw connects to its MCP servers only once, at startup. If the manager is unreachable at that moment, the agent's message loop never starts. The manager therefore restarts any agent that started without connecting, and only agents that have connected before.
- **Tool calls per answer:** agents may make up to 200 tool calls while answering one message (`AGENT_MAX_TOOL_ITERATIONS`; PicoClaw's own default is 50).
- **Parallel conversations:** an agent answers up to 3 conversations at the same time (`AGENT_MAX_PARALLEL_TURNS`; PicoClaw's own default is 1). More messages wait their turn. All conversations share one workspace, so two parallel tasks on the same files can overwrite each other. When the manager starts after an update that changes how configs are written, existing agents get the new config and a restart, once.
- **Assistant (admin → Assistant):** ask about agents, users, invites and usage in plain words, or ask for changes.
  - **Reading:** it reads status, users, invites, usage and events by itself.
  - **Changes:** creating an agent, start/stop/restart, turning tools on or off, approving or disabling a user, giving an agent to a user, daily limits, creating or disabling an invite. Each one is shown as a card, and nothing happens until you press **Confirm**.
  - **What it can't do:** delete anything; reach the internet or run code; see conversations or files. It sees technical information only, like the admin pages.
  - **How it runs:** inside the manager, not as a PicoClaw agent. It uses the model and API key of an agent you choose (so no key is typed in the chat), and new agents and invites always copy their model and key from an existing agent.
- **Python (agent Settings tab, or an invite's settings):** the agent gets a `run_python` tool. Each run is a new, short-lived container from the sandbox image: Python 3 with numpy, pandas, matplotlib, openpyxl, xlsxwriter, pypdf, python-docx, python-pptx, pillow, requests, beautifulsoup4, reportlab and python-bidi.
  - **What the code sees:** only the agent's workspace, mounted at `/workspace` with a volume subpath (needs Docker 26+). It never sees `config.json` with the agent's keys, which sits next to the workspace.
  - **Limits:** no capabilities, read-only root, 512 MB (`SANDBOX_MEMORY`), 1 CPU, 128 processes, 60 s by default and 300 s at most. Internet goes through its own network, where sandboxes can't reach the agents or each other.
  - **Files:** the code reads the user's files, and files it writes stay in the workspace; the agent is told which ones changed.
  - **The image** is built by the manager the first time an agent gets Python (a few minutes, about 600 MB), and again only when its recipe changes. The docker-proxy needs `BUILD: 1` for this (in the compose file). `SANDBOX_IMAGE` can name a prebuilt image instead, and `SANDBOX_BASE_IMAGE` the Python base image.
- **Local time:** agents run on Israel time (`AGENT_TIMEZONE=Asia/Jerusalem`), so the current time the agent sees, reminders and scheduled tasks use it, and summer/winter time switch automatically. A `local-time` skill tells the agent the zone and whether it's summer or winter time. Changing the zone recreates existing agents' containers when the manager starts; their data is kept, and stopped agents stay stopped.
- **Telegram is optional:** an agent can be web-chat only. You can connect or disconnect a bot later in Settings. "Allowed Telegram users" is required only when a bot is connected.
- **Files tab:** browse the agent's workspace, and upload, download or delete files.
- **Persona tab:** edit the agent's `AGENT.md` (instructions), `SOUL.md` (personality), `USER.md`, `HEARTBEAT.md` (periodic tasks) and `memory/MEMORY.md`. PicoClaw re-reads these files on change, so no restart is needed.
- **Telegram alerts** (Settings): a dedicated bot messages you when an agent goes down, when it recovers, and when an upgrade fails. At most one "down" alert per agent per 15 minutes; if the agent is still down after that, you get one reminder.
- **OpenRouter balance:** for agents on OpenRouter, the manager checks the balance every 5 minutes (`BALANCE_INTERVAL`) using the agent's own key. It writes the result to an `openrouter-balance` skill in the agent's workspace, and the remaining credit appears in the skill's description, which is in the agent's system prompt. So the agent can answer "how much credit is left?" without any tool call. The file is rewritten only when the figures change. The balance also shows on the agent page.
  - If the key has a spending limit, that limit is used.
  - For the account balance, OpenRouter requires a management key, which you can add in the agent's Settings tab.
  - The lower of the two is shown.
- **Duplicate** (agent page): creates a copy with a new name and its own bot token. The model, API key, allowed users and resources are copied. The persona and memory are copied too if you choose.
- **Batch** (dashboard, **+ Batch**): paste bot tokens one per line, or `name token` per line. Each agent's name comes from its bot's username. You can enter the settings once, or copy them (and the persona) from a template agent. **Check** validates every line first, and if any line fails, nothing is created.
- **Upgrade:** recreate an agent on a newer PicoClaw image while keeping its data. The new image is pulled first, and if it doesn't become healthy the agent is rolled back automatically. The page shows when a newer release exists (from GitHub releases or `PICOCLAW_IMAGE`).

## Backups

- **Automatic:** a backup runs every night at 03:00 UTC, and the last 14 are kept. Change this with `BACKUP_HOUR_UTC`, `BACKUP_KEEP` or `BACKUPS_ENABLED` in `.env`. A failed backup sends an alert.
- **Manual:** the **Backups** page has **Back up now**, **Download**, **Upload…** and **Restore…** (one agent or all of them).
- **Contents:** a backup holds every agent's settings, keys, persona, memory and workspace, plus the alert settings.
- **Encryption:** the file is encrypted with `SECRETS_KEY`. Restoring needs the same `.env`, so keep a copy of `.env` somewhere safe. Without it, backups cannot be opened.
- **Location:** backups are stored in the `app-data` volume, at `/data/backups`. To copy them off the server:
  ```bash
  docker compose -f deploy/docker-compose.yml cp app:/data/backups ./backups
  ```

### Moving to a new server

1. On the old server, open **Backups**, click **Back up now**, then **Download**.
2. Copy `~/agent-manager/.env` to the new server, in the same place.
3. On the new server, run `git clone …` and then `./setup.sh`. Answer **Y** to keep the existing `.env`.
4. Stop the agents on the old server, because two copies of the same bot conflict. Then on the new server, open **Backups**, click **Upload…**, then **Restore…**.

## CI and prebuilt images

GitHub Actions (`.github/workflows/ci.yml`) runs on every push:
- the backend tests, including real-Docker integration tests;
- the frontend build.

On `main` it also publishes `ghcr.io/<owner>/agent-manager:latest` and `:sha-<commit>`. `update.sh` and `setup.sh` pull that image instead of building it locally, and fall back to a local build if the pull fails.

If the repository is private, the image is private too. To let the server pull it, choose one:
- make the package public: on GitHub, go to **Packages → agent-manager → Package settings → Change visibility**;
- or log the server in with a token that has `read:packages`: `docker login ghcr.io -u <user>`.

## User portal (public chat for your users)

The portal is a separate app on port **8001**, the `portal` service in the compose file. People sign up there with an email and password. You approve them on the admin **Users** page and assign each one an agent (one user per agent). After that they see only the chat with that agent, including file attachments and their own conversations.

The portal app has no admin routes at all. Expose **only** this port to the internet. The admin app (8000) stays private on Tailscale.

### Expose it with a Cloudflare Tunnel

Add an ingress rule for a hostname that points at the portal. In `~/.cloudflared/config.yml`:

```yaml
ingress:
  - hostname: chat.example.com
    service: http://localhost:8001
  # ...your other rules...
  - service: http_status:404
```

Then run `cloudflared tunnel route dns <tunnel-name> chat.example.com` and restart `cloudflared`. If the tunnel is managed in the Cloudflare dashboard, add a **Public Hostname** with the service `http://localhost:8001` instead.

**Do not** point any hostname at port 8000.

### Notes

- **Real visitor IP:** rate limits (sign-up and login) use the real visitor IP from Cloudflare's `CF-Connecting-IP` header.
- **Sign-up alerts:** new sign-ups trigger a Telegram alert, if alerts are configured.
- **Portal title:** set `PORTAL_TITLE` in `.env` to change it (the default is "Chat").
- **Privacy:** users see only their own conversations. The admin sees only technical information, not users' conversations, files or websites.
- **Forgotten passwords:** users can reset their own password by email once an email account is set up in **Settings → Email** (for Gmail: turn on 2-Step Verification, create an app password at myaccount.google.com/apppasswords, press "Fill in Gmail's server", then send a test). The link works once, for an hour. You can still reset a password from the Users page; either way the user is signed out everywhere.
- **Hosts that block SMTP ports:** some VPS providers block outbound ports 25/465/587. In that case use the HTTP API in **Settings → Email**: server `api.resend.com`, port 443, security **HTTP API (Resend)**, the Resend API key in the password field, and a from address on a domain verified in Resend.
- **Sign in with Google:** in **Settings → Sign in with Google**, enter an OAuth client (Google Cloud → Credentials → OAuth client ID → Web application). Add the redirect URI shown there, which needs the portal address set on the Invites page. New Google accounts wait for approval like any sign-up, unless they came through an invite link.
- **My account:** users can change their password, download all their data (a zip with conversations, chat files and the agent's files, memory and website), and delete their account with everything in it.
- **Chat:** reply to a specific message (the agent sees which one), drafts are kept per conversation, and conversations with answers you haven't seen yet get a dot.

## Local development

```bash
# backend
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
cp ../.env.example .env   # fill in ADMIN_PASSWORD_HASH, SESSION_SECRET, SECRETS_KEY; add SECURE_COOKIES=false
.venv/bin/uvicorn app.main:app --reload

# frontend (separate terminal; proxies /api to :8000)
cd frontend && npm install && npm run dev
```

### Tests

```bash
cd backend
tests/fake_picoclaw/build.sh       # optional: builds a tiny fake PicoClaw image (needs Go) for the Docker integration test
.venv/bin/python -m pytest -q
```

- `test_unit.py` covers config rendering, encryption and Telegram validation.
- `test_api.py` covers the HTTP API against an in-memory Docker fake.
- `test_integration_docker.py` runs the full lifecycle against a real Docker daemon, using the fake image, and checks that no container or volume is left behind.

## How an agent is built

For each agent the manager:

1. Creates the volume `picoclaw-<name>-data`.
2. Runs `picoclaw onboard` once to seed the default workspace.
3. Creates the container `picoclaw-<name>` with:
   - `cap_drop=ALL` and `no-new-privileges`
   - 128 MB RAM and 0.5 CPU
   - no published ports, on the `picoclaw-agents` bridge network
4. Writes `config.json` (config schema v3) into the volume. The file enables Telegram, the chosen model and `restrict_to_workspace`; the shell `exec` tool is off unless you enable it.
5. Starts the container and waits for PicoClaw's `/health` endpoint to report healthy.

Every 30 seconds a background reconciler compares Docker's state with the database and flags crashed or missing containers.

Deleting an agent removes its container and its volume. Use **Download data** first to keep a tar of its workspace.

## Security notes

- Agent API keys and bot tokens are encrypted at rest with `SECRETS_KEY`. They are also stored in plaintext inside each agent's own volume, because PicoClaw has to read them.
- The socket proxy limits which Docker API *sections* the app can reach. It cannot limit the app to its own containers, so treat the app host as trusted.
- Back up the `app-data` volume (SQLite) and keep `SECRETS_KEY` safe. Without the key, the stored secrets cannot be decrypted.
