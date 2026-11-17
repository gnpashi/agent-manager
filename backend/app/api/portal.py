"""Public user portal: sign up, log in, and chat with the one agent the admin
assigned. Served by a separate app (app.portal_main) on its own port, which is
the only thing exposed to the internet (e.g. through a Cloudflare Tunnel). No
admin route exists in that app.

Chat/file routes use the same URLs as the admin app, so links stored in the
transcript work in both; here they require a logged-in, approved user who owns
the agent, and conversations are limited to the user's own sessions.
"""

import logging
import re
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, WebSocket
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db, session_factory
from ..models import Agent, AgentOwner, User, UserStatus
from ..services.agent_service import AgentService
from ..services.notifier import notify
from ..settings import get_settings
from .routes import (
    SessionRenameIn,
    _read_body,
    add_push_routes,
    add_voice_routes,
    chat_file_response,
    delete_chat_session,
    docker_service,
    rename_chat_session,
    run_chat_socket,
    workspace_file_response,
)

router = APIRouter(prefix="/api")
log = logging.getLogger(__name__)
_ph = PasswordHasher()
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")
MIN_PASSWORD = 8

# --------------------------------------------------------------- rate limits
_hits: dict[str, deque] = defaultdict(deque)


def _limited(key: str, limit: int, window: int) -> bool:
    q = _hits[key]
    now = time.monotonic()
    while q and now - q[0] > window:
        q.popleft()
    if len(q) >= limit:
        return True
    q.append(now)
    return False


def client_ip(request: Request) -> str:
    # The portal port is bound to 127.0.0.1 and reached through Cloudflare's
    # tunnel, which sets CF-Connecting-IP to the real visitor address.
    return request.headers.get("cf-connecting-ip") or (request.client.host if request.client else "?")


# --------------------------------------------------------------- helpers
def _pw_tag(user: User) -> str:
    """Changes when the password changes, so a reset logs out old sessions."""
    return user.password_hash[-16:]


def session_prefix(user: User) -> str:
    return f"u{user.id[:8]}-"


def _check_csrf(request: Request) -> None:
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "agent-manager":
        raise HTTPException(403, "Missing X-Requested-With header")


def _load_user(db: Session, sess: dict) -> User | None:
    uid = sess.get("uid")
    if not uid:
        return None
    user = db.get(User, uid)
    if user is None or user.status == UserStatus.DISABLED or sess.get("pw") != _pw_tag(user):
        return None
    return user


def current_user(request: Request, db: Session = Depends(get_db)) -> User:
    _check_csrf(request)
    user = _load_user(db, request.session)
    if user is None:
        request.session.clear()
        raise HTTPException(401, "Not logged in")
    return user


def owns(db: Session, user: User, agent_id: str) -> bool:
    if user.status != UserStatus.APPROVED:
        return False
    o = db.get(AgentOwner, agent_id)
    return o is not None and o.user_id == user.id


def owned_agent(agent_id: str, user: User = Depends(current_user), db: Session = Depends(get_db)) -> User:
    """The user is approved and this is one of their agents (404 otherwise, so
    other agents' ids are not even confirmed to exist)."""
    if not owns(db, user, agent_id):
        raise HTTPException(404, "Not found")
    return user


def _agent_info(agent: Agent | None) -> dict | None:
    if agent is None:
        return None
    secrets = {s.kind for s in agent.secrets}
    return {
        "id": agent.id,
        "name": agent.name,
        "description": agent.description,
        "status": agent.status,
        "chat_enabled": "pico_token" in secrets,
    }


# --------------------------------------------------------------- account
class RegisterIn(BaseModel):
    email: str = Field(max_length=254)
    name: str = Field(default="", max_length=100)
    password: str = Field(max_length=200)
    invite: str = Field(default="", max_length=64)


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


@router.get("/portal/invite/{token}")
def invite_info(token: str, db: Session = Depends(get_db)):
    """Whether an invite link still works (nothing about its settings)."""
    from ..services import invites

    inv = invites.by_token(db, token)
    return {"valid": bool(inv and invites.is_open(inv))}


