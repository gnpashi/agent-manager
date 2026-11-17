import asyncio
import re
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from ..auth import require_admin, verify_login, ws_admin
from ..db import get_db, session_factory
from .. import crypto
from ..schemas import (
    AgentCreate,
    AgentOut,
    AgentUpdate,
    AlertSettingsIn,
    BatchIn,
    DuplicateIn,
    EventOut,
    LoginIn,
    PersonaIn,
    UpgradeIn,
)
from ..services.agent_service import AgentError, AgentService
from ..services.docker_service import DockerService
from ..services import backup, notifier, releases
from ..services.log_stream import LogFollower, follow_until_stopped
from ..services.picoclaw_config import PROVIDERS
from ..services.telegram import TelegramError
from ..settings import get_settings

router = APIRouter(prefix="/api")
_docker: DockerService | None = None


def docker_service() -> DockerService:
    global _docker
    if _docker is None:
        _docker = DockerService()
    return _docker


def service(db: Session = Depends(get_db)) -> AgentService:
    return AgentService(db, docker_service())


def _call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except AgentError as e:
        raise HTTPException(e.status_code, str(e)) from None
    except TelegramError as e:
        raise HTTPException(400, str(e)) from None


# ---------- auth ----------
@router.post("/login")
def login(body: LoginIn, request: Request):
    if not verify_login(request, body.username, body.password):
        raise HTTPException(401, "Invalid username or password")
    request.session.clear()
    request.session["user"] = body.username
    return {"user": body.username}


@router.post("/logout")
def logout(request: Request):
    request.session.clear()
    return {"ok": True}


@router.get("/me")
def me(user: str = Depends(require_admin)):
    return {"user": user}


# ---------- meta ----------
@router.get("/meta", dependencies=[Depends(require_admin)])
def meta():
    s = get_settings()
    return {
        "providers": [{"id": k, **v} for k, v in PROVIDERS.items()],
        "image": s.picoclaw_image,
        "max_agents": s.max_agents,
        "default_mem_limit": s.agent_mem_limit,
        "default_cpus": s.agent_cpus,
    }


# ---------- agents ----------
@router.get("/agents", response_model=list[AgentOut], dependencies=[Depends(require_admin)])
def list_agents(svc: AgentService = Depends(service)):
    return [AgentOut.of(a) for a in svc.all()]


def _provision_bg(agent_id: str, seed_files: dict[str, bytes] | None = None) -> None:
    db = session_factory()()
    try:
        AgentService(db, docker_service()).provision(agent_id, seed_files)
    finally:
        db.close()


@router.post("/agents", response_model=AgentOut, status_code=202, dependencies=[Depends(require_admin)])
def create_agent(body: AgentCreate, bg: BackgroundTasks, svc: AgentService = Depends(service)):
    agent = _call(svc.create, **body.model_dump())
    bg.add_task(_provision_bg, agent.id)
    return AgentOut.of(agent)


def _provision_many_bg(agent_ids: list[str], seed_files: dict[str, bytes]) -> None:
    # Sequential: the image is pulled once and the host isn't hit by N onboardings at once.
    for aid in agent_ids:
        _provision_bg(aid, seed_files)


def _public_plan(plan: dict) -> dict:
    return {
        "ok": plan["ok"],
        "error": plan["error"],
        "items": [{k: v for k, v in r.items() if not k.startswith("_")} for r in plan["items"]],
        "settings": plan["settings"],
        "copied_files": sorted(plan["seed_files"]),
    }


@router.post("/agents/batch", dependencies=[Depends(require_admin)])
def create_batch(body: BatchIn, bg: BackgroundTasks, svc: AgentService = Depends(service)):
    spec = body.model_dump(exclude={"dry_run"})
    spec["copy_persona"] = spec["copy_memory"] = False  # users' private content stays with their agent
    spec["items"] = [i.model_dump() for i in body.items]
    plan = _call(svc.plan_batch, **spec)
    out = _public_plan(plan)
    if body.dry_run or not plan["ok"]:
        return out
    agents = _call(svc.create_batch, plan)
    bg.add_task(_provision_many_bg, [a.id for a in agents], plan["seed_files"])
    out["created"] = [AgentOut.of(a).model_dump(mode="json") for a in agents]
    return out


@router.post("/agents/{agent_id}/duplicate", response_model=AgentOut, status_code=202, dependencies=[Depends(require_admin)])
def duplicate_agent(agent_id: str, body: DuplicateIn, bg: BackgroundTasks, svc: AgentService = Depends(service)):
    plan = _call(
        svc.plan_batch,
        template_agent_id=agent_id,
        api_key=body.api_key,
        # The persona and memory are the user's: never copied by the admin.
        copy_persona=False,
        copy_memory=False,
        items=[{"name": body.name, "telegram_token": body.telegram_token}],
    )
    if not plan["ok"]:
        raise HTTPException(400, (plan["items"] and plan["items"][0]["error"]) or plan["error"])
    agent = _call(svc.create_batch, plan)[0]
    bg.add_task(_provision_bg, agent.id, plan["seed_files"])
    return AgentOut.of(agent)


