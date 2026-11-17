"""The manager assistant: an AI the admin talks to in the admin app to look
after agents, users and invites.

It is a small tool-calling loop run by the manager itself (not a PicoClaw
agent), so it has exactly these tools and nothing else: no internet, no code,
no files. It sees technical information only, like the admin pages (never
conversations or users' files). Anything that changes something waits for
the admin to press Confirm; nothing can be deleted. It uses the model and API
key of an agent the admin picks, so no key is ever typed into the chat.
"""

import json
import logging
import re
import threading
import uuid
from datetime import datetime

import httpx
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..models import Agent, AgentOwner, AppSetting, AssistantMessage, Event, Invite, User, UserStatus
from ..settings import get_settings

log = logging.getLogger(__name__)

CONFIG_KEY = "assistant_config"  # {"agent_id": ..., "model": optional override}
MAX_STEPS = 8
HISTORY = 60  # messages sent to the model

# OpenAI-compatible chat endpoints per provider (an agent's api_base wins).
API_BASES = {
    "deepseek": "https://api.deepseek.com/v1",
    "openai": "https://api.openai.com/v1",
    "anthropic": "https://api.anthropic.com/v1",
    "openrouter": "https://openrouter.ai/api/v1",
    "gemini": "https://generativelanguage.googleapis.com/v1beta/openai",
    "groq": "https://api.groq.com/openai/v1",
    "mistral": "https://api.mistral.ai/v1",
}


class AssistantError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def _fn(name: str, description: str, props: dict | None = None, required: list[str] | None = None) -> dict:
    return {
        "type": "function",
        "function": {
            "name": name,
            "description": description,
            "parameters": {"type": "object", "properties": props or {}, "required": required or [], "additionalProperties": False},
        },
    }


S = {"type": "string"}
B = {"type": "boolean"}
I = {"type": "integer"}  # noqa: E741

READ_TOOLS = [
    _fn("server_status", "Overview: number of agents and users, the agent limit, the PicoClaw image, the time zone, Python sandbox state."),
    _fn("list_agents", "All agents: status, model, owner, tools (websites, Python, shell), messages today."),
    _fn("get_agent", "One agent's details: status and error, model, resources, tools, owner, message counts, recent events.", {"name": S}, ["name"]),
    _fn("list_users", "Portal users: status, their agents, messages today, daily limit."),
    _fn("list_invites", "Invite links: state, how many used of how many, expiry, the link."),
    _fn("usage", "Messages per agent and user (today, 7 and 30 days) and OpenRouter spend."),
    _fn("recent_events", "Recent events (technical log), optionally for one agent.", {"agent": S, "limit": I}),
]
ACTION_TOOLS = [
    _fn(
        "create_agent",
        "Create a new agent that copies the model, API key and resources of an existing agent (copy_from). "
        "Optionally give it to a portal user and set its tools.",
        {"name": S, "copy_from": S, "owner_email": S, "description": S, "python": B, "publish": B, "shell": B},
        ["name", "copy_from"],
    ),
    _fn("start_agent", "Start a stopped agent.", {"name": S}, ["name"]),
    _fn("stop_agent", "Stop an agent.", {"name": S}, ["name"]),
    _fn("restart_agent", "Restart an agent.", {"name": S}, ["name"]),
    _fn("set_agent_tools", "Turn an agent's tools on or off (restarts it). Omit what shouldn't change.",
        {"name": S, "python": B, "publish": B, "shell": B}, ["name"]),  # fmt: skip
    _fn("set_user_status", "Approve or disable a portal user (pending users wait for approval).",
        {"email": S, "status": {"type": "string", "enum": ["approved", "disabled"]}}, ["email", "status"]),  # fmt: skip
    _fn("give_agent_to_user", "Give an existing agent (without an owner) to a portal user.", {"email": S, "agent": S}, ["email", "agent"]),
    _fn("set_daily_limit", "Daily message limit for one user (email) or the default for everyone (no email). 0 = no limit.",
        {"email": S, "limit": I}, ["limit"]),  # fmt: skip
    _fn(
        "create_invite",
        "Create an invite link: whoever signs up with it is approved and gets a new agent copied from copy_from.",
        {"label": S, "max_agents": I, "days": I, "copy_from": S, "python": B, "publish": B, "shell": B, "welcome": S},
        ["max_agents", "copy_from"],
    ),
    _fn("set_invite_enabled", "Disable or re-enable an invite link (by its name).", {"label": S, "enabled": B}, ["label", "enabled"]),
]
TOOLS = READ_TOOLS + ACTION_TOOLS
ACTIONS = {t["function"]["name"] for t in ACTION_TOOLS}


