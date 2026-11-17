"""Agent lifecycle: create, start/stop/restart, update, delete, reconcile."""

import logging
import re
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import crypto
from ..models import Agent, AgentSecret, AgentStatus, AppSetting, Event, PublishedSite
from ..settings import get_settings
from .docker_service import PICOCLAW_HOME, DockerService
from . import openrouter
from .notifier import notify
from .picoclaw_config import PROVIDERS, AgentConfigInput, normalize_allow_entry, render_config
from .telegram import TelegramError, check_token_format, get_bot_username

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(minutes=10)
WORKSPACE = f"{PICOCLAW_HOME}/workspace"
# Persona/instruction files PicoClaw reads from the workspace. It re-reads them
# when their mtime changes, so edits apply without a restart.
PERSONA_FILES: dict[str, str] = {
    "AGENT.md": "Role and instructions: what the agent does and how it should behave.",
    "SOUL.md": "Personality, tone and values.",
    "USER.md": "Facts about the people it talks to (names, preferences, language).",
    "HEARTBEAT.md": "Periodic tasks. Checked every 30 minutes; leave empty to disable.",
    "memory/MEMORY.md": "Long-term memory. The agent also writes here itself.",
}
MAX_PERSONA_BYTES = 256 * 1024
ALERT_COOLDOWN = timedelta(minutes=15)
# Process-local alert state (one manager process):
#   _last_down: agent_id -> time of the last "down" alert (cooldown survives recovery,
#               so a crash loop doesn't alert on every restart)
#   _down_open: agents we told the admin are down and haven't reported recovered yet
_last_down: dict[str, datetime] = {}
# (agent_id, container StartedAt) -> self-heal restarts done for that start
_mcp_heals: dict[tuple[str, str], int] = {}
MCP_GRACE = timedelta(seconds=90)
_down_open: set[str] = set()
IMAGE_RE = re.compile(r"^[a-z0-9][a-z0-9._/:@-]{2,254}$")
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
# Overwrites any .security.yml written by `picoclaw onboard`, so it cannot
# override the values we write to config.json.
SECURITY_YML = b"# Managed by agent-manager. Secrets live in config.json.\n{}\n"


