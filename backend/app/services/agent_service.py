"""Agent lifecycle: create, start/stop/restart, update, delete, reconcile."""

import logging
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import crypto
from ..models import Agent, AgentSecret, AgentStatus, Event
from ..settings import get_settings
from .docker_service import DockerService
from .picoclaw_config import PROVIDERS, AgentConfigInput, normalize_allow_entry, render_config
from .telegram import get_bot_username

log = logging.getLogger(__name__)

STUCK_AFTER = timedelta(minutes=10)
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$")
# Overwrites any .security.yml written by `picoclaw onboard`, so it cannot
# override the values we write to config.json.
SECURITY_YML = b"# Managed by agent-manager. Secrets live in config.json.\n{}\n"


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
    )
    return {"config.json": render_config(cfg), ".security.yml": SECURITY_YML}


def _clean_allow_from(values: list[str]) -> list[str]:
    out = []
    for v in values:
        v = normalize_allow_entry(v)
        if v and v not in out:
            out.append(v)
    if not out:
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
        allow_from = _clean_allow_from(allow_from)
        token_hash = crypto.token_fingerprint(telegram_token)
        self._check_token_unique(token_hash)
        bot_username = get_bot_username(telegram_token)

        agent = Agent(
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
        _set_secret(agent, "telegram_token", telegram_token.strip())
        self.db.add(agent)
        _event(self.db, agent, "create_requested", f"{provider}/{model}")
        self.db.commit()
        return agent

    def provision(self, agent_id: str) -> None:
        """Slow part of creation (pull image, onboard, start). Runs in the background."""
        agent = self.get(agent_id)
        d = self.docker
        try:
            d.ensure_network()
            d.ensure_image(agent.image)
            d.create_volume(agent.volume_name, agent.id)
            d.run_onboard(agent.image, agent.volume_name, agent.id)
            agent.container_id = d.create_agent_container(
                agent_id=agent.id,
                name=agent.name,
                image=agent.image,
                volume=agent.volume_name,
                mem_limit=agent.mem_limit,
                cpus=agent.cpus,
            )
            self.db.commit()
            d.write_files(agent.container_id, _config_files(agent))
            d.start(agent.container_id)
            self._await_health(agent, "created")
        except Exception as e:  # noqa: BLE001 - surface any Docker error to the UI
            log.exception("provisioning %s failed", agent.name)
            agent.status = AgentStatus.ERROR
            agent.status_detail = f"Provisioning failed: {e}"
            _event(self.db, agent, "error", str(e))
            self.db.commit()

    def _await_health(self, agent: Agent, action: str) -> None:
        agent.status = AgentStatus.STARTING
        agent.status_detail = ""
        self.db.commit()
        ok, detail = self.docker.wait_healthy(agent.container_id, self.s.agent_start_timeout)
        if ok:
            agent.status = AgentStatus.RUNNING
            agent.status_detail = ""
            _event(self.db, agent, action)
        else:
            agent.status = AgentStatus.ERROR
            tail = self.docker.logs(agent.container_id, tail=30)
            agent.status_detail = f"Agent did not become healthy: {detail}\n{tail}"
            _event(self.db, agent, "error", agent.status_detail)
        self.db.commit()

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
        if changes.get("allow_from") is not None:
            agent.allow_from = _clean_allow_from(changes["allow_from"])
        if changes.get("exec_enabled") is not None:
            agent.exec_enabled = bool(changes["exec_enabled"])
        if changes.get("api_key"):
            _set_secret(agent, "llm_api_key", changes["api_key"].strip())
        if changes.get("telegram_token"):
            tok = changes["telegram_token"].strip()
            h = crypto.token_fingerprint(tok)
            self._check_token_unique(h, exclude_id=agent.id)
            agent.telegram_bot_username = get_bot_username(tok)
            agent.telegram_token_hash = h
            _set_secret(agent, "telegram_token", tok)
        _event(self.db, agent, "updated", ", ".join(k for k, v in changes.items() if v is not None))
        self.db.commit()

        was_stopped = agent.status == AgentStatus.STOPPED
        self.docker.write_files(cid, _config_files(agent))
        if was_stopped:
            return agent
        self.docker.restart(cid)
        self._await_health(agent, "restarted")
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
        if agent.container_id:
            self.docker.stop(agent.container_id)
            self.docker.remove_container(agent.container_id)
        self.docker.remove_volume(agent.volume_name)
        name, aid = agent.name, agent.id
        self.db.delete(agent)
        self.db.add(Event(agent_id=aid, agent_name=name, action="deleted"))
        self.db.commit()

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
                    agent.status = AgentStatus.ERROR
                    agent.status_detail = "Operation was interrupted. Restart or delete the agent."
                    _event(self.db, agent, "status", "stuck transitional state -> error")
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
                agent.status, agent.status_detail = new, detail
                summary["updated"] += 1
        self.db.commit()
        for c in self.docker.managed_containers():
            aid = c.labels.get("agent-manager.id")
            if aid and aid not in known:
                summary["orphans"].append(c.name)
        if summary["orphans"]:
            log.warning("Orphan agent containers (not in DB): %s", summary["orphans"])
        return summary