def system_prompt() -> str:
    from zoneinfo import ZoneInfo

    now = datetime.now(ZoneInfo(get_settings().agent_timezone)).strftime("%Y-%m-%d %H:%M (%A)")
    return (
        "You are the assistant of the administrator of Agent Manager, the system that runs AI agents (PicoClaw) for "
        "people who use them through a web portal. You help the admin check and manage agents, users and invite links.\n"
        f"Now: {now}, {get_settings().agent_timezone}.\n"
        "- Use the tools to look things up before answering; don't guess.\n"
        "- For a change, call its tool: the admin sees what will happen and presses Confirm or Cancel. Call one change "
        "at a time. Don't ask for confirmation in words first, the button does that.\n"
        "- You can't delete anything (agents, users, invites): say it's done on the admin pages.\n"
        "- New agents and invites copy the model and API key from an existing agent (copy_from). Never ask for API keys.\n"
        "- You see technical information only, never users' conversations or files, and you have no internet.\n"
        "- Answer briefly, in the admin's language (Hebrew if they write in Hebrew)."
    )


# ------------------------------------------------------------------ config
def get_config(db: Session) -> dict:
    row = db.get(AppSetting, CONFIG_KEY)
    try:
        cfg = json.loads(row.value) if row else {}
    except ValueError:
        cfg = {}
    agent = db.get(Agent, cfg.get("agent_id")) if cfg.get("agent_id") else None
    return {"agent_id": agent.id if agent else None, "agent_name": agent.name if agent else None,
            "model": cfg.get("model") or "", "effective_model": (cfg.get("model") or (agent.model if agent else ""))}  # fmt: skip


def save_config(db: Session, agent_id: str, model: str = "") -> dict:
    agent = db.get(Agent, agent_id)
    if agent is None:
        raise AssistantError("Agent not found", 404)
    if agent.provider not in API_BASES and not agent.api_base:
        raise AssistantError(f"{agent.provider} needs an API base URL on that agent")
    value = json.dumps({"agent_id": agent.id, "model": model.strip()})
    row = db.get(AppSetting, CONFIG_KEY)
    if row is None:
        db.add(AppSetting(key=CONFIG_KEY, value=value))
    else:
        row.value = value
    db.commit()
    return get_config(db)


def _llm(db: Session):
    """(url, headers, model) of the chosen agent's model."""
    from .agent_service import _secret

    cfg = get_config(db)
    agent = db.get(Agent, cfg["agent_id"]) if cfg["agent_id"] else None
    if agent is None:
        raise AssistantError("Choose which agent's model the assistant uses (above the chat).", 409)
    base = (agent.api_base or API_BASES.get(agent.provider, "")).rstrip("/")
    key = _secret(agent, "llm_api_key")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    if agent.provider == "anthropic":
        headers["x-api-key"] = key
    return f"{base}/chat/completions", headers, cfg["effective_model"]


def _complete(db: Session, messages: list[dict]) -> dict:
    url, headers, model = _llm(db)
    try:
        r = httpx.post(url, headers=headers, timeout=120,
                       json={"model": model, "messages": messages, "tools": TOOLS, "tool_choice": "auto", "temperature": 0.2})  # fmt: skip
    except httpx.HTTPError as e:
        raise AssistantError(f"Couldn't reach the model ({e.__class__.__name__})", 502) from None
    if r.status_code >= 400:
        try:
            detail = (r.json().get("error") or {}).get("message", "")
        except (ValueError, AttributeError):
            detail = r.text[:200]
        raise AssistantError(f"The model answered {r.status_code}: {detail}"[:300], 502)
    try:
        return r.json()["choices"][0]["message"]
    except (ValueError, KeyError, IndexError):
        raise AssistantError("Unexpected answer from the model", 502) from None