@router.get("/agents/{agent_id}", response_model=AgentOut, dependencies=[Depends(require_admin)])
def get_agent(agent_id: str, svc: AgentService = Depends(service)):
    return AgentOut.of(_call(svc.get, agent_id))


@router.patch("/agents/{agent_id}", response_model=AgentOut, dependencies=[Depends(require_admin)])
def update_agent(agent_id: str, body: AgentUpdate, svc: AgentService = Depends(service)):
    return AgentOut.of(_call(svc.update, agent_id, body.model_dump()))


def _upgrade_bg(agent_id: str, image: str) -> None:
    db = session_factory()()
    try:
        AgentService(db, docker_service()).upgrade(agent_id, image)
    except AgentError:
        pass  # recorded on the agent / in events
    finally:
        db.close()


@router.post("/agents/{agent_id}/upgrade", response_model=AgentOut, status_code=202, dependencies=[Depends(require_admin)])
def upgrade_agent(agent_id: str, body: UpgradeIn, bg: BackgroundTasks, svc: AgentService = Depends(service)):
    agent, image = _call(svc.check_upgrade, agent_id, body.image)
    agent.status_detail = f"Upgrade to {image} queued"
    svc.db.commit()
    bg.add_task(_upgrade_bg, agent_id, image)
    return AgentOut.of(agent)


@router.get("/agents/{agent_id}/balance", dependencies=[Depends(require_admin)])
def agent_balance(agent_id: str, refresh: bool = False, svc: AgentService = Depends(service)):
    from ..services import openrouter

    agent = _call(svc.get, agent_id)
    if not openrouter.is_openrouter(agent.provider, agent.api_base):
        return {"applicable": False}
    result = svc.refresh_balance(agent) if refresh or openrouter.cached(agent.id) is None else openrouter.cached(agent.id)
    return {"applicable": True, **(result or {})}


@router.post("/agents/{agent_id}/{action}", response_model=AgentOut, dependencies=[Depends(require_admin)])
def power(agent_id: str, action: str, svc: AgentService = Depends(service)):
    fn = {"start": svc.start, "stop": svc.stop, "restart": svc.restart}.get(action)
    if not fn:
        raise HTTPException(404, "Unknown action")
    return AgentOut.of(_call(fn, agent_id))


