import asyncio

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, Response, WebSocket
from fastapi.responses import JSONResponse
from sqlalchemy.orm import Session
from starlette.websockets import WebSocketDisconnect

from ..auth import require_admin, verify_login, ws_admin
from ..db import get_db, session_factory
from ..schemas import AgentCreate, AgentOut, AgentUpdate, EventOut, LoginIn
from ..services.agent_service import AgentError, AgentService
from ..services.docker_service import DockerService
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


def _provision_bg(agent_id: str) -> None:
    db = session_factory()()
    try:
        AgentService(db, docker_service()).provision(agent_id)
    finally:
        db.close()


@router.post("/agents", response_model=AgentOut, status_code=202, dependencies=[Depends(require_admin)])
def create_agent(body: AgentCreate, bg: BackgroundTasks, svc: AgentService = Depends(service)):
    agent = _call(svc.create, **body.model_dump())
    bg.add_task(_provision_bg, agent.id)
    return AgentOut.of(agent)


@router.get("/agents/{agent_id}", response_model=AgentOut, dependencies=[Depends(require_admin)])
def get_agent(agent_id: str, svc: AgentService = Depends(service)):
    return AgentOut.of(_call(svc.get, agent_id))


@router.patch("/agents/{agent_id}", response_model=AgentOut, dependencies=[Depends(require_admin)])
def update_agent(agent_id: str, body: AgentUpdate, svc: AgentService = Depends(service)):
    return AgentOut.of(_call(svc.update, agent_id, body.model_dump()))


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