# ------------------------------------------------------------------ conversation
def _rows(db: Session) -> list[AssistantMessage]:
    return list(db.scalars(select(AssistantMessage).order_by(AssistantMessage.id)))


def _for_model(rows: list[AssistantMessage]) -> list[dict]:
    """The recent history, starting at a user message (never in the middle of
    a tool call and its results)."""
    rows = rows[-HISTORY:]
    while rows and rows[0].role != "user":
        rows = rows[1:]
    out = [{"role": "system", "content": system_prompt()}]
    for r in rows:
        if r.role == "tool":
            out.append({"role": "tool", "tool_call_id": r.tool_call_id, "content": r.content})
        elif r.role == "assistant" and r.tool_calls:
            out.append({"role": "assistant", "content": r.content or None, "tool_calls": r.tool_calls})
        else:
            out.append({"role": r.role, "content": r.content})
    return out


def view(db: Session) -> dict:
    """What the admin page shows."""
    msgs = []
    for r in _rows(db):
        if r.role == "tool":
            continue
        if r.role == "assistant" and not r.content and not r.action:
            continue  # only looked something up
        msgs.append({"id": r.id, "role": r.role, "content": r.content, "action": r.action,
                     "created_at": r.created_at.isoformat() if r.created_at else None})  # fmt: skip
    return {"config": get_config(db), "messages": msgs}


def reset(db: Session) -> None:
    for r in _rows(db):
        db.delete(r)
    db.commit()


_busy = threading.Lock()


def send(db: Session, svc, text: str) -> dict:
    text = text.strip()
    if not text:
        raise AssistantError("Write a message")
    _llm(db)  # configured? (before anything is saved)
    if not _busy.acquire(blocking=False):
        raise AssistantError("The assistant is still answering the previous message", 409)
    try:
        # A change still waiting for confirmation is cancelled by a new message.
        for r in _rows(db):
            if r.action and r.action.get("status") == "pending":
                _resolve(db, svc, r, approve=False, note="Cancelled: the admin wrote something else instead.")
        db.add(AssistantMessage(role="user", content=text[:8000]))
        db.commit()
        _loop(db, svc)
        return view(db)
    finally:
        _busy.release()


def confirm(db: Session, svc, action_id: str, approve: bool) -> dict:
    if not _busy.acquire(blocking=False):
        raise AssistantError("The assistant is still answering", 409)
    try:
        row = next((r for r in _rows(db) if r.action and r.action.get("id") == action_id), None)
        if row is None or row.action.get("status") != "pending":
            raise AssistantError("This action isn't waiting for confirmation anymore", 409)
        _resolve(db, svc, row, approve)
        _loop(db, svc)  # the assistant tells the admin how it went
        return view(db)
    finally:
        _busy.release()


def _resolve(db: Session, svc, row: AssistantMessage, approve: bool, note: str = "") -> None:
    action = dict(row.action)
    if approve:
        try:
            result = run_action(db, svc, action["tool"], action["args"])
            action.update(status="done", result=result)
        except Exception as e:  # noqa: BLE001 - report it to the model and the admin
            db.rollback()
            action.update(status="failed", result=str(e)[:500])
    else:
        action.update(status="declined", result=note or "The admin pressed Cancel.")
    row.action = action
    db.add(AssistantMessage(role="tool", tool_call_id=action["call_id"], content=f"{action['status'].upper()}: {action['result']}"))
    db.commit()