@router.delete("/agents/{agent_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_agent(agent_id: str, svc: AgentService = Depends(service)):
    _call(svc.delete, agent_id)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/logs", dependencies=[Depends(require_admin)])
def agent_logs(agent_id: str, tail: int = 200, svc: AgentService = Depends(service)):
    agent = _call(svc.get, agent_id)
    if not agent.container_id:
        return {"logs": ""}
    return {"logs": svc.docker.logs(agent.container_id, tail=min(max(tail, 1), 5000))}


@router.get("/agents/{agent_id}/stats", dependencies=[Depends(require_admin)])
def agent_stats(agent_id: str, svc: AgentService = Depends(service)):
    agent = _call(svc.get, agent_id)
    stats = svc.docker.stats(agent.container_id) if agent.container_id else None
    info = svc.docker.inspect(agent.container_id) if agent.container_id else None
    return JSONResponse({"stats": stats, "container": info})


# ---------- settings: alerts ----------
@router.get("/settings/alerts", dependencies=[Depends(require_admin)])
def get_alerts(db: Session = Depends(get_db)):
    cfg = notifier.get_alert_config(db)
    return {
        "enabled": cfg["enabled"],
        "chat_id": cfg["chat_id"],
        "token_masked": crypto.mask(cfg["token"]) if cfg["token"] else "",
    }


@router.put("/settings/alerts", dependencies=[Depends(require_admin)])
def put_alerts(body: AlertSettingsIn, db: Session = Depends(get_db)):
    if body.token:
        from ..services.telegram import TelegramError, check_token_format

        try:
            check_token_format(body.token)
        except TelegramError as e:
            raise HTTPException(400, str(e)) from None
    notifier.save_alert_config(db, token=body.token, chat_id=body.chat_id, enabled=body.enabled)
    return get_alerts(db)


def _alert_token(db: Session, body: AlertSettingsIn | None) -> str:
    token = (body.token if body and body.token else "") or notifier.get_alert_config(db)["token"]
    if not token:
        raise HTTPException(400, "Set the alert bot token first")
    return token


@router.post("/settings/alerts/detect-chat", dependencies=[Depends(require_admin)])
def detect_chat(body: AlertSettingsIn | None = None, db: Session = Depends(get_db)):
    try:
        return notifier.detect_chat_id(_alert_token(db, body))
    except notifier.AlertError as e:
        raise HTTPException(400, str(e)) from None


@router.post("/settings/alerts/test", dependencies=[Depends(require_admin)])
def test_alert(body: AlertSettingsIn | None = None, db: Session = Depends(get_db)):
    cfg = notifier.get_alert_config(db)
    chat = (body.chat_id if body and body.chat_id else "") or cfg["chat_id"]
    if not chat:
        raise HTTPException(400, "Set the chat ID first")
    try:
        notifier.send_message(_alert_token(db, body), chat, "✅ Agent Manager alerts are working.")
    except notifier.AlertError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


# ---------- backups ----------
class RestoreIn(BaseModel):
    agents: list[str] | None = None
    restore_settings: bool = False


def _bcall(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except backup.BackupError as e:
        raise HTTPException(e.status_code, str(e)) from None


@router.get("/backups", dependencies=[Depends(require_admin)])
def list_backups():
    s = get_settings()
    return {
        "backups": backup.list_backups(),
        "schedule": {"enabled": s.backups_enabled, "hour_utc": s.backup_hour_utc, "keep": s.backup_keep},
    }


@router.post("/backups", dependencies=[Depends(require_admin)])
def create_backup(db: Session = Depends(get_db)):
    meta = backup.create_backup(db, docker_service(), reason="manual")
    backup.prune(get_settings().backup_keep)
    return meta


@router.post("/backups/upload", dependencies=[Depends(require_admin)])
async def upload_backup(request: Request, filename: str | None = None):
    # Raw body upload (no multipart dependency), streamed to disk.
    import os

    tmp = backup.upload_tmp_path()
    total = 0
    limit = get_settings().backup_max_upload_mb * 1024 * 1024
    try:
        with open(tmp, "wb") as f:
            async for chunk in request.stream():
                total += len(chunk)
                if total > limit:
                    raise HTTPException(413, "Backup file too large")
                f.write(chunk)
        return await asyncio.to_thread(_bcall, backup.save_upload, tmp, filename)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


@router.get("/backups/{name}", dependencies=[Depends(require_admin)])
def download_backup(name: str):
    path = _bcall(backup.path_for_download, name)
    return FileResponse(path, media_type="application/octet-stream", filename=name)


@router.delete("/backups/{name}", status_code=204, dependencies=[Depends(require_admin)])
def delete_backup(name: str):
    _bcall(backup.delete_backup, name)
    return Response(status_code=204)


@router.post("/backups/{name}/restore", dependencies=[Depends(require_admin)])
def restore_backup(name: str, body: RestoreIn, db: Session = Depends(get_db)):
    svc = AgentService(db, docker_service())
    return _bcall(backup.restore, db, svc, name, body.agents, body.restore_settings)


# ---------- portal users (admin) ----------
class UserUpdateIn(BaseModel):
    status: str | None = None  # pending | approved | disabled
    agent_ids: list[str] | None = None  # the user's agents (replaces the list)
    agent_id: str | None = None  # older clients: one agent, "" = none
    name: str | None = None


class PasswordIn(BaseModel):
    password: str


def _user_out(u, agents: dict, owners: dict) -> dict:
    mine = sorted((agents[aid] for aid, uid in owners.items() if uid == u.id and aid in agents), key=lambda a: a.name)
    return {
        "id": u.id,
        "email": u.email,
        "name": u.name,
        "status": u.status,
        "agents": [{"id": a.id, "name": a.name} for a in mine],
        # One agent per user before; kept for older clients.
        "agent_id": mine[0].id if mine else None,
        "agent_name": mine[0].name if mine else None,
        "created_at": u.created_at.isoformat() if u.created_at else None,
        "approved_at": u.approved_at.isoformat() if u.approved_at else None,
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else None,
    }


@router.get("/users", dependencies=[Depends(require_admin)])
def list_users(db: Session = Depends(get_db)):
    from sqlalchemy import select

    from ..models import Agent, User

    from ..models import AgentOwner

    agents = {a.id: a for a in db.scalars(select(Agent))}
    owners = {o.agent_id: o.user_id for o in db.scalars(select(AgentOwner))}
    users = db.scalars(select(User).order_by(User.created_at.desc())).all()
    # Pending first, then the rest, newest first within each group.
    users = sorted(users, key=lambda u: u.status != "pending")
    return [_user_out(u, agents, owners) for u in users]


@router.patch("/users/{user_id}", dependencies=[Depends(require_admin)])
def update_user(user_id: str, body: UserUpdateIn, db: Session = Depends(get_db)):
    from datetime import datetime, timezone

    from sqlalchemy import select

    from ..models import Agent, Event, User, UserStatus

    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(404, "User not found")
    if body.status is not None:
        if body.status not in (UserStatus.PENDING, UserStatus.APPROVED, UserStatus.DISABLED):
            raise HTTPException(400, "Invalid status")
        if body.status == UserStatus.APPROVED and u.status != UserStatus.APPROVED:
            u.approved_at = datetime.now(timezone.utc)
        u.status = body.status
    from ..models import AgentOwner

    wanted = body.agent_ids
    if wanted is None and body.agent_id is not None:  # older clients: one agent
        wanted = [body.agent_id] if body.agent_id else []
    if wanted is not None:
        wanted = list(dict.fromkeys(a for a in wanted if a))
        for aid in wanted:
            agent = db.get(Agent, aid)
            if agent is None:
                raise HTTPException(404, "Agent not found")
            owner = db.get(AgentOwner, aid)
            if owner and owner.user_id != u.id:
                other = db.get(User, owner.user_id)
                raise HTTPException(409, f"{agent.name} is already assigned to {other.email if other else 'another user'}")
        for o in db.scalars(select(AgentOwner).where(AgentOwner.user_id == u.id)):
            if o.agent_id not in wanted:
                db.delete(o)
        for aid in wanted:
            if db.get(AgentOwner, aid) is None:
                db.add(AgentOwner(agent_id=aid, user_id=u.id))
    if body.name is not None:
        u.name = body.name.strip()[:100]
    db.flush()
    names = [db.get(Agent, o.agent_id).name for o in db.scalars(select(AgentOwner).where(AgentOwner.user_id == u.id))]
    db.add(Event(action="user_updated", details=f"{u.email}: status={u.status}, agents={', '.join(names) or '-'}"))
    db.commit()
    agents = {a.id: a for a in db.scalars(select(Agent))}
    owners = {o.agent_id: o.user_id for o in db.scalars(select(AgentOwner))}
    return _user_out(u, agents, owners)


@router.put("/users/{user_id}/password", dependencies=[Depends(require_admin)])
def reset_user_password(user_id: str, body: PasswordIn, db: Session = Depends(get_db)):
    from argon2 import PasswordHasher

    from ..models import User

    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(404, "User not found")
    if len(body.password) < 8:
        raise HTTPException(400, "Use at least 8 characters")
    u.password_hash = PasswordHasher().hash(body.password)  # also signs out their existing sessions
    db.commit()
    return {"ok": True}


@router.delete("/users/{user_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_user(user_id: str, db: Session = Depends(get_db)):
    from ..models import Event, User

    u = db.get(User, user_id)
    if u is None:
        raise HTTPException(404, "User not found")
    from ..services import push

    db.add(Event(action="user_deleted", details=u.email))
    push.delete_owner(db, f"user:{u.id}")
    db.delete(u)
    db.commit()
    return Response(status_code=204)


# ---------- email and Google sign-in (user portal) ----------
class EmailSettingsIn(BaseModel):
    host: str = ""
    port: int = 587
    username: str = ""
    password: str | None = None  # None = keep, "" = remove
    from_addr: str = ""
    from_name: str = ""
    security: Literal["ssl", "starttls", "none", "http"] = "starttls"


class EmailTestIn(BaseModel):
    to: str


class GoogleIn(BaseModel):
    client_id: str = ""
    client_secret: str | None = None  # None = keep


@router.get("/settings/email", dependencies=[Depends(require_admin)])
def get_email(db: Session = Depends(get_db)):
    from ..services import mailer

    return mailer.public_config(db)


@router.put("/settings/email", dependencies=[Depends(require_admin)])
def put_email(body: EmailSettingsIn, db: Session = Depends(get_db)):
    from ..services import mailer

    return mailer.save_config(db, body.model_dump())


@router.post("/settings/email/test", dependencies=[Depends(require_admin)])
async def test_email(body: EmailTestIn, db: Session = Depends(get_db)):
    from ..services import mailer

    try:
        await asyncio.to_thread(mailer.send, db, body.to.strip(), "Agent Manager: test email",
                                "Email works. Users can now reset forgotten passwords.")  # fmt: skip
    except mailer.MailError as e:
        raise HTTPException(400, str(e)) from None
    return {"ok": True}


@router.get("/settings/google", dependencies=[Depends(require_admin)])
def get_google(db: Session = Depends(get_db)):
    from ..services import google_auth, invites

    cfg = google_auth.get_config(db)
    base = invites.portal_url(db)
    return {"client_id": cfg["client_id"], "secret_masked": crypto.mask(cfg["client_secret"]) if cfg["client_secret"] else "",
            "redirect_uri": f"{base}/api/portal/google/callback" if base else "", "portal_url": base}  # fmt: skip


@router.put("/settings/google", dependencies=[Depends(require_admin)])
def put_google(body: GoogleIn, db: Session = Depends(get_db)):
    from ..services import google_auth

    google_auth.save_config(db, body.client_id, body.client_secret)
    return get_google(db)


# ---------- manager assistant ----------
class AssistantConfigIn(BaseModel):
    agent_id: str
    model: str = ""


class AssistantMessageIn(BaseModel):
    text: str


class ConfirmIn(BaseModel):
    approve: bool


def _assistant_call(fn, *args):
    from ..services import assistant

    try:
        return fn(*args)
    except assistant.AssistantError as e:
        raise HTTPException(e.status_code, str(e)) from None


@router.get("/assistant", dependencies=[Depends(require_admin)])
def assistant_view(db: Session = Depends(get_db)):
    from ..services import assistant

    return assistant.view(db)


@router.put("/assistant/config", dependencies=[Depends(require_admin)])
def assistant_config(body: AssistantConfigIn, db: Session = Depends(get_db)):
    from ..services import assistant

    return _assistant_call(assistant.save_config, db, body.agent_id, body.model)


@router.post("/assistant/message", dependencies=[Depends(require_admin)])
async def assistant_message(body: AssistantMessageIn, db: Session = Depends(get_db)):
    from ..services import assistant

    return await asyncio.to_thread(_assistant_call, assistant.send, db, AgentService(db, docker_service()), body.text)


@router.post("/assistant/actions/{action_id}", dependencies=[Depends(require_admin)])
async def assistant_confirm(action_id: str, body: ConfirmIn, db: Session = Depends(get_db)):
    from ..services import assistant

    return await asyncio.to_thread(_assistant_call, assistant.confirm, db, AgentService(db, docker_service()), action_id, body.approve)


@router.post("/assistant/reset", dependencies=[Depends(require_admin)])
def assistant_reset(db: Session = Depends(get_db)):
    from ..services import assistant

    assistant.reset(db)
    return assistant.view(db)


# ---------- invite links ----------
class InviteIn(BaseModel):
    label: str = ""
    max_agents: int = 1
    expires_days: float | None = None
    template_agent_id: str | None = None
    api_key: str = ""
    settings: dict = {}


class InvitePatch(BaseModel):
    label: str | None = None
    max_agents: int | None = None
    expires_days: float | None = None  # from now; 0 = never
    disabled: bool | None = None


class PortalUrlIn(BaseModel):
    url: str = ""


def _invite_call(fn, *args, **kw):
    from ..services import invites

    try:
        return fn(*args, **kw)
    except invites.InviteError as e:
        raise HTTPException(e.status_code, str(e)) from None
    except AgentError as e:
        raise HTTPException(e.status_code, str(e)) from None


@router.get("/invites", dependencies=[Depends(require_admin)])
def list_invites(db: Session = Depends(get_db)):
    from sqlalchemy import select

    from ..models import Invite
    from ..services import invites

    rows = db.scalars(select(Invite).order_by(Invite.created_at.desc())).all()
    return {"portal_url": invites.portal_url(db), "invites": [invites.out(db, i) for i in rows]}


@router.post("/invites", dependencies=[Depends(require_admin)])
def create_invite(body: InviteIn, db: Session = Depends(get_db)):
    from ..models import Event
    from ..services import invites

    inv = _invite_call(invites.create, db, label=body.label, max_agents=body.max_agents, expires_days=body.expires_days,
                       settings=body.settings, api_key=body.api_key, template_agent_id=body.template_agent_id)  # fmt: skip
    if (inv.settings or {}).get("python"):
        from ..services import sandbox

        sandbox.ensure_image_in_background()
    db.add(Event(action="invite_created", details=f"{inv.label or inv.id}: up to {inv.max_agents} agents"))
    db.commit()
    return invites.out(db, inv)


@router.patch("/invites/{invite_id}", dependencies=[Depends(require_admin)])
def update_invite(invite_id: str, body: InvitePatch, db: Session = Depends(get_db)):
    from datetime import datetime, timedelta, timezone

    from ..models import Invite
    from ..services import invites

    inv = db.get(Invite, invite_id)
    if inv is None:
        raise HTTPException(404, "Invite not found")
    if body.label is not None:
        inv.label = body.label.strip()[:100]
    if body.max_agents is not None:
        if not inv.used <= body.max_agents <= 1000:
            raise HTTPException(400, f"Between {max(inv.used, 1)} (already used) and 1000")
        inv.max_agents = body.max_agents
    if body.expires_days is not None:
        inv.expires_at = datetime.now(timezone.utc) + timedelta(days=body.expires_days) if body.expires_days else None
    if body.disabled is not None:
        inv.disabled = body.disabled
    db.commit()
    return invites.out(db, inv)


@router.delete("/invites/{invite_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_invite(invite_id: str, db: Session = Depends(get_db)):
    from ..models import Invite

    inv = db.get(Invite, invite_id)
    if inv is not None:
        db.delete(inv)
        db.commit()
    return Response(status_code=204)


@router.put("/invites/portal-url", dependencies=[Depends(require_admin)])
def put_portal_url(body: PortalUrlIn, db: Session = Depends(get_db)):
    from ..services import invites

    return {"portal_url": _invite_call(invites.set_portal_url, db, body.url)}


# ---------- usage ----------
class LimitsIn(BaseModel):
    default_limit: int = 0
    users: dict[str, int | None] = {}


@router.get("/usage", dependencies=[Depends(require_admin)])
def usage_report(db: Session = Depends(get_db)):
    from ..services import usage

    return usage.report(db)


@router.put("/usage/limits", dependencies=[Depends(require_admin)])
def put_limits(body: LimitsIn, db: Session = Depends(get_db)):
    from ..services import usage

    usage.save_limits(db, body.default_limit, body.users)
    return usage.report(db)


# ---------- voice messages ----------
class VoiceKeyIn(BaseModel):
    api_key: str = ""  # "" removes it


@router.get("/settings/voice", dependencies=[Depends(require_admin)])
def get_voice(db: Session = Depends(get_db)):
    from ..services import voice

    key = voice.get_key(db)
    return {"key_masked": crypto.mask(key) if key else "", "model": get_settings().transcribe_model}


@router.put("/settings/voice", dependencies=[Depends(require_admin)])
def put_voice(body: VoiceKeyIn, db: Session = Depends(get_db)):
    from ..services import voice

    key = body.api_key.strip()
    try:
        if key:
            voice.check_key(key)
        voice.save_key(db, key)
    except voice.VoiceError as e:
        raise HTTPException(e.status_code, str(e)) from None
    return get_voice(db)


def add_voice_routes(r: APIRouter, user_dep, agent_dep) -> None:
    """Shared by the admin app and the portal; the deps authorize the viewer and the agent."""
    from ..services import voice

    @r.get("/voice/status", dependencies=[Depends(user_dep)])
    def voice_status(db: Session = Depends(get_db)):
        return {"enabled": bool(voice.get_key(db))}

    @r.post("/agents/{agent_id}/chat/voice", dependencies=[Depends(agent_dep)])
    async def voice_message(agent_id: str, request: Request, db: Session = Depends(get_db)):
        data = await _read_body(request, get_settings().voice_max_mb)
        try:
            return await asyncio.to_thread(voice.voice_message, db, agent_id, data, request.headers.get("content-type", ""))
        except voice.VoiceError as e:
            raise HTTPException(e.status_code, str(e)) from None


def _admin_agent(agent_id: str, _: str = Depends(require_admin), db: Session = Depends(get_db)) -> None:
    _call(AgentService(db, docker_service()).get, agent_id)


# No voice messages, push or chat in the admin app: the admin has no access to
# the agents' conversations (only the user portal does).


# ---------- website publishing (Netlify) ----------
class NetlifyIn(BaseModel):
    token: str | None = None  # None = keep, "" = remove
    prefix: str | None = None


@router.get("/settings/netlify", dependencies=[Depends(require_admin)])
def get_netlify(db: Session = Depends(get_db)):
    from ..services import netlify

    cfg = netlify.get_config(db)
    return {"token_masked": crypto.mask(cfg["token"]) if cfg["token"] else "", "prefix": cfg["prefix"]}


@router.put("/settings/netlify", dependencies=[Depends(require_admin)])
def put_netlify(body: NetlifyIn, db: Session = Depends(get_db)):
    from ..services import netlify

    try:
        account = netlify.check_token(body.token.strip()) if body.token and body.token.strip() else None
        netlify.save_config(db, token=body.token, prefix=body.prefix)
    except netlify.NetlifyError as e:
        raise HTTPException(e.status_code if e.status_code < 500 else 400, str(e)) from None
    return {**get_netlify(db), "account": account}


@router.get("/agents/{agent_id}/site", dependencies=[Depends(require_admin)])
def site_status(agent_id: str, svc: AgentService = Depends(service)):
    return _call(svc.site_status, agent_id)


class SelfPublishIn(BaseModel):
    enabled: bool


@router.post("/agents/{agent_id}/site/self-publish", response_model=AgentOut, dependencies=[Depends(require_admin)])
def self_publish(agent_id: str, body: SelfPublishIn, svc: AgentService = Depends(service)):
    return AgentOut.of(_call(svc.set_self_publish, agent_id, body.enabled))


class EnabledIn(BaseModel):
    enabled: bool


@router.post("/agents/{agent_id}/tools/python", response_model=AgentOut, dependencies=[Depends(require_admin)])
async def set_python(agent_id: str, body: EnabledIn, db: Session = Depends(get_db)):
    """Python (run_python in a sandbox) for this agent. Restarts it."""
    from ..services import sandbox

    if body.enabled:
        sandbox.ensure_image_in_background()  # ready for the first run
    svc = AgentService(db, docker_service())
    agent = await asyncio.to_thread(_call, svc.set_tools, agent_id, python=body.enabled)
    await chat_hub().drop_agent(agent_id)
    return AgentOut.of(agent)


@router.get("/sandbox/status", dependencies=[Depends(require_admin)])
def sandbox_status():
    from ..services import sandbox

    return sandbox.status()


@router.post("/agents/{agent_id}/site/unpublish", dependencies=[Depends(require_admin)])
def unpublish_site(agent_id: str, svc: AgentService = Depends(service)):
    return _call(svc.unpublish_site, agent_id)


# ---------- PicoClaw versions ----------
@router.get("/picoclaw/versions", dependencies=[Depends(require_admin)])
def picoclaw_versions():
    s = get_settings()
    return {"default_image": s.picoclaw_image, "latest": releases.latest_release()}


# ---------- web chat ----------
_hub = None


def chat_hub():
    global _hub
    if _hub is None:
        from ..services.chat import ChatHub

        def resolve(agent_id: str):
            db = session_factory()()
            try:
                return AgentService(db, docker_service()).chat_endpoint(agent_id)
            finally:
                db.close()

        from ..services import usage

        _hub = ChatHub(resolve, docker_service, on_answer=notify_answer, allow_send=usage.quota_left)
    return _hub


SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
PORTAL_SESSION_RE = re.compile(r"^u[0-9a-f]{8}-")


def scheduled_sessions_once() -> dict:
    db = session_factory()()
    try:
        return AgentService(db, docker_service()).scheduled_chat_sessions()
    finally:
        db.close()


async def scheduled_listener_loop(portal: bool, interval: int = 60) -> None:
    """Keep conversations with scheduled messages connected, so a reminder is
    saved and notified even when no chat page is open. The admin app serves
    the admin's conversations, the portal its users' (each app knows whether
    its own pages are being looked at)."""
    import logging

    owns = (lambda sid: bool(PORTAL_SESSION_RE.match(sid))) if portal else (lambda sid: not PORTAL_SESSION_RE.match(sid))
    while True:
        try:
            wanted = await asyncio.to_thread(scheduled_sessions_once)
            await chat_hub().keep_listening(wanted, owns)
        except Exception:  # noqa: BLE001
            logging.getLogger(__name__).exception("scheduled-message listener failed")
        await asyncio.sleep(interval)


def _plain(text: str, limit: int = 180) -> str:
    """A notification line from markdown: no code blocks, links or markup."""
    text = re.sub(r"```.*?(```|$)", " [code] ", text, flags=re.S)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[*_`#>|~]+", "", text)
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def notify_answer(agent_id: str, session_id: str, text: str) -> None:
    """The agent answered while nobody was looking: notify the conversation's
    owner (a portal user for their u<id>- sessions, else the admin)."""
    from sqlalchemy import select

    from ..models import Agent, User, UserStatus
    from ..services import push

    s = get_settings()
    db = session_factory()()
    try:
        agent = db.get(Agent, agent_id)
        if agent is None:
            return
        m = re.match(r"^u([0-9a-f]{8})-", session_id)
        if m:
            from ..models import AgentOwner

            o = db.get(AgentOwner, agent_id)
            user = db.get(User, o.user_id) if o else None
            if user is None or not user.id.startswith(m.group(1)) or user.status != UserStatus.APPROVED:
                return
            owner, url = f"user:{user.id}", f"{s.portal_base_path}/?agent={agent_id}&session={session_id}"
        else:
            owner, url = "admin", f"{s.base_path}/agents/{agent_id}?session={session_id}"
        push.send(db, owner, {"title": agent.name, "body": _plain(text) or "New message", "url": url, "tag": f"{agent_id}:{session_id}"})
    finally:
        db.close()


# ---------- push notifications (both apps; owner_dep says whose devices) ----------
class PushSubIn(BaseModel):
    endpoint: str
    keys: dict[str, str] = {}


class EndpointIn(BaseModel):
    endpoint: str = ""


def add_push_routes(r: APIRouter, owner_dep) -> None:
    from ..services import push

    @r.get("/push/key")
    def push_key(owner: str = Depends(owner_dep), db: Session = Depends(get_db)):
        return {"public_key": push.public_key(db)}

    @r.post("/push/subscribe", status_code=204)
    def push_subscribe(body: PushSubIn, owner: str = Depends(owner_dep), db: Session = Depends(get_db)):
        try:
            push.subscribe(db, owner, body.model_dump())
        except push.PushError as e:
            raise HTTPException(400, str(e)) from None
        return Response(status_code=204)

    @r.post("/push/unsubscribe", status_code=204)
    def push_unsubscribe(body: EndpointIn, owner: str = Depends(owner_dep), db: Session = Depends(get_db)):
        push.unsubscribe(db, owner, body.endpoint)
        return Response(status_code=204)

    @r.post("/push/status")
    def push_status(body: EndpointIn, owner: str = Depends(owner_dep), db: Session = Depends(get_db)):
        return {"subscribed": push.has_subscription(db, owner, body.endpoint)}

    @r.post("/push/test")
    def push_test(owner: str = Depends(owner_dep), db: Session = Depends(get_db)):
        sent = push.send(db, owner, {"title": "Notifications are on", "body": "You'll get a notification when your agent answers.",
                                     "url": "", "tag": "test"})  # fmt: skip
        if not sent:
            raise HTTPException(502, "The push service didn't accept the notification. Try turning notifications off and on again.")
        return {"sent": sent}


def _admin_owner(_: str = Depends(require_admin)) -> str:
    return "admin"





class SessionRenameIn(BaseModel):
    title: str = ""


async def rename_chat_session(agent_id: str, session_id: str, title: str) -> None:
    from ..services import chat

    await asyncio.to_thread(chat.rename_session, agent_id, session_id, title[:200])


async def delete_chat_session(agent_id: str, session_id: str) -> None:
    from ..services import chat

    await asyncio.to_thread(chat.delete_session, agent_id, session_id)
    await chat_hub().drop_session(agent_id, session_id)


class IntroIn(BaseModel):
    welcome: str = ""
    starters: list[str] = []


@router.get("/agents/{agent_id}/chat/intro", dependencies=[Depends(require_admin)])
def chat_intro(agent_id: str, svc: AgentService = Depends(service)):
    from ..services import chat

    _call(svc.get, agent_id)
    return chat.get_intro(agent_id)


@router.put("/agents/{agent_id}/chat/intro", dependencies=[Depends(require_admin)])
def put_chat_intro(agent_id: str, body: IntroIn, svc: AgentService = Depends(service)):
    from ..services import chat

    _call(svc.get, agent_id)
    return chat.save_intro(agent_id, body.welcome, body.starters)


@router.post("/agents/{agent_id}/chat/enable", response_model=AgentOut, dependencies=[Depends(require_admin)])
async def enable_chat(agent_id: str, db: Session = Depends(get_db)):
    svc = AgentService(db, docker_service())
    agent = await asyncio.to_thread(_call, svc.enable_chat, agent_id)
    await chat_hub().drop_agent(agent_id)
    return AgentOut.of(agent)


async def _read_body(request: Request, limit_mb: int) -> bytes:
    limit = limit_mb * 1024 * 1024
    chunks, total = [], 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > limit:
            raise HTTPException(413, f"File too large (max {limit_mb} MB)")
        chunks.append(chunk)
    return b"".join(chunks)


INLINE_TYPES = ("image/png", "image/jpeg", "image/gif", "image/webp")
# Voice recordings play in the chat (audio can't run script).
AUDIO_EXT = {"webm": "audio/webm", "ogg": "audio/ogg", "m4a": "audio/mp4", "mp3": "audio/mpeg", "wav": "audio/wav"}


def _file_headers(name: str, inline: bool) -> tuple[str, dict]:
    """Only images are shown inline; everything else downloads (never render
    HTML/SVG an agent produced on our origin)."""
    import mimetypes
    from urllib.parse import quote

    ext = name.rsplit(".", 1)[-1].lower()
    ctype = AUDIO_EXT.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    show = inline and (ctype in INLINE_TYPES or ctype in AUDIO_EXT.values())
    return (ctype if show else "application/octet-stream"), {
        "Content-Disposition": f"{'inline' if show else 'attachment'}; filename*=UTF-8''{quote(name)}",
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
    }


def workspace_file_response(svc: AgentService, agent_id: str, path: str, inline: bool) -> Response:
    name, data = _call(svc.read_workspace_file, agent_id, path)
    media_type, headers = _file_headers(name, inline)
    return Response(data, media_type=media_type, headers=headers)


def chat_file_response(agent_id: str, stored: str, inline: bool) -> FileResponse:
    import os

    from ..services.chat import chat_files_dir

    if not re.match(r"^[0-9a-f]{12}-[A-Za-z0-9._ -]{1,120}$", stored):
        raise HTTPException(404, "Not found")
    path = os.path.join(chat_files_dir(agent_id), stored)
    if not os.path.isfile(path):
        raise HTTPException(404, "File no longer available")
    media_type, headers = _file_headers(stored[13:], inline)
    return FileResponse(path, media_type=media_type, headers=headers)


async def run_chat_socket(ws: WebSocket, agent_id: str, session_id: str) -> None:
    await ws.accept()
    hub = chat_hub()
    s = await hub.join(agent_id, session_id, ws)
    try:
        while True:
            raw = await ws.receive_text()
            await hub.from_browser(s, raw, ws)
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        hub.leave(s, ws)


@router.get("/events", response_model=list[EventOut], dependencies=[Depends(require_admin)])
def events(agent_id: str | None = None, limit: int = 100, svc: AgentService = Depends(service)):
    return [EventOut.of(e) for e in svc.events(agent_id, min(limit, 500))]


@router.websocket("/agents/{agent_id}/logs/stream")
async def stream_logs(ws: WebSocket, agent_id: str):
    if not ws_admin(ws):
        await ws.close(code=4401)
        return
    db = session_factory()()
    try:
        agent = AgentService(db, docker_service()).get(agent_id)
        cid = agent.container_id
    except AgentError:
        cid = None
    finally:
        db.close()
    if not cid:
        await ws.close(code=4404)
        return
    await ws.accept()

    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=2000)

    def emit(text: str) -> None:
        def put():
            if not queue.full():
                queue.put_nowait(text)

        loop.call_soon_threadsafe(put)

    d = docker_service()
    follower = LogFollower(lambda tail, since: d.stream_logs(cid, tail=tail, since=since), emit)
    follow_until_stopped(follower)

    async def drain_client():
        # Returns when the browser disconnects.
        while True:
            msg = await ws.receive()
            if msg["type"] == "websocket.disconnect":
                return

    client_gone = asyncio.create_task(drain_client())
    try:
        while not client_gone.done():
            getter = asyncio.create_task(queue.get())
            done, _ = await asyncio.wait({getter, client_gone}, timeout=25, return_when=asyncio.FIRST_COMPLETED)
            if getter in done:
                await ws.send_text(getter.result())
            else:
                getter.cancel()
                if not client_gone.done():
                    # Keepalive so idle proxies (tailscale serve, etc.) keep the socket open.
                    await ws.send_text("")
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        follower.stop()
        client_gone.cancel()
        try:
            await ws.close()
        except RuntimeError:
            pass
