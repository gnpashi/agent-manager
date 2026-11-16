"""The public user portal app: `uvicorn app.portal_main:app --port 8001`.

Contains only the portal router (sign-up, login, chat with the user's own
agent) and the frontend, which shows the user UI when window.__PORTAL__ is set.
None of the admin API is mounted here, so exposing this port to the internet
(e.g. with a Cloudflare Tunnel) does not expose agent management.
"""

import asyncio
import hashlib
import json
import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from .api.portal import router
from .db import init_engine
from .main import PrefixMiddleware, _join_chat_network, log
from .settings import get_settings


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_engine()
    # The admin app runs the reconciler, backups and balance checks; the portal
    # only needs to reach the agents' chat endpoints.
    task = None
    if os.environ.get("AGENT_MANAGER_DISABLE_RECONCILER") != "1":
        await asyncio.to_thread(_join_chat_network)
        from .api.routes import scheduled_listener_loop

        # Users' reminders are delivered while their chat is closed.
        task = asyncio.create_task(scheduled_listener_loop(portal=True))
    yield
    if task:
        task.cancel()


def create_portal_app():
    s = get_settings()
    app = FastAPI(title="Agent Portal", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # Separate cookie and key from the admin session.
    portal_secret = hashlib.sha256(f"portal:{s.session_secret}".encode()).hexdigest()
    app.add_middleware(
        SessionMiddleware,
        secret_key=portal_secret,
        session_cookie="am_portal",
        max_age=60 * 60 * 24 * 30,
        same_site="lax",
        https_only=s.secure_cookies,
    )
    app.include_router(router)

    from docker.errors import DockerException
    from fastapi.responses import JSONResponse
    from requests.exceptions import ConnectionError as RequestsConnectionError

    async def _docker_down(request, exc):
        log.error("Docker unreachable: %s", exc)
        return JSONResponse(status_code=503, content={"detail": "The service is temporarily unavailable. Try again shortly."})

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
            {"name": s.portal_title, "short_name": s.portal_title[:12], "start_url": "./", "scope": "./", "display": "standalone",
             "background_color": "#3b5bdb", "theme_color": "#3b5bdb", "icons": icons},
            media_type="application/manifest+json",
        )

    dist = os.path.abspath(s.frontend_dist)
    if os.path.isdir(dist):
        app.mount("/assets", StaticFiles(directory=os.path.join(dist, "assets")), name="assets")
        inject = (
            f'<base href="{s.portal_base_path}/" /><script>window.__BASE__ = {json.dumps(s.portal_base_path)};'
            f"window.__PORTAL__ = true;</script>"
        )

        @app.get("/{path:path}", include_in_schema=False)
        def spa(path: str):
            if path == "api" or path.startswith("api/"):
                # Unknown API routes are real 404s, never the HTML shell.
                from fastapi import HTTPException

                raise HTTPException(404, "Not found")
            f = os.path.join(dist, path)
            if path and os.path.isfile(f) and os.path.commonpath([dist, os.path.abspath(f)]) == dist:
                return FileResponse(f)
            with open(os.path.join(dist, "index.html")) as fh:
                html = fh.read().replace("<head>", "<head>" + inject, 1).replace(
                    "<title>Agent Manager</title>", f"<title>{s.portal_title}</title>"
                )
            return HTMLResponse(html, headers={"Cache-Control": "no-cache"})

    return PrefixMiddleware(app, s.portal_base_path) if s.portal_base_path else app


app = create_portal_app()