def _loop(db: Session, svc) -> None:
    for _ in range(MAX_STEPS):
        msg = _complete(db, _for_model(_rows(db)))
        calls = msg.get("tool_calls") or []
        content = msg.get("content") or ""
        if not calls:
            db.add(AssistantMessage(role="assistant", content=content))
            db.commit()
            return
        row = AssistantMessage(role="assistant", content=content, tool_calls=calls)
        db.add(row)
        db.commit()
        waiting = False
        for c in calls:
            name = (c.get("function") or {}).get("name", "")
            try:
                args = json.loads((c.get("function") or {}).get("arguments") or "{}")
            except ValueError:
                args = {}
            if name in ACTIONS:
                if waiting:
                    result = "Not done: one change at a time. Ask for it again after the admin answers the first one."
                else:
                    try:
                        summary = describe_action(db, name, args)
                    except AssistantError as e:
                        result = f"Can't do that: {e}"
                    else:
                        row.action = {"id": uuid.uuid4().hex[:12], "call_id": c.get("id", ""), "tool": name, "args": args,
                                      "summary": summary, "status": "pending"}  # fmt: skip
                        db.commit()
                        waiting = True
                        continue
            elif name in {t["function"]["name"] for t in READ_TOOLS}:
                try:
                    result = json.dumps(run_read(db, name, args), ensure_ascii=False, default=str)[:12000]
                except AssistantError as e:
                    result = f"Error: {e}"
            else:
                result = f"Unknown tool {name}"
            db.add(AssistantMessage(role="tool", tool_call_id=c.get("id", ""), content=result))
            db.commit()
        if waiting:
            return  # the admin decides; confirm() continues the loop
    db.add(AssistantMessage(role="assistant", content="(Stopped: too many steps for one message.)"))
    db.commit()


# ------------------------------------------------------------------ tools
def _agent(db: Session, name: str) -> Agent:
    a = db.scalars(select(Agent).where(Agent.name == str(name or "").strip().lower())).first()
    if a is None:
        raise AssistantError(f"No agent named '{name}'")
    return a


def _user(db: Session, email: str) -> User:
    u = db.scalars(select(User).where(User.email == str(email or "").strip().lower())).first()
    if u is None:
        raise AssistantError(f"No user with the email '{email}'")
    return u


def _invite(db: Session, label: str) -> Invite:
    rows = [i for i in db.scalars(select(Invite)) if i.label.strip().lower() == str(label or "").strip().lower() or i.id == label]
    if len(rows) != 1:
        raise AssistantError(f"No single invite named '{label}'")
    return rows[0]


def _agent_info(db: Session, a: Agent, owners: dict, users: dict) -> dict:
    from . import usage
    from .agent_service import has_tool

    o = users.get(owners.get(a.id, ""))
    return {
        "name": a.name, "status": a.status, "provider": a.provider, "model": a.model, "owner": o.email if o else None,
        "tools": {"websites": has_tool(a, "publish"), "python": has_tool(a, "python"), "shell": bool(a.exec_enabled)},
        "messages_today": _today(db, a.id, usage),
    }


def _today(db: Session, agent_id: str, usage) -> int:
    from ..models import ChatMessage

    return usage._count(db, usage.day_start(), ChatMessage.agent_id == agent_id)


def run_read(db: Session, name: str, args: dict):
    from . import invites, sandbox, usage

    owners = {o.agent_id: o.user_id for o in db.scalars(select(AgentOwner))}
    users = {u.id: u for u in db.scalars(select(User))}
    agents = list(db.scalars(select(Agent).order_by(Agent.name)))
    if name == "server_status":
        s = get_settings()
        return {"agents": len(agents), "agent_limit": s.max_agents, "running": sum(a.status == "running" for a in agents),
                "users": len(users), "pending_users": sum(u.status == UserStatus.PENDING for u in users.values()),
                "picoclaw_image": s.picoclaw_image, "time_zone": s.agent_timezone, "python_sandbox": sandbox.status()}  # fmt: skip
    if name == "list_agents":
        return [_agent_info(db, a, owners, users) for a in agents]
    if name == "get_agent":
        a = _agent(db, args.get("name"))
        events = db.scalars(select(Event).where(Event.agent_id == a.id).order_by(Event.id.desc()).limit(8))
        rep = next((x for x in usage.report(db)["agents"] if x["id"] == a.id), {})
        return {**_agent_info(db, a, owners, users), "status_detail": (a.status_detail or "")[:600], "image": a.image,
                "memory": a.mem_limit, "cpus": a.cpus, "telegram_bot": a.telegram_bot_username or None,
                "messages": rep.get("messages"), "cost_month": rep.get("cost_month"), "created_at": a.created_at,
                "recent_events": [{"at": e.created_at, "action": e.action, "details": e.details} for e in events]}  # fmt: skip
    if name == "list_users":
        rep = {u["id"]: u for u in usage.report(db)["users"]}
        return [{"email": u.email, "status": u.status, "agents": rep.get(u.id, {}).get("agents", []),
                 "messages_today": rep.get(u.id, {}).get("messages", {}).get("today", 0),
                 "daily_limit": rep.get(u.id, {}).get("limit")} for u in users.values()]  # fmt: skip
    if name == "list_invites":
        return [{k: v for k, v in invites.out(db, i).items() if k in ("label", "state", "used", "max_agents", "expires_at", "link")}
                for i in db.scalars(select(Invite).order_by(Invite.created_at.desc()))]  # fmt: skip
    if name == "usage":
        rep = usage.report(db)
        return {"default_limit": rep["default_limit"], "agents": [{k: a[k] for k in ("name", "owner", "messages", "cost_today", "cost_month")} for a in rep["agents"]],
                "users": [{k: u[k] for k in ("email", "messages", "limit")} for u in rep["users"]]}  # fmt: skip
    if name == "recent_events":
        q = select(Event).order_by(Event.id.desc()).limit(max(1, min(int(args.get("limit") or 20), 50)))
        if args.get("agent"):
            q = q.where(Event.agent_id == _agent(db, args["agent"]).id)
        return [{"at": e.created_at, "agent": e.agent_name, "action": e.action, "details": e.details} for e in db.scalars(q)]
    raise AssistantError(f"Unknown tool {name}")