def _provision_bg(agent_id: str) -> None:
    db = session_factory()()
    try:
        _svc(db).provision(agent_id)
    finally:
        db.close()


@router.post("/portal/register")
def register(body: RegisterIn, request: Request, bg: BackgroundTasks, db: Session = Depends(get_db)):
    _check_csrf(request)
    if _limited(f"reg:{client_ip(request)}", 5, 3600):
        raise HTTPException(429, "Too many sign-ups from your network. Try again later.")
    email = body.email.strip().lower()
    if not EMAIL_RE.match(email):
        raise HTTPException(400, "Enter a valid email address")
    if len(body.password) < MIN_PASSWORD:
        raise HTTPException(400, f"Use a password of at least {MIN_PASSWORD} characters")
    if db.scalars(select(User).where(User.email == email)).first():
        # Same answer as a new sign-up: don't reveal which emails have accounts.
        return {"status": UserStatus.PENDING}
    user = User(email=email, name=body.name.strip(), password_hash=_ph.hash(body.password))
    db.add(user)
    db.commit()

    if body.invite:
        # An invite link: approved at once, with a new agent of their own. If the
        # link has expired or is used up, it's an ordinary sign-up.
        from ..models import Event
        from ..services import invites
        from ..services.agent_service import AgentError

        inv = invites.by_token(db, body.invite)
        if inv is not None:
            try:
                agent = invites.redeem(db, _svc(db), inv, user)
            except (invites.InviteError, AgentError) as e:
                log.warning("invite sign-up for %s fell back to approval: %s", email, e)
                db.rollback()
            else:
                user.status = UserStatus.APPROVED
                user.approved_at = datetime.now(timezone.utc)
                db.add(Event(agent_id=agent.id, agent_name=agent.name, action="invite_used",
                             details=f"{email} via {inv.label or 'invite'} ({inv.used}/{inv.max_agents})"))  # fmt: skip
                db.commit()
                bg.add_task(_provision_bg, agent.id)
                notify(db, f"👤 {email} signed up with the invite {inv.label or ''}: agent {agent.name} is being created.")
                return {"status": UserStatus.APPROVED, "invite": "used"}
        notify(db, f"👤 New sign-up waiting for approval: {email} (the invite link was not valid)")
        return {"status": UserStatus.PENDING, "invite": "invalid"}

    notify(db, f"👤 New sign-up waiting for approval: {email}" + (f" ({user.name})" if user.name else ""))
    return {"status": UserStatus.PENDING}


@router.post("/portal/login")
def login(body: LoginIn, request: Request, db: Session = Depends(get_db)):
    _check_csrf(request)
    email = body.email.strip().lower()
    if _limited(f"login-ip:{client_ip(request)}", 20, 900) or _limited(f"login-email:{email}", 8, 900):
        raise HTTPException(429, "Too many attempts. Try again in a few minutes.")
    user = db.scalars(select(User).where(User.email == email)).first()
    try:
        ok = user is not None and _ph.verify(user.password_hash, body.password)
    except (VerifyMismatchError, InvalidHashError):
        ok = False
    if not ok:
        raise HTTPException(401, "Wrong email or password")
    if user.status == UserStatus.DISABLED:
        raise HTTPException(403, "This account is disabled")
    request.session.clear()
    request.session.update({"uid": user.id, "pw": _pw_tag(user)})
    user.last_login_at = datetime.now(timezone.utc)
    db.commit()
    return me(user, db)


