import asyncio
import re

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
        copy_persona=body.copy_persona,
        copy_memory=body.copy_memory,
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


@router.get("/agents/{agent_id}/persona", dependencies=[Depends(require_admin)])
def get_persona(agent_id: str, svc: AgentService = Depends(service)):
    return _call(svc.read_persona, agent_id)


@router.put("/agents/{agent_id}/persona/{name:path}", dependencies=[Depends(require_admin)])
def put_persona(agent_id: str, name: str, body: PersonaIn, svc: AgentService = Depends(service)):
    _call(svc.write_persona, agent_id, name, body.content)
    return {"ok": True}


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


@router.get("/agents/{agent_id}/export", dependencies=[Depends(require_admin)])
def export_agent(agent_id: str, svc: AgentService = Depends(service)):
    name, data = _call(svc.export, agent_id)
    return Response(
        data,
        media_type="application/x-tar",
        headers={"Content-Disposition": f'attachment; filename="{name}-data.tar"'},
    )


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


@router.post("/agents/{agent_id}/site/publish", dependencies=[Depends(require_admin)])
def publish_site(agent_id: str, svc: AgentService = Depends(service)):
    return _call(svc.publish_site, agent_id)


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

        _hub = ChatHub(resolve, docker_service)
    return _hub


SESSION_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


@router.get("/agents/{agent_id}/chat/sessions", dependencies=[Depends(require_admin)])
def chat_sessions(agent_id: str, svc: AgentService = Depends(service)):
    from ..services import chat

    _call(svc.get, agent_id)
    return chat.sessions(agent_id)


@router.get("/agents/{agent_id}/chat/history", dependencies=[Depends(require_admin)])
def chat_history(agent_id: str, session_id: str, svc: AgentService = Depends(service)):
    from ..services import chat

    _call(svc.get, agent_id)
    if not SESSION_RE.match(session_id):
        raise HTTPException(400, "Invalid session id")
    return chat.history(agent_id, session_id)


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


@router.post("/agents/{agent_id}/files/upload", dependencies=[Depends(require_admin)])
async def upload_file(agent_id: str, request: Request, filename: str, folder: str = "uploads", db: Session = Depends(get_db)):
    if not re.match(r"^[A-Za-z0-9_-]{1,40}$", folder):
        raise HTTPException(400, "Invalid folder")
    data = await _read_body(request, get_settings().chat_upload_max_mb)
    svc = AgentService(db, docker_service())
    return await asyncio.to_thread(_call, svc.upload_file, agent_id, filename, data, folder)


@router.get("/agents/{agent_id}/files", dependencies=[Depends(require_admin)])
def list_files(agent_id: str, svc: AgentService = Depends(service)):
    return _call(svc.list_files, agent_id)


@router.get("/agents/{agent_id}/files/download", dependencies=[Depends(require_admin)])
def download_file(agent_id: str, path: str, inline: bool = False, svc: AgentService = Depends(service)):
    import mimetypes
    from urllib.parse import quote

    name, data = _call(svc.read_workspace_file, agent_id, path)
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    # Only images are shown inline; everything else downloads (never render HTML/SVG from the agent).
    show = inline and ctype in ("image/png", "image/jpeg", "image/gif", "image/webp")
    disp = "inline" if show else "attachment"
    return Response(
        data,
        media_type=ctype if show else "application/octet-stream",
        headers={
            "Content-Disposition": f"{disp}; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.delete("/agents/{agent_id}/files", status_code=204, dependencies=[Depends(require_admin)])
def delete_file(agent_id: str, path: str, svc: AgentService = Depends(service)):
    _call(svc.delete_file, agent_id, path)
    return Response(status_code=204)


@router.get("/agents/{agent_id}/chat/files/{stored}", dependencies=[Depends(require_admin)])
def chat_file(agent_id: str, stored: str, inline: bool = False, svc: AgentService = Depends(service)):
    import mimetypes
    import os
    from urllib.parse import quote

    from ..services.chat import chat_files_dir

    _call(svc.get, agent_id)
    if not re.match(r"^[0-9a-f]{12}-[A-Za-z0-9._ -]{1,120}$", stored):
        raise HTTPException(404, "Not found")
    path = os.path.join(chat_files_dir(agent_id), stored)
    if not os.path.isfile(path):
        raise HTTPException(404, "File no longer available")
    name = stored[13:]
    ctype = mimetypes.guess_type(name)[0] or "application/octet-stream"
    show = inline and ctype in ("image/png", "image/jpeg", "image/gif", "image/webp")
    return FileResponse(
        path,
        media_type=ctype if show else "application/octet-stream",
        headers={
            "Content-Disposition": f"{'inline' if show else 'attachment'}; filename*=UTF-8''{quote(name)}",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@router.websocket("/agents/{agent_id}/chat/ws")
async def chat_ws(ws: WebSocket, agent_id: str, session_id: str = "web"):
    if not ws_admin(ws):
        await ws.close(code=4401)
        return
    if not SESSION_RE.match(session_id):
        await ws.close(code=4400)
        return
    await ws.accept()
    hub = chat_hub()
    s = await hub.join(agent_id, session_id, ws)
    try:
        while True:
            raw = await ws.receive_text()
            await hub.from_browser(s, raw)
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
