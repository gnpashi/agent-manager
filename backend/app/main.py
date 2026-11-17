import asyncio
import json
from datetime import datetime, timedelta, timezone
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
    # First, agents set up by an older version get the current config and
    # time zone (a few seconds each), before the reconciler looks at them.
    await asyncio.to_thread(_bring_agents_up_to_date)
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


def _backup_once() -> None:
    from .services import backup, notifier

    db = session_factory()()
    try:
        meta = backup.create_backup(db, docker_service(), reason="scheduled")
        backup.prune(get_settings().backup_keep)
        if meta.get("warnings"):
            notifier.notify(db, "⚠️ Nightly backup finished with warnings:\n" + "\n".join(meta["warnings"]))
    except Exception as e:  # noqa: BLE001
        log.exception("scheduled backup failed")
        notifier.notify(db, f"⚠️ Nightly backup failed: {e}")
    finally:
        db.close()


def _seconds_until(hour_utc: int) -> float:
    now = datetime.now(timezone.utc)
    nxt = now.replace(hour=hour_utc, minute=0, second=0, microsecond=0)
    if nxt <= now:
        nxt += timedelta(days=1)
    return (nxt - now).total_seconds()


async def _backup_loop() -> None:
    while True:
        await asyncio.sleep(_seconds_until(get_settings().backup_hour_utc))
        await asyncio.to_thread(_backup_once)


def _balances_once() -> None:
    db = session_factory()()
    try:
        AgentService(db, docker_service()).refresh_all_balances()
    finally:
        db.close()


async def _balance_loop(interval: int) -> None:
    await asyncio.sleep(10)  # let the app settle after start
    while True:
        try:
            await asyncio.to_thread(_balances_once)
        except Exception:  # noqa: BLE001
            log.exception("balance refresh failed")
        await asyncio.sleep(interval)


def _bring_agents_up_to_date() -> None:
    db = session_factory()()
    try:
        changed = AgentService(db, docker_service()).bring_up_to_date()
        if changed:
            log.info("brought up to date (config, time zone): %s", ", ".join(changed))
        # Agents with Python need the sandbox image (built once, in the background).
        from .services import sandbox
        from .services.agent_service import has_tool

        if any(has_tool(a, "python") for a in AgentService(db, docker_service()).all()):
            sandbox.ensure_image_in_background()
    except Exception:  # noqa: BLE001
        log.exception("applying the agents' time zone failed")
    finally:
        db.close()


def _join_chat_network() -> None:
    try:
        docker_service().ensure_chat_network()
    except Exception as e:  # noqa: BLE001 - Docker may be briefly unavailable; chat retries on use
        log.warning("could not join the chat network at startup: %s", e)


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    if os.environ.get("AGENT_MANAGER_DISABLE_RECONCILER") != "1":
        await asyncio.to_thread(_join_chat_network)
    tasks = []
    if os.environ.get("AGENT_MANAGER_DISABLE_RECONCILER") != "1":
        tasks.append(asyncio.create_task(_reconcile_loop(get_settings().reconcile_interval)))
        if get_settings().backups_enabled:
            tasks.append(asyncio.create_task(_backup_loop()))
        tasks.append(asyncio.create_task(_balance_loop(get_settings().balance_interval)))
        from .api.routes import scheduled_listener_loop

        tasks.append(asyncio.create_task(scheduled_listener_loop(portal=False)))
    yield
    for t in tasks:
        t.cancel()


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
    from .api.mcp import router as mcp_router

    app.include_router(mcp_router)  # agents' tools; admin app only, never the public portal

    # Docker unreachable (daemon down, socket proxy stopped): say so instead of
    # a bare "Internal Server Error".
    from docker.errors import DockerException
    from fastapi.responses import JSONResponse
    from requests.exceptions import ConnectionError as RequestsConnectionError

    async def _docker_down(request, exc):
        log.error("Docker unreachable: %s", exc)
        return JSONResponse(
            status_code=503,
            content={"detail": "The server can't reach Docker right now. Check that Docker and the docker-proxy container are running."},
        )

    app.add_exception_handler(DockerException, _docker_down)
    app.add_exception_handler(RequestsConnectionError, _docker_down)

    @app.get("/healthz")
    def healthz():
        return {"ok": True}

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        # Install as an app (phone home screen). Paths are relative to this file,
        # so the app works under any base path.
        from fastapi.responses import JSONResponse

        icons = [
            {"src": "icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "icons/icon-512.png", "sizes": "512x512", "type": "image/png"},
            {"src": "icons/maskable-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
        ]
        return JSONResponse(
            {"name": "Agent Manager", "short_name": "Agents", "start_url": "./", "scope": "./", "display": "standalone",
             "background_color": "#3b5bdb", "theme_color": "#3b5bdb", "icons": icons},
            media_type="application/manifest+json",
        )

    dist = os.path.abspath(s.frontend_dist)
    if os.path.isdir(dist):
        app.mount("/assets", StaticFiles(directory=os.path.join(dist, "assets")), name="assets")

        # Tell the SPA where it lives: <base> makes the relative asset URLs
        # resolve correctly on deep links, __BASE__ prefixes API/router paths.
        inject = f'<base href="{s.base_path}/" /><script>window.__BASE__ = {json.dumps(s.base_path)};</script>'

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            if path == "api" or path.startswith("api/"):
                # Unknown API routes are real 404s, never the HTML shell.
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")
            f = os.path.join(dist, path)
            if path and os.path.isfile(f) and os.path.commonpath([dist, os.path.abspath(f)]) == dist:
                return FileResponse(f)
            # Read per request (it's tiny) so a rebuilt frontend never points at deleted assets.
            with open(os.path.join(dist, "index.html")) as fh:
                html = fh.read().replace("<head>", "<head>" + inject, 1)
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    return PrefixMiddleware(app, s.base_path) if s.base_path else app


app = create_app()
