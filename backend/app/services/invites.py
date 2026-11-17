"""Invite links: sign up, get approved and get your own agent at once."""

import logging
import re
import secrets
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from .. import crypto
from ..models import Agent, AgentOwner, AppSetting, Invite, User
from ..settings import get_settings

log = logging.getLogger(__name__)
PORTAL_URL_KEY = "portal_url"
FIELDS = ("provider", "model", "api_base", "mem_limit", "cpus", "exec_enabled", "self_publish", "python", "name_prefix", "welcome", "starters")


class InviteError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _now() -> datetime:
    return datetime.now(timezone.utc)


def is_open(inv: Invite) -> bool:
    return not inv.disabled and inv.used < inv.max_agents and (inv.expires_at is None or inv.expires_at > _now())


def state(inv: Invite) -> str:
    if inv.disabled:
        return "disabled"
    if inv.used >= inv.max_agents:
        return "used up"
    if inv.expires_at is not None and inv.expires_at <= _now():
        return "expired"
    return "active"


def portal_url(db: Session) -> str:
    row = db.get(AppSetting, PORTAL_URL_KEY)
    return row.value if row else ""


def set_portal_url(db: Session, url: str) -> str:
    url = url.strip().rstrip("/")
    if url and not re.match(r"^https?://[^\s/]+(/[^\s]*)?$", url):
        raise InviteError("Enter the portal's address, e.g. https://chat.example.com")
    row = db.get(AppSetting, PORTAL_URL_KEY)
    if row is None:
        db.add(AppSetting(key=PORTAL_URL_KEY, value=url))
    else:
        row.value = url
    db.commit()
    return url


def out(db: Session, inv: Invite) -> dict:
    base = portal_url(db) or get_settings().portal_base_path
    s = inv.settings or {}
    return {
        "id": inv.id,
        "label": inv.label,
        "link": f"{base}/?invite={inv.token}",
        "max_agents": inv.max_agents,
        "used": inv.used,
        "expires_at": inv.expires_at.isoformat() if inv.expires_at else None,
        "state": state(inv),
        "settings": {k: s.get(k) for k in FIELDS if k in s},
        "api_key_masked": crypto.mask(crypto.decrypt(inv.api_key_encrypted)) if inv.api_key_encrypted else "",
        "created_at": inv.created_at.isoformat() if inv.created_at else None,
    }


def create(db: Session, *, label: str, max_agents: int, expires_days: float | None, settings: dict, api_key: str,
           template_agent_id: str | None) -> Invite:  # fmt: skip
    """Settings are copied now (a template agent's model and key included), so
    later changes to that agent don't change the invite."""
    from .agent_service import AgentService, _secret

    s = {k: settings.get(k) for k in FIELDS if settings.get(k) not in (None, "")}
    key = api_key.strip()
    if template_agent_id:
        tpl = db.get(Agent, template_agent_id)
        if tpl is None:
            raise InviteError("Template agent not found", 404)
        for f in ("provider", "model", "api_base", "mem_limit", "cpus", "exec_enabled"):
            s.setdefault(f, getattr(tpl, f))
        key = key or _secret(tpl, "llm_api_key")
    if not s.get("provider") or not s.get("model"):
        raise InviteError("Choose a provider and model, or an agent to copy them from")
    AgentService(db, None)._validate_common(s["provider"], s["model"])
    if not key and s["provider"] != "ollama":
        raise InviteError("An API key is needed for the new agents")
    if not 1 <= int(max_agents) <= 1000:
        raise InviteError("The number of agents must be between 1 and 1000")
    if s.get("name_prefix") and not re.match(r"^[a-z0-9]([a-z0-9-]{0,14}[a-z0-9])?$", s["name_prefix"]):
        raise InviteError("Name prefix: lowercase letters, digits and dashes, up to 16")
    s["starters"] = [x for x in (s.get("starters") or []) if str(x).strip()][:6]
    inv = Invite(
        token=secrets.token_urlsafe(18),
        label=label.strip()[:100],
        max_agents=int(max_agents),
        expires_at=_now() + timedelta(days=float(expires_days)) if expires_days else None,
        settings=s,
        api_key_encrypted=crypto.encrypt(key) if key else "",
    )
    db.add(inv)
    db.commit()
    return inv


def by_token(db: Session, token: str) -> Invite | None:
    if not token or len(token) > 64:
        return None
    return db.scalars(select(Invite).where(Invite.token == token)).first()


def _claim(db: Session, inv: Invite) -> bool:
    """Take one place, atomically (two sign-ups at once can't both get the last one)."""
    res = db.execute(
        update(Invite)
        .where(Invite.id == inv.id, Invite.disabled.is_(False), Invite.used < Invite.max_agents)
        .values(used=Invite.used + 1)
    )
    db.commit()
    return res.rowcount == 1


def _release(db: Session, inv: Invite) -> None:
    db.execute(update(Invite).where(Invite.id == inv.id, Invite.used > 0).values(used=Invite.used - 1))
    db.commit()


def _agent_name(db: Session, prefix: str, email: str) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", email.split("@")[0].lower()).strip("-")[:16] or "user"
    if prefix:
        base = f"{prefix}-{base}"[:24].strip("-")
    for _ in range(20):
        name = f"{base}-{secrets.token_hex(2)}"
        if len(name) < 3:
            name = f"agent-{secrets.token_hex(3)}"
        if not db.scalars(select(Agent).where(Agent.name == name)).first():
            return name
    return f"agent-{uuid.uuid4().hex[:8]}"


def redeem(db: Session, svc, inv: Invite, user: User) -> Agent:
    """Create and assign the user's agent from the invite (provisioning, the
    slow part, is left to the caller). Raises InviteError if the invite can't
    be used; nothing is taken from it then."""
    from . import chat

    if not is_open(inv) or not _claim(db, inv):
        raise InviteError("This invitation link has expired or is used up", 410)
    s = inv.settings or {}
    try:
        agent = svc.create(
            name=_agent_name(db, s.get("name_prefix", ""), user.email),
            description=f"{user.email} (invite: {inv.label})" if inv.label else user.email,
            provider=s["provider"],
            model=s["model"],
            api_key=crypto.decrypt(inv.api_key_encrypted) if inv.api_key_encrypted else "",
            api_base=s.get("api_base") or "",
            telegram_token="",
            allow_from=[],
            exec_enabled=bool(s.get("exec_enabled")),
            mem_limit=s.get("mem_limit"),
            cpus=s.get("cpus"),
        )
    except Exception:
        _release(db, inv)
        raise
    svc.apply_tool_flags(agent, publish=s.get("self_publish") is not False, python=bool(s.get("python")))
    db.add(AgentOwner(agent_id=agent.id, user_id=user.id))
    db.commit()
    if s.get("welcome") or s.get("starters"):
        chat.save_intro(agent.id, s.get("welcome") or "", s.get("starters") or [])
    log.info("invite %s used by %s: agent %s", inv.id, user.email, agent.name)
    return agent