def _slug(username: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", username.lower()).strip("-")[:32].strip("-")
    return s if len(s) >= 3 else ""


class AgentError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _event(db: Session, agent: Agent | None, action: str, details: str = "", agent_name: str = "") -> None:
    db.add(
        Event(
            agent_id=agent.id if agent else None,
            agent_name=agent.name if agent else agent_name,
            action=action,
            details=details[:2000],
        )
    )


def _secret(agent: Agent, kind: str) -> str:
    for s in agent.secrets:
        if s.kind == kind:
            return crypto.decrypt(s.value_encrypted)
    return ""


def _set_secret(agent: Agent, kind: str, value: str) -> None:
    for s in agent.secrets:
        if s.kind == kind:
            s.value_encrypted = crypto.encrypt(value)
            return
    agent.secrets.append(AgentSecret(kind=kind, value_encrypted=crypto.encrypt(value)))


def _config_files(agent: Agent) -> dict[str, bytes]:
    cfg = AgentConfigInput(
        provider=agent.provider,
        model=agent.model,
        api_key=_secret(agent, "llm_api_key"),
        telegram_token=_secret(agent, "telegram_token"),
        allow_from=agent.allow_from,
        api_base=agent.api_base,
        exec_enabled=agent.exec_enabled,
        pico_token=_secret(agent, "pico_token"),
        mcp_url=get_settings().agent_mcp_url if _secret(agent, "mcp_token") else "",
        mcp_token=_secret(agent, "mcp_token"),
        max_tool_iterations=get_settings().agent_max_tool_iterations,
        max_parallel_turns=get_settings().agent_max_parallel_turns,
    )
    return {"config.json": render_config(cfg), ".security.yml": SECURITY_YML}


# Manager tools (MCP) an agent may use. The connection exists when any is on
# (secret "mcp_token"); flags are stored with the agent's secrets so backups
# carry them. Agents from before the flags: the token alone means publishing.
def has_tool(agent: Agent, tool: str) -> bool:
    if not _secret(agent, "mcp_token"):
        return False
    if tool == "publish":
        return not _secret(agent, "flag_no_publish")
    if tool == "python":
        return bool(_secret(agent, "flag_python"))
    return False


def config_rev() -> str:
    """Changes when the manager writes agent configs differently, so existing
    agents are brought up to date once (see AgentService.bring_up_to_date)."""
    s = get_settings()
    return f"3;iter={s.agent_max_tool_iterations};parallel={s.agent_max_parallel_turns};log=warn"


def parse_docker_time(value: str) -> datetime | None:
    """Docker timestamps have nanoseconds ("2026-11-16T10:00:00.123456789Z");
    Python parses at most microseconds."""
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$", value or "")
    if not m:
        return None
    frac = (m.group(2) or "")[:6].ljust(6, "0")
    tz = m.group(3) or "Z"
    try:
        return datetime.fromisoformat(f"{m.group(1)}.{frac}{'+00:00' if tz == 'Z' else tz}")
    except ValueError:
        return None


def _no_telegram_hash(agent_id: str) -> str:
    """Placeholder for the (unique, non-null) token hash column on agents
    without a Telegram bot."""
    return f"none:{agent_id}"


def has_telegram(agent: Agent) -> bool:
    return bool(_secret(agent, "telegram_token"))


def _new_pico_token() -> str:
    import secrets as _s

    return _s.token_urlsafe(32)


def _clean_allow_from(values: list[str], required: bool = True) -> list[str]:
    out = []
    for v in values or []:
        v = normalize_allow_entry(v)
        if v and v not in out:
            out.append(v)
    if not out and required:
        raise AgentError("At least one allowed Telegram user ID or username is required")
    return out


class AgentService:
    def __init__(self, db: Session, docker_service: DockerService | None = None):
        self.db = db
        self._docker = docker_service
        self.s = get_settings()

    @property
    def docker(self) -> DockerService:
        if self._docker is None:
            self._docker = DockerService()
        return self._docker

    # ---------- queries ----------
    def all(self) -> list[Agent]:
        return list(self.db.scalars(select(Agent).order_by(Agent.created_at)))

    def get(self, agent_id: str) -> Agent:
        agent = self.db.get(Agent, agent_id)
        if not agent:
            raise AgentError("Agent not found", 404)
        return agent

    def events(self, agent_id: str | None = None, limit: int = 100) -> list[Event]:
        q = select(Event).order_by(Event.id.desc()).limit(limit)
        if agent_id:
            q = q.where(Event.agent_id == agent_id)
        return list(self.db.scalars(q))

    # ---------- validation ----------
    def _validate_common(self, provider: str, model: str) -> None:
        if provider not in PROVIDERS:
            raise AgentError(f"Unsupported provider '{provider}'")
        if not model.strip():
            raise AgentError("Model is required")

    def _check_token_unique(self, token_hash: str, exclude_id: str | None = None) -> None:
        q = select(Agent).where(Agent.telegram_token_hash == token_hash)
        other = self.db.scalars(q).first()
        if other and other.id != exclude_id:
            raise AgentError(f"This Telegram bot token is already used by agent '{other.name}'", 409)

    # ---------- create ----------
    def create(
        self,
        *,
        name: str,
        description: str,
        provider: str,
        model: str,
        api_key: str,
        api_base: str,
        telegram_token: str,
        allow_from: list[str],
        exec_enabled: bool = False,
        mem_limit: str | None = None,
        cpus: float | None = None,
    ) -> Agent:
        name = name.strip().lower()
        if not NAME_RE.match(name):
            raise AgentError("Name must be 3-32 chars: lowercase letters, digits and dashes")
        if self.db.scalars(select(Agent).where(Agent.name == name)).first():
            raise AgentError(f"An agent named '{name}' already exists", 409)
        if len(self.all()) >= self.s.max_agents:
            raise AgentError(f"Agent limit reached ({self.s.max_agents})", 409)
        self._validate_common(provider, model)
        if not api_key.strip() and provider != "ollama":
            raise AgentError("API key is required")
        telegram_token = (telegram_token or "").strip()
        agent_id = str(uuid.uuid4())
        if telegram_token:
            allow_from = _clean_allow_from(allow_from)
            token_hash = crypto.token_fingerprint(telegram_token)
            self._check_token_unique(token_hash)
            bot_username = get_bot_username(telegram_token)
        else:  # web chat only
            allow_from = _clean_allow_from(allow_from, required=False)
            token_hash, bot_username = _no_telegram_hash(agent_id), ""

        agent = Agent(
            id=agent_id,
            name=name,
            description=description.strip(),
            status=AgentStatus.CREATING,
            image=self.s.picoclaw_image,
            volume_name="",
            provider=provider,
            model=model.strip(),
            api_base=api_base.strip(),
            telegram_bot_username=bot_username,
            telegram_token_hash=token_hash,
            allow_from=allow_from,
            exec_enabled=exec_enabled,
            mem_limit=mem_limit or self.s.agent_mem_limit,
            cpus=cpus or self.s.agent_cpus,
        )
        agent.volume_name = f"picoclaw-{name}-data"
        _set_secret(agent, "llm_api_key", api_key.strip())
        if telegram_token:
            _set_secret(agent, "telegram_token", telegram_token)
        _set_secret(agent, "pico_token", _new_pico_token())
        _set_secret(agent, "mcp_token", _new_pico_token())  # agent can publish its own website
        self.db.add(agent)
        _event(self.db, agent, "create_requested", f"{provider}/{model}")
        self.db.commit()
        return agent

    # ---------- batch / duplicate ----------
    def plan_batch(
        self,
        *,
        items: list[dict],
        template_agent_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        api_key: str = "",
        api_base: str | None = None,
        allow_from: list[str] | None = None,
        exec_enabled: bool | None = None,
        mem_limit: str | None = None,
        cpus: float | None = None,
        description: str = "",
        name_prefix: str = "agent",
        copy_persona: bool = False,
        copy_memory: bool = False,
    ) -> dict:
        """Validate a batch without creating anything.

        Returns {"ok", "error", "items": [{line, name, bot_username, error}], "settings", "seed_files"}.
        Every item is checked; nothing is created unless all pass.
        """
        tpl = self.get(template_agent_id) if template_agent_id else None

        def pick(value, attr, default):
            if value not in (None, "", []):
                return value
            return getattr(tpl, attr) if tpl else default

        settings = {
            "provider": pick(provider, "provider", ""),
            "model": (pick(model, "model", "") or "").strip(),
            "api_base": (pick(api_base, "api_base", "") or "").strip(),
            "allow_from": pick(allow_from, "allow_from", []),
            "exec_enabled": pick(exec_enabled, "exec_enabled", False),
            "mem_limit": pick(mem_limit, "mem_limit", self.s.agent_mem_limit),
            "cpus": pick(cpus, "cpus", self.s.agent_cpus),
            "description": description.strip() or (tpl.description if tpl else ""),
        }
        key = api_key.strip() or (_secret(tpl, "llm_api_key") if tpl else "")
        out: dict = {"ok": False, "error": "", "items": [], "settings": settings, "seed_files": {}, "api_key": key}
        try:
            self._validate_common(settings["provider"], settings["model"])
            if not key and settings["provider"] != "ollama":
                raise AgentError("API key is required")
            needs_telegram = any((it.get("telegram_token") or "").strip() for it in items)
            settings["allow_from"] = _clean_allow_from(settings["allow_from"], required=needs_telegram)
            if not items:
                raise AgentError("Add at least one line")
            existing = self.all()
            if len(existing) + len(items) > self.s.max_agents:
                raise AgentError(
                    f"That would make {len(existing) + len(items)} agents; the limit is {self.s.max_agents}"
                )
        except AgentError as e:
            out["error"] = str(e)
            return out

        taken = {a.name for a in existing}
        seen_tokens: set[str] = set()
        counter = 1
        for i, it in enumerate(items):
            row = {"line": it.get("line", i + 1), "name": "", "bot_username": "", "error": ""}
            out["items"].append(row)
            token = (it.get("telegram_token") or "").strip()
            try:
                h = ""
                if token:  # no token = web chat only
                    check_token_format(token)
                    h = crypto.token_fingerprint(token)
                    if h in seen_tokens:
                        raise AgentError("Same bot token appears twice in this batch")
                    seen_tokens.add(h)
                    self._check_token_unique(h)
                    row["bot_username"] = get_bot_username(token)
                explicit = (it.get("name") or "").strip().lower()
                if explicit:
                    if not NAME_RE.match(explicit):
                        raise AgentError(f"Invalid name '{explicit}' (3-32 chars: a-z, 0-9, -)")
                    if explicit in taken:
                        raise AgentError(f"Name '{explicit}' is already used")
                    name = explicit
                else:
                    base = _slug(row["bot_username"])
                    if not base:
                        while f"{name_prefix}-{counter}" in taken:
                            counter += 1
                        base = f"{name_prefix}-{counter}"
                    name, n = base, 2
                    while name in taken:
                        name = f"{base[:29]}-{n}"
                        n += 1
                    if not NAME_RE.match(name):
                        raise AgentError(f"Could not derive a valid name from '{base}'; give one explicitly")
                taken.add(name)
                row["name"] = name
                row["_token"], row["_hash"] = token, h
            except (AgentError, TelegramError) as e:
                row["error"] = str(e)

        if tpl and (copy_persona or copy_memory) and tpl.container_id:
            for fname in PERSONA_FILES:
                is_memory = fname.startswith("memory/")
                if (is_memory and not copy_memory) or (not is_memory and not copy_persona):
                    continue
                data = self.docker.read_file(tpl.container_id, self._persona_path(fname))
                if data is not None:
                    out["seed_files"][f"workspace/{fname}"] = data
        out["ok"] = not any(r["error"] for r in out["items"])
        if not out["ok"]:
            out["error"] = "Fix the highlighted lines; nothing was created."
        return out

    def create_batch(self, plan: dict) -> list[Agent]:
        """Create the agents of a validated plan (from plan_batch). Provision them afterwards."""
        if not plan["ok"]:
            raise AgentError(plan["error"] or "Batch is not valid")
        s = plan["settings"]
        agents = []
        for row in plan["items"]:
            agent_id = str(uuid.uuid4())
            agent = Agent(
                id=agent_id,
                name=row["name"],
                description=s["description"],
                status=AgentStatus.CREATING,
                image=self.s.picoclaw_image,
                volume_name=f"picoclaw-{row['name']}-data",
                provider=s["provider"],
                model=s["model"],
                api_base=s["api_base"],
                telegram_bot_username=row["bot_username"],
                telegram_token_hash=row["_hash"] or _no_telegram_hash(agent_id),
                allow_from=s["allow_from"],
                exec_enabled=s["exec_enabled"],
                mem_limit=s["mem_limit"],
                cpus=s["cpus"],
            )
            _set_secret(agent, "llm_api_key", plan["api_key"])
            if row["_token"]:
                _set_secret(agent, "telegram_token", row["_token"])
            _set_secret(agent, "pico_token", _new_pico_token())
            _set_secret(agent, "mcp_token", _new_pico_token())
            self.db.add(agent)
            _event(self.db, agent, "create_requested", f"{s['provider']}/{s['model']} (batch)")
            agents.append(agent)
        self.db.commit()
        return agents

    def provision(self, agent_id: str, seed_files: dict[str, bytes] | None = None) -> None:
        """Slow part of creation (pull image, onboard, start). Runs in the background.
        seed_files (paths relative to ~/.picoclaw) are written before the first start."""
        agent = self.get(agent_id)
        d = self.docker
        try:
            d.ensure_network()
            d.ensure_image(agent.image)
            d.create_volume(agent.volume_name, agent.id)
            d.run_onboard(agent.image, agent.volume_name, agent.id)
            self._create_and_start(agent, agent.image, seed_files)
            if self._await_health(agent, "created"):
                self._refresh_balance_quietly(agent)
                try:
                    self.ensure_website_skill(agent)
                    self.ensure_time_skill(agent)
                except Exception:  # noqa: BLE001
                    log.exception("manager skills failed for %s", agent.name)
        except Exception as e:  # noqa: BLE001 - surface any Docker error to the UI
            log.exception("provisioning %s failed", agent.name)
            self._set_error(agent, f"Provisioning failed: {e}")
            self.db.commit()

    def _write_config(self, agent: Agent, cid: str) -> None:
        self.docker.write_files(cid, _config_files(agent))
        key = f"config_rev:{agent.id}"
        row = self.db.get(AppSetting, key)
        if row is None:
            self.db.add(AppSetting(key=key, value=config_rev()))
        else:
            row.value = config_rev()
        self.db.commit()

    def _create_and_start(self, agent: Agent, image: str, seed_files: dict[str, bytes] | None = None) -> None:
        """Create the agent container from `image` on its existing volume, write config, start."""
        agent.container_id = self.docker.create_agent_container(
            agent_id=agent.id,
            name=agent.name,
            image=image,
            volume=agent.volume_name,
            mem_limit=agent.mem_limit,
            cpus=agent.cpus,
        )
        agent.image = image
        self.db.commit()
        self._write_config(agent, agent.container_id)
        if seed_files:
            self.docker.write_files(agent.container_id, seed_files)
        self.docker.start(agent.container_id)

    def _set_error(self, agent: Agent, detail: str, alert: bool = True) -> None:
        agent.status = AgentStatus.ERROR
        agent.status_detail = detail
        _event(self.db, agent, "error", detail)
        if alert:
            self._alert_down(agent, detail)

    def _alert_down(self, agent: Agent, detail: str, still: bool = False) -> None:
        now = datetime.now(timezone.utc)
        last = _last_down.get(agent.id)
        if last and now - last < ALERT_COOLDOWN:
            return  # crash loop: don't spam; a "still down" reminder follows after the cooldown
        _last_down[agent.id] = now
        _down_open.add(agent.id)
        first_line = detail.strip().splitlines()[0] if detail.strip() else "unknown error"
        verb = "is still down" if still else "is down"
        notify(self.db, f"⚠️ Agent '{agent.name}' {verb}\n{first_line}")

    def _alert_recovered_if_healthy(self, agent: Agent, health: str | None) -> None:
        if agent.id in _down_open and agent.status == AgentStatus.RUNNING and health == "healthy":
            _down_open.discard(agent.id)
            notify(self.db, f"✅ Agent '{agent.name}' is running again")

    def _await_health(self, agent: Agent, action: str, alert: bool = True) -> bool:
        agent.status = AgentStatus.STARTING
        agent.status_detail = ""
        self.db.commit()
        ok, detail = self.docker.wait_healthy(agent.container_id, self.s.agent_start_timeout)
        if ok:
            agent.status = AgentStatus.RUNNING
            agent.status_detail = ""
            _event(self.db, agent, action)
            self._alert_recovered_if_healthy(agent, "healthy")
        else:
            tail = self.docker.logs(agent.container_id, tail=30)
            self._set_error(agent, f"Agent did not become healthy: {detail}\n{tail}", alert=alert)
        self.db.commit()
        return ok

    # ---------- power ----------
    def _require_container(self, agent: Agent) -> str:
        if not agent.container_id:
            raise AgentError("Agent has no container yet", 409)
        if agent.status in (AgentStatus.CREATING, AgentStatus.DELETING):
            raise AgentError(f"Agent is {agent.status}", 409)
        return agent.container_id

    def start(self, agent_id: str) -> Agent:
        agent = self.get(agent_id)
        self.docker.start(self._require_container(agent))
        self._await_health(agent, "started")
        return agent

    def stop(self, agent_id: str) -> Agent:
        agent = self.get(agent_id)
        self.docker.stop(self._require_container(agent))
        agent.status = AgentStatus.STOPPED
        agent.status_detail = ""
        _event(self.db, agent, "stopped")
        self.db.commit()
        return agent

    def restart(self, agent_id: str) -> Agent:
        agent = self.get(agent_id)
        self.docker.restart(self._require_container(agent))
        self._await_health(agent, "restarted")
        return agent

    # ---------- update ----------
    def update(self, agent_id: str, changes: dict) -> Agent:
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        provider = changes.get("provider") or agent.provider
        model = changes.get("model") or agent.model
        self._validate_common(provider, model)
        agent.provider, agent.model = provider, model.strip()
        if changes.get("description") is not None:
            agent.description = changes["description"].strip()
        if changes.get("api_base") is not None:
            agent.api_base = changes["api_base"].strip()
        if changes.get("exec_enabled") is not None:
            agent.exec_enabled = bool(changes["exec_enabled"])
        if changes.get("api_key"):
            _set_secret(agent, "llm_api_key", changes["api_key"].strip())
        if changes.get("openrouter_management_key") is not None:
            mk = changes["openrouter_management_key"].strip()
            if mk:
                _set_secret(agent, "openrouter_mgmt_key", mk)
            else:
                agent.secrets = [s for s in agent.secrets if s.kind != "openrouter_mgmt_key"]
        if changes.get("remove_telegram"):
            agent.secrets = [s for s in agent.secrets if s.kind != "telegram_token"]
            agent.telegram_bot_username = ""
            agent.telegram_token_hash = _no_telegram_hash(agent.id)
        elif changes.get("telegram_token"):
            tok = changes["telegram_token"].strip()
            check_token_format(tok)
            h = crypto.token_fingerprint(tok)
            self._check_token_unique(h, exclude_id=agent.id)
            agent.telegram_bot_username = get_bot_username(tok)
            agent.telegram_token_hash = h
            _set_secret(agent, "telegram_token", tok)
        # Allowed users only matter (and are only required) when a bot is connected.
        if changes.get("allow_from") is not None:
            agent.allow_from = _clean_allow_from(changes["allow_from"], required=has_telegram(agent))
        elif has_telegram(agent) and not agent.allow_from:
            raise AgentError("At least one allowed Telegram user ID or username is required")
        _event(self.db, agent, "updated", ", ".join(k for k, v in changes.items() if v is not None))
        self.db.commit()

        was_stopped = agent.status == AgentStatus.STOPPED
        self._write_config(agent, cid)
        if was_stopped:
            return agent
        self.docker.restart(cid)
        self._await_health(agent, "restarted")
        self._refresh_balance_quietly(agent)
        return agent

    # ---------- website (Netlify) ----------
    WEBSITE_SKILL = "workspace/skills/website/SKILL.md"

    def _website_skill(self, agent: Agent) -> bytes:
        rec = self.db.get(PublishedSite, agent.id)
        if rec:
            when = rec.published_at.strftime("%Y-%m-%d %H:%M UTC") if rec.published_at else ""
            desc = f"Build websites in site/. Your website is live at {rec.url}"
            status = f"Your website is published at **{rec.url}** (last published {when}). Give the user this address when they ask where it is."
        else:
            desc = "Build websites in the site/ folder (site/index.html is the home page); the user publishes them"
            status = "Your website is not published yet."
        if has_tool(agent, "publish"):
            publish_line = (
                "To publish (or update) the site, call the `publish_website` tool: it uploads `site/` and returns the "
                "public address. Each publish replaces the live site with what is in `site/` at that moment. "
                "Publish when the user asks you to, not after every small change."
            )
        else:
            publish_line = (
                "You cannot publish the site yourself. When it is ready, tell the user to open Agent Manager, go to "
                "this agent, the **Site** tab, and press **Publish**."
            )
        text = f"""---
name: website
description: "{desc}"
---

# Building a website

Maintained by Agent Manager. Do not edit.

- Put every file of the website in the `site/` folder of your workspace: `site/index.html` is the home page, then e.g. `site/style.css`, `site/app.js`, `site/img/logo.png`.
- Static sites only: HTML, CSS, JavaScript, images, fonts. No server-side code (no PHP, Node or Python servers, no database): forms cannot store data.
- Keep everything inside `site/`: images and other files must be in the folder, not only on other websites. Links may be relative (`about.html`) or start at the root (`/about.html`); both work.
- {publish_line}
- {status}
"""
        return text.encode()

    def ensure_website_skill(self, agent: Agent) -> None:
        if not agent.container_id or agent.status in (AgentStatus.CREATING, AgentStatus.DELETING):
            return
        content = self._website_skill(agent)
        if self.docker.read_file(agent.container_id, f"{PICOCLAW_HOME}/{self.WEBSITE_SKILL}") != content:
            self.docker.write_files(agent.container_id, {self.WEBSITE_SKILL: content})

    # ---------- scheduled messages ----------
    CRON_STORE = f"{PICOCLAW_HOME}/workspace/cron/jobs.json"

    def scheduled_chat_sessions(self) -> dict[str, set[str]]:
        """{agent id: web chat sessions with enabled scheduled jobs}. PicoClaw's
        cron delivers into the conversation the job was made in, and only if a
        connection to it is open at that moment, so the chat hub keeps these
        conversations connected."""
        import json

        out: dict[str, set[str]] = {}
        for agent in self.all():
            if agent.status != AgentStatus.RUNNING or not agent.container_id or not _secret(agent, "pico_token"):
                continue
            try:
                raw = self.docker.read_file(agent.container_id, self.CRON_STORE)
                jobs = json.loads(raw).get("jobs") or [] if raw else []
            except Exception:  # noqa: BLE001 - no file yet, unreadable, container busy
                continue
            sids = set()
            for job in jobs:
                payload = (job or {}).get("payload") or {}
                to = str(payload.get("to") or "")
                if job.get("enabled") and payload.get("channel") == "pico" and to.startswith("pico:"):
                    sid = to[len("pico:") :]
                    if re.match(r"^[A-Za-z0-9_-]{1,64}$", sid):
                        sids.add(sid)
            if sids:
                out[agent.id] = sids
        return out

    def list_reminders(self, agent_id: str, allow=lambda job: True) -> list[dict]:
        """The agent's scheduled jobs (reminders, repeating tasks), soonest first."""
        import json

        agent = self.get(agent_id)
        if not agent.container_id:
            return []
        raw = self.docker.read_file(agent.container_id, self.CRON_STORE)
        try:
            jobs = (json.loads(raw).get("jobs") or []) if raw else []
        except ValueError:
            return []
        out = []
        for job in jobs:
            if not isinstance(job, dict) or not allow(job):
                continue
            payload = job.get("payload") or {}
            to = str(payload.get("to") or "")
            out.append({
                "id": str(job.get("id") or ""),
                "name": str(job.get("name") or ""),
                "message": str(payload.get("message") or payload.get("command") or ""),
                "enabled": bool(job.get("enabled")),
                "schedule": job.get("schedule") or {},
                "next_run_ms": (job.get("state") or {}).get("nextRunAtMs"),
                "channel": str(payload.get("channel") or ""),
                "session_id": to[len("pico:"):] if to.startswith("pico:") else "",
            })  # fmt: skip
        return sorted(out, key=lambda j: j["next_run_ms"] or 2**62)

    def cancel_reminder(self, agent_id: str, job_id: str, allow=lambda job: True) -> None:
        """PicoClaw keeps its jobs in memory and writes them to the file, so the
        job is removed while the agent is stopped (a few seconds)."""
        import json

        agent = self.get(agent_id)
        cid = self._require_container(agent)
        raw = self.docker.read_file(cid, self.CRON_STORE)
        store = json.loads(raw) if raw else {}
        jobs = store.get("jobs") or []
        keep = [j for j in jobs if not (isinstance(j, dict) and str(j.get("id")) == job_id and allow(j))]
        if len(keep) == len(jobs):
            raise AgentError("Reminder not found", 404)
        was_running = agent.status != AgentStatus.STOPPED
        if was_running:
            self.docker.stop(cid)
        try:
            store["jobs"] = keep
            self.docker.write_files(cid, {"workspace/cron/jobs.json": json.dumps(store, ensure_ascii=False, indent=2).encode()})
            _event(self.db, agent, "reminder_cancelled", job_id)
            self.db.commit()
        finally:
            if was_running:
                self.docker.start(cid)
                self._await_health(agent, "restarted")

    # ---------- local time ----------
    TIME_SKILL = "workspace/skills/local-time/SKILL.md"

    def _time_skill(self, now: datetime | None = None) -> bytes:
        """Tells the agent which clock it runs on. The description (part of the
        system prompt) names the zone and whether it is summer or winter time;
        the refresher rewrites it when that changes."""
        from zoneinfo import ZoneInfo

        name = self.s.agent_timezone
        local = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo(name))
        off = local.utcoffset() or timedelta(0)
        mins = int(off.total_seconds() // 60)
        utc = f"UTC{'+' if mins >= 0 else '-'}{abs(mins) // 60:02d}:{abs(mins) % 60:02d}"
        dst = local.dst()
        season = "" if dst is None or name == "UTC" else (" — summer time (daylight saving)" if dst else " — winter time (standard time)")
        where = {"Asia/Jerusalem": "Israel (Jerusalem)"}.get(name, name)
        desc = f"Your clock and the user's: {where} time, {name}, now {utc}{season}. The Current Time in your context is already local."
        text = f"""---
name: local-time
description: {desc}
---
# Local time

Maintained by Agent Manager. Do not edit.

- The user is in {where}. The "Current Time" in your context, file times, reminders and scheduled tasks all use {name} time ({utc} right now{season.replace(" — ", ", ")}).
- When the user says "at 8", "tomorrow" or "tonight", they mean {where} time. Answer with times in {where} time too; don't convert to UTC unless asked.
- Summer and winter time switch automatically; this note is updated when they do.
"""
        return text.encode()

    def ensure_time_skill(self, agent: Agent) -> None:
        if not agent.container_id or agent.status in (AgentStatus.CREATING, AgentStatus.DELETING):
            return
        content = self._time_skill()
        if self.docker.read_file(agent.container_id, f"{PICOCLAW_HOME}/{self.TIME_SKILL}") != content:
            self.docker.write_files(agent.container_id, {self.TIME_SKILL: content})

    def bring_up_to_date(self) -> list[str]:
        """At manager start: agents whose config was written by an older
        manager (config_rev) get the new config and a restart; agents on
        another time zone are recreated. Returns the names of changed agents."""
        changed = set(self.apply_timezone())
        for agent in self.all():
            if not agent.container_id or agent.status in (AgentStatus.CREATING, AgentStatus.DELETING, AgentStatus.STARTING):
                continue
            row = self.db.get(AppSetting, f"config_rev:{agent.id}")
            if row is not None and row.value == config_rev():
                continue
            log.info("updating the config of %s", agent.name)
            try:
                self._write_config(agent, agent.container_id)
            except Exception:  # noqa: BLE001 - container gone; the reconciler deals with it
                log.exception("could not update the config of %s", agent.name)
                continue
            if agent.status != AgentStatus.STOPPED:
                self.docker.restart(agent.container_id)
                self._await_health(agent, "config_updated", alert=False)
            changed.add(agent.name)
        return sorted(changed)

    def apply_timezone(self) -> list[str]:
        """Containers created with another time zone (TZ is fixed when a
        container is created) are recreated on the same image and volume, so
        nothing in the workspace changes. Stopped agents stay stopped."""
        changed = []
        for agent in self.all():
            if not agent.container_id or agent.status in (AgentStatus.CREATING, AgentStatus.DELETING, AgentStatus.STARTING):
                continue
            try:
                current = self.docker.container_env(agent.container_id).get("TZ")
            except Exception:  # noqa: BLE001 - container gone; the reconciler deals with it
                continue
            if current == self.s.agent_timezone:
                continue
            was_stopped = agent.status == AgentStatus.STOPPED
            log.info("recreating %s for time zone %s (was %s)", agent.name, self.s.agent_timezone, current)
            old = agent.container_id
            self.docker.stop(old)
            self.docker.remove_container(old)
            self._create_and_start(agent, agent.image)
            if self._await_health(agent, "timezone_set", alert=False):
                self.ensure_time_skill(agent)
            if was_stopped:
                self.stop(agent.id)
            changed.append(agent.name)
        return changed

    def site_status(self, agent_id: str) -> dict:
        from . import netlify

        agent = self.get(agent_id)
        files = [f for f in self.list_files(agent_id) if f["path"].startswith("site/")] if agent.container_id else []
        rec = self.db.get(PublishedSite, agent.id)
        return {
            "configured": bool(netlify.get_config(self.db)["token"]),
            "files": len(files),
            "bytes": sum(f["size"] for f in files),
            "has_index": any(f["path"] == "site/index.html" for f in files),
            "last_modified": max((f["modified"] for f in files), default=None),
            "published": None
            if rec is None
            else {
                "url": rec.url,
                "site_name": rec.site_name,
                "admin_url": rec.admin_url,
                "files": rec.files,
                "bytes": rec.bytes,
                "published_at": rec.published_at.isoformat() if rec.published_at else None,
            },
        }

    def publish_site(self, agent_id: str) -> dict:
        from docker.errors import NotFound

        from . import netlify

        agent = self.get(agent_id)
        cid = self._require_container(agent)
        cfg = netlify.get_config(self.db)
        if not cfg["token"]:
            raise AgentError("Add your Netlify token in Settings first", 400)
        try:
            raw = self.docker.get_archive(cid, f"{WORKSPACE}/site")
        except NotFound:
            raise AgentError("There is no site/ folder yet. Ask the agent to build the website first.", 400) from None
        try:
            files, info = netlify.collect_files(
                raw, max_files=self.s.site_max_files, max_bytes=self.s.site_max_mb * 1024 * 1024
            )
            if not info["has_index"]:
                raise AgentError("site/index.html is missing: the site needs a home page", 400)
            problem = netlify.html_problem(files["index.html"])
            if problem:
                raise AgentError(f"Not published: {problem}", 400)
            rec = self.db.get(PublishedSite, agent.id)
            if rec and netlify.get_site(cfg["token"], rec.netlify_site_id) is None:
                self.db.delete(rec)  # deleted on Netlify's side: start over
                self.db.commit()
                rec = None
            if rec is None:
                site = None
                for attempt in range(5):
                    try:
                        site = netlify.create_site(cfg["token"], netlify.site_name_for(cfg["prefix"], agent.name, attempt))
                        break
                    except netlify.NameTaken:
                        continue
                if site is None:
                    raise AgentError("Those site names are taken on Netlify. Set a different prefix in Settings.", 409)
                rec = PublishedSite(
                    agent_id=agent.id,
                    netlify_site_id=site["id"],
                    site_name=site.get("name", ""),
                    url=site.get("ssl_url") or site.get("url") or "",
                    admin_url=site.get("admin_url") or "",
                )
                self.db.add(rec)
                self.db.commit()  # keep the site even if the first deploy fails, so a retry reuses it
            deploy = netlify.deploy_files(cfg["token"], rec.netlify_site_id, files)
        except netlify.NetlifyError as e:
            _event(self.db, agent, "publish_failed", str(e))
            self.db.commit()
            raise AgentError(str(e), e.status_code) from None
        rec.last_deploy_id = deploy.get("id", "")
        rec.files, rec.bytes = info["files"], info["bytes"]
        rec.published_at = datetime.now(timezone.utc)
        _event(self.db, agent, "published", f"{rec.url} ({info['files']} files, {deploy.get('_uploaded', 0)} uploaded)")
        self.db.commit()
        self.ensure_website_skill(agent)
        warning = netlify.check_served_as_html(rec.url)
        if warning:
            _event(self.db, agent, "publish_warning", warning)
            self.db.commit()
        return {**self.site_status(agent_id), "skipped": info["skipped"], "warning": warning}

    def set_tools(self, agent_id: str, *, publish: bool | None = None, python: bool | None = None) -> Agent:
        """Turn the agent's manager tools on or off (publish_website, run_python).
        PicoClaw reads the tool list when it starts, so this restarts it."""
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        self.apply_tool_flags(agent, publish=publish, python=python)
        self.db.commit()
        self._write_config(agent, cid)
        self.ensure_website_skill(agent)
        if agent.status != AgentStatus.STOPPED:
            self.docker.restart(cid)
            self._await_health(agent, "restarted")
        return agent

    def apply_tool_flags(self, agent: Agent, *, publish: bool | None = None, python: bool | None = None) -> None:
        """Set the flags (no restart); the MCP connection exists while any tool is on."""
        want_publish = has_tool(agent, "publish") if publish is None else publish
        want_python = has_tool(agent, "python") if python is None else python
        drop = {"flag_no_publish", "flag_python"}
        if not (want_publish or want_python):
            drop.add("mcp_token")
        agent.secrets = [s for s in agent.secrets if s.kind not in drop]
        if want_publish or want_python:
            if not _secret(agent, "mcp_token"):
                _set_secret(agent, "mcp_token", _new_pico_token())
            if not want_publish:
                _set_secret(agent, "flag_no_publish", "1")
            if want_python:
                _set_secret(agent, "flag_python", "1")
        for name, value in (("self_publish", publish), ("python", python)):
            if value is not None:
                _event(self.db, agent, name, "on" if value else "off")

    def set_self_publish(self, agent_id: str, enabled: bool) -> Agent:
        """Give (or take away) the agent's publish_website tool. Restarts it."""
        return self.set_tools(agent_id, publish=enabled)

    def unpublish_site(self, agent_id: str) -> dict:
        from . import netlify

        agent = self.get(agent_id)
        rec = self.db.get(PublishedSite, agent.id)
        if rec is None:
            raise AgentError("This agent has no published site", 404)
        cfg = netlify.get_config(self.db)
        if not cfg["token"]:
            raise AgentError("Add your Netlify token in Settings first", 400)
        try:
            netlify.delete_site(cfg["token"], rec.netlify_site_id)
        except netlify.NetlifyError as e:
            raise AgentError(str(e), e.status_code) from None
        url = rec.url
        self.db.delete(rec)
        _event(self.db, agent, "unpublished", url)
        self.db.commit()
        self.ensure_website_skill(agent)
        return self.site_status(agent_id)

    # ---------- OpenRouter balance ----------
    def refresh_balance(self, agent: Agent) -> dict | None:
        """Fetch the balance and (re)write the agent's balance skill if it changed.
        Removes the skill from agents that no longer use OpenRouter."""
        if not agent.container_id or agent.status in (AgentStatus.CREATING, AgentStatus.DELETING):
            return None
        skill = f"{PICOCLAW_HOME}/{openrouter.SKILL_PATH}"
        if not openrouter.is_openrouter(agent.provider, agent.api_base):
            openrouter.forget(agent.id)
            if self.docker.read_file(agent.container_id, skill) is not None:
                self.docker.remove_path(agent.container_id, f"{PICOCLAW_HOME}/{openrouter.SKILL_DIR}")
            return None
        result = openrouter.fetch_balance(_secret(agent, "llm_api_key"), _secret(agent, "openrouter_mgmt_key"))
        prev = openrouter.cached(agent.id)
        if result["error"] and prev and prev.get("remaining") is not None and result["remaining"] is None:
            # Transient failure: keep showing the last good figures to the agent.
            result = {**prev, "error": result["error"], "stale_since": result["fetched_at"]}
        openrouter.remember(agent.id, result)
        content = openrouter.render_skill(result)
        if self.docker.read_file(agent.container_id, skill) != content:
            self.docker.write_files(agent.container_id, {openrouter.SKILL_PATH: content})
        return result

    def _refresh_balance_quietly(self, agent: Agent) -> None:
        try:
            self.refresh_balance(agent)
        except Exception:  # noqa: BLE001 - never fail a create/update because of this
            log.exception("balance refresh failed for %s", agent.name)

    def refresh_all_balances(self) -> None:
        for agent in self.all():
            try:
                self.refresh_balance(agent)
            except Exception:  # noqa: BLE001
                log.exception("balance refresh failed for %s", agent.name)
            try:
                self.ensure_website_skill(agent)  # also brings older agents up to date
                self.ensure_time_skill(agent)  # follows summer/winter time
            except Exception:  # noqa: BLE001
                log.exception("manager skills update failed for %s", agent.name)

    # ---------- web chat ----------
    def chat_endpoint(self, agent_id: str) -> tuple[str, str, str]:
        """(address on the chat network, pico token, container id) for the chat hub."""
        from .chat import ChatUnavailable

        agent = self.db.get(Agent, agent_id)
        if agent is None:
            raise ChatUnavailable("Agent not found")
        token = _secret(agent, "pico_token")
        if not token:
            raise ChatUnavailable("Chat is not enabled for this agent yet")
        if not agent.container_id or agent.status not in (AgentStatus.RUNNING, AgentStatus.ERROR):
            raise ChatUnavailable(f"The agent is {agent.status}")
        # A recreated manager container (after an update) must re-join the chat network.
        self.docker.ensure_chat_network()
        addr = self.docker.chat_address(agent.container_id)
        if not addr:
            # Older containers: attach them to the chat network on first use.
            self.docker.connect_chat(agent.container_id)
            addr = self.docker.chat_address(agent.container_id)
        if not addr:
            raise ChatUnavailable("The agent is not reachable on the chat network")
        return addr, token, agent.container_id

    def enable_chat(self, agent_id: str) -> Agent:
        """Turn on the pico channel for an agent created before web chat existed.
        Rewrites its config and restarts it."""
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        if not _secret(agent, "pico_token"):
            _set_secret(agent, "pico_token", _new_pico_token())
            _event(self.db, agent, "chat_enabled")
            self.db.commit()
        self.docker.connect_chat(cid)
        self._write_config(agent, cid)
        if agent.status != AgentStatus.STOPPED:
            self.docker.restart(cid)
            self._await_health(agent, "restarted")
        return agent

    # ---------- workspace files ----------
    def _workspace_path(self, rel: str) -> str:
        rel = (rel or "").strip().lstrip("/")
        parts = [p for p in rel.split("/") if p not in ("", ".")]
        if not parts or any(p == ".." for p in parts):
            raise AgentError("Invalid path", 400)
        return f"{WORKSPACE}/{'/'.join(parts)}"

    def list_files(self, agent_id: str, limit: int = 2000) -> list[dict]:
        import io
        import tarfile

        agent = self.get(agent_id)
        cid = self._require_container(agent)
        raw = self.docker.get_archive(cid, WORKSPACE)
        out = []
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            for m in tar:
                if not m.isfile():
                    continue
                rel = m.name.split("/", 1)[1] if "/" in m.name else m.name  # strip "workspace/"
                out.append({"path": rel, "size": m.size, "modified": int(m.mtime)})
                if len(out) >= limit:
                    break
        return sorted(out, key=lambda f: f["modified"], reverse=True)

    def read_workspace_file(self, agent_id: str, rel: str) -> tuple[str, bytes]:
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        data = self.docker.read_file(cid, self._workspace_path(rel))
        if data is None:
            raise AgentError("File not found", 404)
        return rel.rsplit("/", 1)[-1], data

    def upload_file(self, agent_id: str, filename: str, data: bytes, folder: str = "uploads") -> dict:
        import mimetypes

        from .chat import safe_filename

        agent = self.get(agent_id)
        cid = self._require_container(agent)
        if len(data) > self.s.chat_upload_max_mb * 1024 * 1024:
            raise AgentError(f"File too large (max {self.s.chat_upload_max_mb} MB)", 413)
        name = safe_filename(filename)
        stem, dot, ext = name.rpartition(".")
        if not dot:
            stem, ext = name, ""
        rel, n = f"{folder}/{name}", 2
        while self.docker.read_file(cid, self._workspace_path(rel)) is not None:
            rel = f"{folder}/{stem}-{n}{'.' + ext if ext else ''}"
            n += 1
        self.docker.write_files(cid, {f"workspace/{rel}": data})
        _event(self.db, agent, "file_uploaded", rel)
        self.db.commit()
        return {
            "path": rel,
            "name": rel.rsplit("/", 1)[-1],
            "size": len(data),
            "content_type": mimetypes.guess_type(name)[0] or "application/octet-stream",
        }

    def delete_file(self, agent_id: str, rel: str) -> None:
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        path = self._workspace_path(rel)
        if not self.docker.remove_path(cid, path):
            raise AgentError("Could not delete the file (is the agent running?)", 409)
        _event(self.db, agent, "file_deleted")  # no file name: the admin sees events
        self.db.commit()

    # ---------- persona files ----------
    def _persona_path(self, name: str) -> str:
        if name not in PERSONA_FILES:
            raise AgentError(f"Unknown file '{name}'", 404)
        return f"{WORKSPACE}/{name}"

    def read_persona(self, agent_id: str) -> list[dict]:
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        out = []
        for name, help_text in PERSONA_FILES.items():
            data = self.docker.read_file(cid, self._persona_path(name))
            out.append(
                {
                    "name": name,
                    "help": help_text,
                    "exists": data is not None,
                    "content": data.decode(errors="replace") if data is not None else "",
                }
            )
        return out

    def write_persona(self, agent_id: str, name: str, content: str) -> None:
        agent = self.get(agent_id)
        cid = self._require_container(agent)
        data = content.replace("\r\n", "\n").encode()
        if len(data) > MAX_PERSONA_BYTES:
            raise AgentError(f"File too large (max {MAX_PERSONA_BYTES // 1024} KB)", 413)
        self.docker.write_file(cid, self._persona_path(name), data)
        _event(self.db, agent, "persona", f"edited {name}")
        self.db.commit()

    # ---------- upgrade ----------
    def check_upgrade(self, agent_id: str, image: str | None) -> tuple[Agent, str]:
        """Fast validation done in the request before upgrading in the background."""
        agent = self.get(agent_id)
        self._require_container(agent)
        if agent.status == AgentStatus.STARTING:
            raise AgentError("Agent is busy; try again in a moment", 409)
        image = (image or self.s.picoclaw_image).strip()
        if not IMAGE_RE.match(image):
            raise AgentError("Invalid image reference")
        return agent, image

    def upgrade(self, agent_id: str, image: str | None = None) -> Agent:
        """Recreate the container on a new PicoClaw image, keeping the volume.
        Rolls back to the previous image if the new one does not become healthy."""
        agent = self.get(agent_id)
        old_cid = self._require_container(agent)
        image = (image or self.s.picoclaw_image).strip()
        if not IMAGE_RE.match(image):
            raise AgentError("Invalid image reference")
        old_image = agent.image
        prev_status, prev_detail = agent.status, agent.status_detail
        was_stopped = prev_status == AgentStatus.STOPPED

        # Pull first, while the agent keeps running.
        try:
            self.docker.ensure_image(image)
        except Exception as e:  # noqa: BLE001
            agent.status, agent.status_detail = prev_status, prev_detail
            _event(self.db, agent, "upgrade_failed", f"Could not pull {image}: {e}")
            self.db.commit()
            raise AgentError(f"Could not pull {image}: {e}", 502) from None

        agent.status = AgentStatus.STARTING
        agent.status_detail = f"Upgrading to {image}"
        self.db.commit()
        self.docker.stop(old_cid)
        self.docker.remove_container(old_cid)
        try:
            self._create_and_start(agent, image)
            ok = self._await_health(agent, "upgraded", alert=False)
        except Exception as e:  # noqa: BLE001
            ok, agent.status_detail = False, str(e)
        if ok:
            _event(self.db, agent, "upgraded", f"{old_image} -> {image}")
            self.db.commit()
            if was_stopped:
                self.stop(agent.id)
            return agent

        # Roll back.
        reason = agent.status_detail
        log.warning("upgrade of %s to %s failed, rolling back: %s", agent.name, image, reason)
        if agent.container_id:
            self.docker.remove_container(agent.container_id)
        try:
            self._create_and_start(agent, old_image)
            rolled = self._await_health(agent, "rolled_back")
        except Exception as e:  # noqa: BLE001
            rolled = False
            self._set_error(agent, f"Rollback to {old_image} failed: {e}")
        note = f"Upgrade to {image} failed; {'rolled back to' if rolled else 'could not roll back to'} {old_image}.\n{reason}"
        if rolled:
            agent.status_detail = note
            _event(self.db, agent, "upgrade_failed", note)
            notify(self.db, f"⚠️ Upgrade of '{agent.name}' to {image} failed. Rolled back to {old_image}.")
        else:
            agent.status_detail = note + "\n" + agent.status_detail
        self.db.commit()
        if rolled and was_stopped:
            self.stop(agent.id)
        return agent

    # ---------- delete ----------
    def export(self, agent_id: str) -> tuple[str, bytes]:
        agent = self.get(agent_id)
        return agent.name, self.docker.export_volume(self._require_container(agent))

    def delete(self, agent_id: str) -> None:
        agent = self.get(agent_id)
        if agent.status == AgentStatus.CREATING:
            raise AgentError("Agent is still being created; try again in a moment", 409)
        agent.status = AgentStatus.DELETING
        self.db.commit()
        rec = self.db.get(PublishedSite, agent.id)
        if rec is not None:
            from . import netlify

            token = netlify.get_config(self.db)["token"]
            try:
                if not token:
                    raise netlify.NetlifyError("no Netlify token")
                netlify.delete_site(token, rec.netlify_site_id)
            except netlify.NetlifyError as e:
                log.warning("could not delete Netlify site %s: %s", rec.site_name, e)
                self.db.add(
                    Event(agent_id=agent.id, agent_name=agent.name, action="unpublish_failed",
                          details=f"{rec.url} is still on Netlify: {e}")  # fmt: skip
                )
        if agent.container_id:
            self.docker.stop(agent.container_id)
            self.docker.remove_container(agent.container_id)
        self.docker.remove_volume(agent.volume_name)
        name, aid = agent.name, agent.id
        self.db.delete(agent)
        self.db.add(Event(agent_id=aid, agent_name=name, action="deleted"))
        self.db.commit()
        from .chat import delete_agent_chat

        delete_agent_chat(aid)

    # ---------- MCP self-healing ----------
    def _heal_missing_mcp(self, agent: Agent, info: dict) -> None:
        """PicoClaw connects to its MCP servers once, when it starts; if the
        manager was unreachable then (e.g. everything booting at once), the agent
        runs but its message loop never starts. Restart such an agent once the
        manager is up.

        Only for agents seen connecting before (so this PicoClaw version does
        connect at start), and at most twice per container start."""
        from ..api.mcp import last_init

        if not _secret(agent, "mcp_token") or not info.get("started_at"):
            return
        started = parse_docker_time(info["started_at"])
        if started is None:
            return
        now = datetime.now(timezone.utc)
        seen = last_init(self.db, agent.id)
        if seen is None or seen >= started or now - started < MCP_GRACE:
            return
        key = (agent.id, info["started_at"])
        tries = _mcp_heals.get(key, 0)
        if tries >= 2:
            return
        _mcp_heals[key] = tries + 1
        log.warning("%s started without reaching the manager's tools; restarting it", agent.name)
        _event(self.db, agent, "restarted", "The agent started while Agent Manager was unreachable (its tools would be missing).")
        self.db.commit()
        try:
            self.docker.restart(agent.container_id)
        except Exception:  # noqa: BLE001
            log.exception("restart of %s failed", agent.name)

    # ---------- reconcile ----------
    def reconcile(self) -> dict:
        """Sync DB status with Docker reality. Returns a summary."""
        summary = {"updated": 0, "orphans": []}
        known = set()
        for agent in self.all():
            known.add(agent.id)
            if agent.status in (AgentStatus.CREATING, AgentStatus.DELETING, AgentStatus.STARTING):
                # Transitional states are owned by a running request; only step in
                # if one got stuck (e.g. the manager restarted mid-provisioning).
                updated = agent.updated_at
                if updated.tzinfo is None:
                    updated = updated.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) - updated > STUCK_AFTER:
                    self._set_error(agent, "Operation was interrupted. Restart or delete the agent.")
                    summary["updated"] += 1
                continue
            if not agent.container_id:
                continue
            info = self.docker.inspect(agent.container_id)
            if info is None:
                new, detail = AgentStatus.ERROR, "Container is missing"
            elif info["status"] == "running" and info["health"] != "unhealthy":
                new, detail = AgentStatus.RUNNING, ""
            elif info["status"] == "running":
                new, detail = AgentStatus.ERROR, "Health check failing"
            elif info["status"] in ("exited", "created") and agent.status == AgentStatus.STOPPED:
                new, detail = AgentStatus.STOPPED, ""
            elif info["status"] == "restarting":
                new, detail = AgentStatus.ERROR, f"Crash-looping (restarts: {info['restart_count']})"
            else:
                oom = " (out of memory)" if info["oom_killed"] else ""
                new, detail = AgentStatus.ERROR, f"Container {info['status']}, exit code {info['exit_code']}{oom}"
            if new != agent.status or detail != agent.status_detail:
                if new != agent.status:
                    _event(self.db, agent, "status", f"{agent.status} -> {new}. {detail}".strip())
                    if new == AgentStatus.ERROR:
                        self._alert_down(agent, detail)
                agent.status, agent.status_detail = new, detail
                summary["updated"] += 1
            self._alert_recovered_if_healthy(agent, info["health"] if info else None)
            if info and agent.status == AgentStatus.RUNNING:
                self._heal_missing_mcp(agent, info)
            if agent.status == AgentStatus.ERROR and agent.id not in _down_open:
                # A crash suppressed by the cooldown (or after a recovery) is reported once it expires.
                self._alert_down(agent, agent.status_detail, still=True)
        self.db.commit()
        for c in self.docker.managed_containers():
            aid = c.labels.get("agent-manager.id")
            if aid and aid not in known:
                summary["orphans"].append(c.name)
        if summary["orphans"]:
            log.warning("Orphan agent containers (not in DB): %s", summary["orphans"])
        return summary