def _onoff(v) -> str:
    return "on" if v else "off"


def describe_action(db: Session, name: str, a: dict) -> str:
    """What the admin is asked to confirm, written from the arguments (not the
    model's own words), after checking they make sense."""
    if name == "create_agent":
        src = _agent(db, a.get("copy_from"))
        if not re.match(r"^[a-z0-9][a-z0-9-]{1,30}[a-z0-9]$", str(a.get("name", ""))):
            raise AssistantError("Agent names: 3-32 lowercase letters, digits and dashes")
        if db.scalars(select(Agent).where(Agent.name == a["name"])).first():
            raise AssistantError(f"An agent named '{a['name']}' already exists")
        owner = f", for {_user(db, a['owner_email']).email}" if a.get("owner_email") else ""
        tools = ", ".join(f"{k} {_onoff(a[k])}" for k in ("publish", "python", "shell") if k in a)
        return f"Create agent '{a['name']}' with the model and key of '{src.name}' ({src.provider}/{src.model}){owner}" + (f"; tools: {tools}" if tools else "")
    if name in ("start_agent", "stop_agent", "restart_agent"):
        return f"{name.split('_')[0].capitalize()} agent '{_agent(db, a.get('name')).name}'"
    if name == "set_agent_tools":
        ag = _agent(db, a.get("name"))
        changes = ", ".join(f"{k} {_onoff(a[k])}" for k in ("publish", "python", "shell") if k in a)
        if not changes:
            raise AssistantError("Say which tools to change")
        return f"Agent '{ag.name}': {changes} (restarts it)"
    if name == "set_user_status":
        u = _user(db, a.get("email"))
        return f"{'Approve' if a.get('status') == 'approved' else 'Disable'} the user {u.email}"
    if name == "give_agent_to_user":
        u, ag = _user(db, a.get("email")), _agent(db, a.get("agent"))
        o = db.get(AgentOwner, ag.id)
        if o and o.user_id != u.id:
            raise AssistantError(f"'{ag.name}' already belongs to another user")
        return f"Give agent '{ag.name}' to {u.email}"
    if name == "set_daily_limit":
        n = int(a.get("limit") or 0)
        who = _user(db, a["email"]).email if a.get("email") else "everyone (default)"
        return f"Daily message limit for {who}: {n or 'no limit'}"
    if name == "create_invite":
        src = _agent(db, a.get("copy_from"))
        days = f"valid {a['days']} days" if a.get("days") else "no expiry"
        tools = ", ".join(f"{k} {_onoff(a[k])}" for k in ("publish", "python", "shell") if k in a)
        return f"Create invite link '{a.get('label') or 'Invite'}' for up to {int(a.get('max_agents') or 1)} agents, {days}, copying '{src.name}'" + (f"; tools: {tools}" if tools else "")
    if name == "set_invite_enabled":
        inv = _invite(db, a.get("label"))
        return f"{'Enable' if a.get('enabled') else 'Disable'} the invite link '{inv.label or inv.id}'"
    raise AssistantError(f"Unknown action {name}")