@router.post("/portal/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@router.get("/portal/me")
def me(user: User = Depends(current_user), db: Session = Depends(get_db)):
    agents = []
    if user.status == UserStatus.APPROVED:
        ids = [o.agent_id for o in db.scalars(select(AgentOwner).where(AgentOwner.user_id == user.id))]
        agents = sorted((a for a in (db.get(Agent, i) for i in ids) if a), key=lambda a: a.name)
    return {
        "email": user.email,
        "name": user.name,
        "status": user.status,
        "agents": [_agent_info(a) for a in agents],
        "agent": _agent_info(agents[0]) if agents else None,  # older clients
        "session_prefix": session_prefix(user),
    }


# --------------------------------------------------------------- chat (own agent only)
def _svc(db: Session) -> AgentService:
    return AgentService(db, docker_service())


@router.get("/agents/{agent_id}/chat/sessions")
def chat_sessions(agent_id: str, user: User = Depends(owned_agent)):
    from ..services import chat

    return chat.sessions(agent_id, session_prefix(user))


def _own_session(user: User, session_id: str) -> None:
    if not session_id.startswith(session_prefix(user)) or not re.match(r"^[A-Za-z0-9_-]{1,64}$", session_id):
        raise HTTPException(404, "Not found")


@router.get("/agents/{agent_id}/chat/history")
def chat_history(agent_id: str, session_id: str, before: str = "", limit: int = 100, user: User = Depends(owned_agent)):
    from ..services import chat

    _own_session(user, session_id)
    return chat.history(agent_id, session_id, limit, before)


@router.patch("/agents/{agent_id}/chat/sessions/{session_id}", status_code=204)
async def chat_rename(agent_id: str, session_id: str, body: SessionRenameIn, user: User = Depends(owned_agent)):
    _own_session(user, session_id)
    await rename_chat_session(agent_id, session_id, body.title)
    return Response(status_code=204)


@router.delete("/agents/{agent_id}/chat/sessions/{session_id}", status_code=204)
async def chat_delete(agent_id: str, session_id: str, user: User = Depends(owned_agent)):
    _own_session(user, session_id)
    await delete_chat_session(agent_id, session_id)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/chat/search")
def chat_search(agent_id: str, q: str = "", user: User = Depends(owned_agent)):
    from ..services import chat

    return chat.search(agent_id, q, session_prefix(user))


@router.get("/agents/{agent_id}/chat/intro")
def chat_intro(agent_id: str, user: User = Depends(owned_agent)):
    from ..services import chat

    return chat.get_intro(agent_id)


def _own_job(user: User):
    """Only the reminders this user set in their own web chat conversations."""
    prefix = "pico:" + session_prefix(user)

    def allow(job: dict) -> bool:
        payload = job.get("payload") or {}
        return payload.get("channel") == "pico" and str(payload.get("to") or "").startswith(prefix)

    return allow


@router.get("/agents/{agent_id}/reminders")
def reminders(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    from .routes import _call

    return _call(_svc(db).list_reminders, agent_id, _own_job(user))


@router.delete("/agents/{agent_id}/reminders/{job_id}", status_code=204)
async def cancel_reminder(agent_id: str, job_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    import asyncio

    from .routes import _call, chat_hub

    await asyncio.to_thread(_call, _svc(db).cancel_reminder, agent_id, job_id, _own_job(user))
    await chat_hub().drop_agent(agent_id)
    return Response(status_code=204)


def _push_owner(user: User = Depends(current_user)) -> str:
    if user.status != UserStatus.APPROVED:
        raise HTTPException(403, "Your account isn't approved yet")
    return f"user:{user.id}"


add_push_routes(router, _push_owner)


def _voice_agent(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)) -> None:
    from ..services import usage

    # Transcription is paid for with the admin's key: a generous cap per user.
    if _limited(f"voice:{user.id}", 60, 3600):
        raise HTTPException(429, "Too many voice messages for now. Try again later.")
    limit = usage.limit_for(usage.get_limits(db), user.id)
    if limit and usage.user_messages_today(db, user) >= limit:
        raise HTTPException(429, "You've reached today's message limit.")


add_voice_routes(router, current_user, _voice_agent)


@router.post("/agents/{agent_id}/files/upload")
async def upload_file(agent_id: str, request: Request, filename: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    import asyncio

    from .routes import _call

    data = await _read_body(request, get_settings().chat_upload_max_mb)
    return await asyncio.to_thread(_call, _svc(db).upload_file, agent_id, filename, data, "uploads")


# The workspace is the user's: their files, the website, memory and the
# assistant's instructions. skills/ is kept up to date by the manager (it
# holds e.g. the OpenRouter balance) and isn't part of it. The config, with
# the API keys, lives outside the workspace.
MANAGED = "skills/"


def _user_path(path: str) -> str:
    p = (path or "").strip().lstrip("/")
    if not p or p.startswith(MANAGED) or ".." in p.split("/"):
        raise HTTPException(404, "Not found")
    return p


@router.get("/agents/{agent_id}/files")
def list_files(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    from .routes import _call

    return [f for f in _call(_svc(db).list_files, agent_id) if not f["path"].startswith(MANAGED)]


@router.get("/agents/{agent_id}/files/download")
def download_file(agent_id: str, path: str, inline: bool = False, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    return workspace_file_response(_svc(db), agent_id, _user_path(path), inline)


@router.delete("/agents/{agent_id}/files", status_code=204)
def delete_file(agent_id: str, path: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    from .routes import _call

    from ..services.agent_service import PERSONA_FILES

    p = _user_path(path)
    if p in PERSONA_FILES or p in ("AGENTS.md", "IDENTITY.md"):
        raise HTTPException(400, "This file can be cleared in Memory, not deleted")
    _call(_svc(db).delete_file, agent_id, p)
    return Response(status_code=204)


# --------------------------------------------------------------- website
@router.get("/agents/{agent_id}/site")
def site(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    from .routes import _call

    return _call(_svc(db).site_status, agent_id)


@router.post("/agents/{agent_id}/site/publish")
async def publish_site(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    import asyncio

    from .routes import _call

    if _limited(f"publish:{agent_id}", 10, 3600):
        raise HTTPException(429, "Too many publishes. Try again later.")
    return await asyncio.to_thread(_call, _svc(db).publish_site, agent_id)


@router.post("/agents/{agent_id}/site/unpublish")
async def unpublish_site(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    import asyncio

    from .routes import _call

    return await asyncio.to_thread(_call, _svc(db).unpublish_site, agent_id)


# --------------------------------------------------------------- memory
class MemoryIn(BaseModel):
    content: str = Field(default="", max_length=256 * 1024)


@router.get("/agents/{agent_id}/memory")
def memory(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    """What the assistant knows and how it behaves: its instruction and memory
    files, plus the daily notes it writes (memory/YYYYMM/YYYYMMDD.md)."""
    from .routes import _call

    svc = _svc(db)
    files = _call(svc.read_persona, agent_id)
    notes = [f for f in _call(svc.list_files, agent_id) if f["path"].startswith("memory/") and f["path"] != "memory/MEMORY.md"]
    return {"files": files, "notes": sorted(notes, key=lambda f: f["path"], reverse=True)}


@router.put("/agents/{agent_id}/memory/{name:path}")
def save_memory(agent_id: str, name: str, body: MemoryIn, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    from .routes import _call

    _call(_svc(db).write_persona, agent_id, name, body.content)
    return {"ok": True}


@router.post("/agents/{agent_id}/memory/clear")
def clear_memory(agent_id: str, user: User = Depends(owned_agent), db: Session = Depends(get_db)):
    """Forget everything about the user: long-term memory, the facts about
    them and the daily notes (the assistant's instructions stay)."""
    from .routes import _call

    svc = _svc(db)
    for name in ("memory/MEMORY.md", "USER.md"):
        _call(svc.write_persona, agent_id, name, "")
    for f in _call(svc.list_files, agent_id):
        if f["path"].startswith("memory/") and f["path"] != "memory/MEMORY.md":
            _call(svc.delete_file, agent_id, f["path"])
    return {"ok": True}


@router.get("/agents/{agent_id}/chat/files/{stored}")
def chat_file(agent_id: str, stored: str, inline: bool = False, user: User = Depends(owned_agent)):
    return chat_file_response(agent_id, stored, inline)


@router.websocket("/agents/{agent_id}/chat/ws")
async def chat_ws(ws: WebSocket, agent_id: str, session_id: str = ""):
    db = session_factory()()
    try:
        user = _load_user(db, ws.session)
        allowed = (
            user is not None
            and user.status == UserStatus.APPROVED
            and owns(db, user, agent_id)
            and session_id.startswith(session_prefix(user))
            and re.match(r"^[A-Za-z0-9_-]{1,64}$", session_id) is not None
        )
    finally:
        db.close()
    if not allowed:
        await ws.close(code=4401)
        return
    await run_chat_socket(ws, agent_id, session_id)
