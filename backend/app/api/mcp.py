"""MCP server for the agents: tools that need the manager (publishing the
agent's own website; running Python in a sandbox). Each agent sees only the
tools turned on for it.

PicoClaw connects with the official MCP Go SDK over Streamable HTTP in
request/response mode ("type": "http"): every JSON-RPC message is a POST and we
answer with application/json. The server is stateless (no Mcp-Session-Id), so
it survives manager restarts without breaking agents' sessions.

Each agent has its own bearer token (secret "mcp_token"); a token only ever
acts on its own agent. This route lives in the admin app only (not the public
portal) and is reached by the agents over the internal chat network at
http://agent-manager:8000/internal/mcp.
"""

import asyncio
import hmac
import json
import logging
import time
from collections import defaultdict, deque
from datetime import datetime, timezone

from fastapi import APIRouter, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import select

from .. import crypto
from ..db import session_factory
from ..models import Agent, AppSetting, Event

log = logging.getLogger(__name__)
router = APIRouter()

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
INIT_KEY = "mcp_init:"  # AppSetting key prefix: last MCP initialize per agent

TOOLS = [
    {
        "name": "publish_website",
        "description": (
            "Publish the website in your site/ folder to the internet (Netlify) and return its public address. "
            "Each call replaces the live site with what is in site/ now. site/index.html must exist. "
            "Use it when the user asks you to publish or update the website."
        ),
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "website_status",
        "description": "Tell whether your website is published, its public address, and when it was last published.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
    {
        "name": "run_python",
        "description": (
            "Run Python 3 code and get its output. The current directory is your workspace (the same files you see: "
            "uploads/, site/, your notes...), so the code can read the user's files and write new ones (charts, "
            "spreadsheets, documents, converted files). Installed: numpy, pandas, matplotlib, openpyxl, xlsxwriter, "
            "pypdf, python-docx, python-pptx, pillow, requests, beautifulsoup4, reportlab, python-bidi (for Hebrew text "
            "in images and PDFs: get_display). Print what you need to see. Each run starts fresh (no variables are kept "
            "between runs; save to files instead). It runs in a separate sandbox: no access to your settings or keys, "
            "and nothing can be installed. To give the user a file you made, send it with send_file."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {"type": "string", "description": "The Python code to run."},
                "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 300, "description": "Time limit (default 60)."},
            },
            "required": ["code"],
            "additionalProperties": False,
        },
    },
]
TOOL_FEATURE = {"publish_website": "publish", "website_status": "publish", "run_python": "python"}

# Publish rate limit per agent: protects Netlify limits from a looping agent.
_publishes: dict[str, deque] = defaultdict(deque)
PUBLISH_MIN_INTERVAL = 20  # seconds
PUBLISH_PER_DAY = 50


def _agent_for_token(token: str) -> str | None:
    if not token:
        return None
    db = session_factory()()
    try:
        for a in db.scalars(select(Agent)):
            for s in a.secrets:
                if s.kind == "mcp_token" and hmac.compare_digest(crypto.decrypt(s.value_encrypted), token):
                    return a.id
        return None
    finally:
        db.close()


def _record_init(agent_id: str) -> None:
    db = session_factory()()
    try:
        key = INIT_KEY + agent_id
        now = datetime.now(timezone.utc).isoformat()
        row = db.get(AppSetting, key)
        if row:
            row.value = now
        else:
            db.add(AppSetting(key=key, value=now))
        db.commit()
    finally:
        db.close()


def last_init(db, agent_id: str) -> datetime | None:
    row = db.get(AppSetting, INIT_KEY + agent_id)
    if not row or not row.value:
        return None
    try:
        return datetime.fromisoformat(row.value)
    except ValueError:
        return None


def _text(text: str, error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "isError": error}


def _tools_for(agent_id: str) -> list[dict]:
    from ..services.agent_service import has_tool

    db = session_factory()()
    try:
        agent = db.get(Agent, agent_id)
        return [t for t in TOOLS if agent is not None and has_tool(agent, TOOL_FEATURE[t["name"]])]
    finally:
        db.close()


