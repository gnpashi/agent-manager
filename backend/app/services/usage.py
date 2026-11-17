"""Usage per agent and per user (counts only, never content), and the daily
message limit per portal user.

Messages are counted from the web chat transcript (Telegram messages aren't
recorded there). Cost comes from OpenRouter, which reports what each key
spent today and this month; other providers don't say.
"""

import json
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..db import session_factory
from ..models import Agent, AgentOwner, AppSetting, ChatMessage, User
from ..settings import get_settings
from . import openrouter

LIMITS_KEY = "usage_limits"  # {"default": int, "users": {user_id: int}}; 0 = unlimited
PORTAL_SESSION = re.compile(r"^u([0-9a-f]{8})-")


def day_start(days_ago: int = 0) -> datetime:
    """Midnight (in the agents' time zone) `days_ago` days back, in UTC."""
    tz = ZoneInfo(get_settings().agent_timezone)
    local = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days_ago)
    return local.astimezone(timezone.utc)


def get_limits(db: Session) -> dict:
    row = db.get(AppSetting, LIMITS_KEY)
    try:
        data = json.loads(row.value) if row else {}
    except ValueError:
        data = {}
    return {"default": int(data.get("default") or 0), "users": {k: int(v) for k, v in (data.get("users") or {}).items()}}


def save_limits(db: Session, default: int, users: dict[str, int | None]) -> dict:
    limits = get_limits(db)
    limits["default"] = max(0, int(default))
    for uid, v in users.items():
        if v is None:
            limits["users"].pop(uid, None)  # back to the default
        else:
            limits["users"][uid] = max(0, int(v))
    row = db.get(AppSetting, LIMITS_KEY)
    if row is None:
        db.add(AppSetting(key=LIMITS_KEY, value=json.dumps(limits)))
    else:
        row.value = json.dumps(limits)
    db.commit()
    return limits


def limit_for(limits: dict, user_id: str) -> int:
    return limits["users"].get(user_id, limits["default"])


def _count(db: Session, since: datetime, *where) -> int:
    return db.scalar(select(func.count()).select_from(ChatMessage).where(ChatMessage.role == "user", ChatMessage.created_at >= since, *where)) or 0


def user_messages_today(db: Session, user: User) -> int:
    return _count(db, day_start(), ChatMessage.session_id.startswith(f"u{user.id[:8]}-"))


def quota_left(agent_id: str, session_id: str) -> tuple[bool, int]:
    """(may send, the limit) for a message in this conversation. Only portal
    users have limits."""
    m = PORTAL_SESSION.match(session_id)
    if not m:
        return True, 0
    db = session_factory()()
    try:
        owner = db.get(AgentOwner, agent_id)
        user = db.get(User, owner.user_id) if owner else None
        if user is None or not user.id.startswith(m.group(1)):
            return True, 0
        limit = limit_for(get_limits(db), user.id)
        return (limit == 0 or user_messages_today(db, user) < limit), limit
    finally:
        db.close()


def report(db: Session) -> dict:
    today, week, month = day_start(), day_start(6), day_start(29)
    owners = {o.agent_id: o.user_id for o in db.scalars(select(AgentOwner))}
    users = {u.id: u for u in db.scalars(select(User))}
    limits = get_limits(db)

    def counts(*where) -> dict:
        return {"today": _count(db, today, *where), "week": _count(db, week, *where), "month": _count(db, month, *where)}

    last = dict(db.execute(select(ChatMessage.agent_id, func.max(ChatMessage.created_at)).where(ChatMessage.role == "user").group_by(ChatMessage.agent_id)).all())
    agents = []
    for a in db.scalars(select(Agent).order_by(Agent.name)):
        bal = openrouter.cached(a.id) or {}
        key = bal.get("key") or {}
        owner = users.get(owners.get(a.id, ""))
        last_at = last.get(a.id)
        if last_at is not None and last_at.tzinfo is None:
            last_at = last_at.replace(tzinfo=timezone.utc)
        agents.append({
            "id": a.id,
            "name": a.name,
            "owner": owner.email if owner else None,
            "messages": counts(ChatMessage.agent_id == a.id),
            "last_message_at": last_at.isoformat() if last_at else None,
            "cost_today": key.get("usage_daily"),
            "cost_month": key.get("usage_monthly"),
        })  # fmt: skip
    out_users = []
    for u in sorted(users.values(), key=lambda u: u.email):
        prefix = f"u{u.id[:8]}-"
        out_users.append({
            "id": u.id,
            "email": u.email,
            "status": u.status,
            "agents": sorted(a["name"] for a in agents if owners.get(a["id"]) == u.id),
            "messages": counts(ChatMessage.session_id.startswith(prefix)),
            "limit": limits["users"].get(u.id),  # None = the default
        })  # fmt: skip
    return {"default_limit": limits["default"], "agents": agents, "users": out_users, "timezone": get_settings().agent_timezone}
