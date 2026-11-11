import asyncio
import json
import logging
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse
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


class PrefixMiddleware:
    """Serve the app under BASE_PATH (e.g. /manager).

    Requests under the prefix get root_path set, so routes stay prefix-free. Requests without it are served as-is too, which keeps the
    app working behind proxies that strip the prefix themselves
    (e.g. `tailscale serve --set-path /manager`).
    """

    def __init__(self, app, base: str):
        self.app, self.base = app, base

    async def __call__(self, scope, receive, send):
        if self.base and scope["type"] in ("http", "websocket"):
            path = scope["path"]
            if path == self.base and scope["type"] == "http":
                return await RedirectResponse(self.base + "/", status_code=308)(scope, receive, send)
            if path.startswith(self.base + "/"):
                # ASGI: `path` keeps the full path; Starlette strips root_path for routing.
                scope = dict(scope, root_path=scope.get("root_path", "") + self.base)
        return await self.app(scope, receive, send)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    task = None
    if os.environ.get("AGENT_MANAGER_DISABLE_RECONCILER") != "1":
        task = asyncio.create_task(_reconcile_loop(get_settings().reconcile_interval))
    yield
    if task:
        task.cancel()


def create_app():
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

        with open(os.path.join(dist, "index.html")) as fh:
            index_html = fh.read()
        # Tell the SPA where it lives: <base> makes the relative asset URLs
        # resolve correctly on deep links, __BASE__ prefixes API/router paths.
        inject = f'<base href="{s.base_path}/" /><script>window.__BASE__ = {json.dumps(s.base_path)};</script>'
        index_html = index_html.replace("<head>", "<head>" + inject, 1)

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            f = os.path.join(dist, path)
            if path and os.path.isfile(f) and os.path.commonpath([dist, os.path.abspath(f)]) == dist:
                return FileResponse(f)
            return HTMLResponse(index_html, headers={"Cache-Control": "no-cache"})

    return PrefixMiddleware(app, s.base_path) if s.base_path else app


app = create_app()