def _run_python(agent_id: str, args: dict) -> dict:
    from ..services import sandbox
    from ..settings import get_settings

    code = args.get("code")
    if not isinstance(code, str) or not code.strip():
        return _text("Pass the Python code in `code`.", True)
    timeout = args.get("timeout_seconds") or get_settings().sandbox_timeout
    db = session_factory()()
    try:
        agent = db.get(Agent, agent_id)
        volume = agent.volume_name if agent else ""
    finally:
        db.close()
    try:
        result = sandbox.run(agent_id, volume, code, timeout)
    except sandbox.SandboxError as e:
        return _text(str(e), True)
    return _text(sandbox.describe(result, timeout), result["exit_code"] != 0)


def _call_tool(agent_id: str, name: str, args: dict | None = None) -> dict:
    from ..services.agent_service import AgentError, AgentService
    from .routes import docker_service

    if name == "run_python":
        return _run_python(agent_id, args or {})
    db = session_factory()()
    try:
        svc = AgentService(db, docker_service())
        if name == "website_status":
            st = svc.site_status(agent_id)
            pub = st["published"]
            if pub:
                return _text(f"Published at {pub['url']} (last published {pub['published_at']}, {pub['files']} files).")
            return _text(
                f"Not published yet. site/ has {st['files']} files"
                + ("" if st["has_index"] else " and no index.html")
                + ". Call publish_website to publish it."
            )
        if name == "publish_website":
            q = _publishes[agent_id]
            now = time.monotonic()
            while q and now - q[0] > 86400:
                q.popleft()
            if q and now - q[-1] < PUBLISH_MIN_INTERVAL:
                return _text(f"Published less than {PUBLISH_MIN_INTERVAL} seconds ago. Wait a moment before publishing again.", True)
            if len(q) >= PUBLISH_PER_DAY:
                return _text("Daily publish limit reached. Try again tomorrow, or ask the admin.", True)
            q.append(now)
            try:
                st = svc.publish_site(agent_id)
            except AgentError as e:
                return _text(f"Could not publish: {e}", True)
            db.add(Event(agent_id=agent_id, action="published_by_agent", details=st["published"]["url"]))
            db.commit()
            note = f" Skipped: {', '.join(st['skipped'])}." if st.get("skipped") else ""
            if st.get("warning"):
                note += f" Warning: {st['warning']}"
            return _text(f"Published. The website is live at {st['published']['url']} ({st['published']['files']} files).{note}")
        return _text(f"Unknown tool: {name}", True)
    finally:
        db.close()


async def _handle(agent_id: str, msg: dict) -> dict | None:
    """One JSON-RPC message -> response (None for notifications)."""
    mid = msg.get("id")
    method = msg.get("method", "")
    params = msg.get("params") or {}
    if mid is None:  # notification (e.g. notifications/initialized)
        return None

    def ok(result):
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    if method == "initialize":
        await asyncio.to_thread(_record_init, agent_id)
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[1]
        return ok(
            {
                "protocolVersion": version,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "agent-manager", "version": "1.0.0"},
                "instructions": "Tools from Agent Manager, the system that runs you: publish_website puts your site/ folder online; run_python runs Python code on your files.",
            }
        )
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": await asyncio.to_thread(_tools_for, agent_id)})
    if method == "tools/call":
        name = params.get("name", "")
        if name not in {t["name"] for t in await asyncio.to_thread(_tools_for, agent_id)}:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        return ok(await asyncio.to_thread(_call_tool, agent_id, name, params.get("arguments") or {}))
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


@router.post("/internal/mcp")
async def mcp_post(request: Request):
    auth = request.headers.get("authorization", "")
    token = auth[7:] if auth.lower().startswith("bearer ") else ""
    agent_id = await asyncio.to_thread(_agent_for_token, token)
    if agent_id is None:
        return JSONResponse({"error": "unauthorized"}, status_code=401)
    try:
        body = json.loads(await request.body())
    except ValueError:
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}, status_code=400)
    if isinstance(body, list):  # batch (older protocol versions)
        out = [r for r in [await _handle(agent_id, m) for m in body if isinstance(m, dict)] if r is not None]
        return JSONResponse(out) if out else Response(status_code=202)
    if not isinstance(body, dict):
        return JSONResponse({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}, status_code=400)
    resp = await _handle(agent_id, body)
    return JSONResponse(resp) if resp is not None else Response(status_code=202)


@router.get("/internal/mcp")
async def mcp_get():
    # No server-initiated stream (PicoClaw's "http" mode doesn't open one).
    return Response(status_code=405, headers={"Allow": "POST"})


@router.delete("/internal/mcp")
async def mcp_delete():
    return Response(status_code=200)  # stateless: nothing to end
