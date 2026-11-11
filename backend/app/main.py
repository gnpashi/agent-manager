import asyncio
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .api.routes import docker_service, router
from .db import init_engine, session_factory
from .services.agent_service import AgentService
from .settings import get_settings

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("agent-manager")


async def _reconcile_loop(interval: int) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await asyncio.to_thread(_reconcile_once)
        except Exception:  # noqa: BLE001
            log.exception("reconcile failed")


def _reconcile_once() -> dict:
    db = session_factory()()
    try:
        return AgentService(db, docker_service()).reconcile()
    finally:
        db.close()


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    task = None
    if os.environ.get("AGENT_MANAGER_DISABLE_RECONCILER") != "1":
        task = asyncio.create_task(_reconcile_loop(get_settings().reconcile_interval))
    yield
    if task:
        task.cancel()


def create_app() -> FastAPI:
    s = get_settings()
    app = FastAPI(title="Agent Manager", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.add_middleware(
        SessionMiddleware,
        secret_key=s.session_secret,
        session_cookie="am_session",
        max_age=s.session_max_age,
        same_site="strict",
        https_only=s.secure_cookies,
    )
    app.include_router(router)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    dist = os.path.abspath(s.frontend_dist)
    if os.path.isdir(dist):
        app.mount("/assets", StaticFiles(directory=os.path.join(dist, "assets")), name="assets")

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            f = os.path.join(dist, path)
            if path and os.path.isfile(f) and os.path.commonpath([dist, os.path.abspath(f)]) == dist:
                return FileResponse(f)
            return FileResponse(os.path.join(dist, "index.html"))

    return app


app = create_app()