def run_action(db: Session, svc, name: str, a: dict) -> str:
    from . import invites, usage
    from .agent_service import _secret

    if name == "create_agent":
        src = _agent(db, a["copy_from"])
        agent = svc.create(name=a["name"], description=a.get("description") or "", provider=src.provider, model=src.model,
                           api_key=_secret(src, "llm_api_key"), api_base=src.api_base or "", telegram_token="", allow_from=[],
                           exec_enabled=bool(a.get("shell")), mem_limit=src.mem_limit, cpus=src.cpus)  # fmt: skip
        svc.apply_tool_flags(agent, publish=a.get("publish", True) is not False, python=bool(a.get("python")))
        if a.get("owner_email"):
            db.add(AgentOwner(agent_id=agent.id, user_id=_user(db, a["owner_email"]).id))
        db.add(Event(agent_id=agent.id, agent_name=agent.name, action="created_by_assistant", details=f"copy of {src.name}"))
        db.commit()
        threading.Thread(target=_provision, args=(agent.id,), daemon=True).start()
        return f"Agent '{agent.name}' is being created (about a minute)."
    if name in ("start_agent", "stop_agent", "restart_agent"):
        ag = _agent(db, a["name"])
        getattr(svc, name.split("_")[0])(ag.id)
        return f"{ag.name} is {svc.get(ag.id).status}."
    if name == "set_agent_tools":
        ag = _agent(db, a["name"])
        if "shell" in a and bool(a["shell"]) != bool(ag.exec_enabled):
            svc.update(ag.id, {"exec_enabled": bool(a["shell"])})
        if "publish" in a or "python" in a:
            svc.set_tools(ag.id, publish=a.get("publish"), python=a.get("python"))
            if a.get("python"):
                from . import sandbox

                sandbox.ensure_image_in_background()
        return f"Done. {ag.name} is {svc.get(ag.id).status}."
    if name == "set_user_status":
        u = _user(db, a["email"])
        u.status = UserStatus.APPROVED if a["status"] == "approved" else UserStatus.DISABLED
        if u.status == UserStatus.APPROVED and not u.approved_at:
            from datetime import timezone

            u.approved_at = datetime.now(timezone.utc)
        db.add(Event(action="user_updated", details=f"{u.email}: status={u.status} (assistant)"))
        db.commit()
        return f"{u.email} is {u.status}."
    if name == "give_agent_to_user":
        u, ag = _user(db, a["email"]), _agent(db, a["agent"])
        if db.get(AgentOwner, ag.id) is None:
            db.add(AgentOwner(agent_id=ag.id, user_id=u.id))
            db.commit()
        return f"{ag.name} now belongs to {u.email}."
    if name == "set_daily_limit":
        n = max(0, int(a.get("limit") or 0))
        limits = usage.get_limits(db)
        if a.get("email"):
            usage.save_limits(db, limits["default"], {_user(db, a["email"]).id: n})
        else:
            usage.save_limits(db, n, {})
        return "Saved."
    if name == "create_invite":
        inv = invites.create(db, label=a.get("label") or "", max_agents=int(a.get("max_agents") or 1), expires_days=a.get("days") or None,
                             settings={"self_publish": a.get("publish", True) is not False, "python": bool(a.get("python")),
                                       "exec_enabled": bool(a.get("shell")), "welcome": a.get("welcome") or ""},
                             api_key="", template_agent_id=_agent(db, a["copy_from"]).id)  # fmt: skip
        return f"Invite link: {invites.out(db, inv)['link']}"
    if name == "set_invite_enabled":
        inv = _invite(db, a["label"])
        inv.disabled = not a["enabled"]
        db.commit()
        return f"The invite is {invites.state(inv)}."
    raise AssistantError(f"Unknown action {name}")


def _provision(agent_id: str) -> None:
    from ..api.routes import docker_service
    from ..db import session_factory
    from .agent_service import AgentService

    db = session_factory()()
    try:
        AgentService(db, docker_service()).provision(agent_id)
    finally:
        db.close()
