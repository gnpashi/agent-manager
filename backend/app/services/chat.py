"""Web chat: relays PicoClaw's built-in "pico" WebSocket channel to browsers.

    browser  <-WS->  manager (ChatHub)  <-WS, Bearer pico token->  agent:18790/pico/ws

One upstream connection per (agent, session) is shared by every browser tab
showing that session. The manager records the transcript in the database, so
history survives reloads and devices, and an upstream connection is kept open
for a while after the last browser leaves so a reply that arrives while the
phone is locked is still saved.

Files:
  * user -> agent: uploaded into the agent's workspace (uploads/) by the HTTP
    upload endpoint; the browser then sends message.send with payload.files.
    The hub turns that into a note listing the paths (so the agent can read
    them) and, for images, inline data URLs (so a vision model can see them).
  * agent -> user: PicoClaw's send_file tool produces message.create with
    payload.attachments pointing at /pico/media/<ref>, which PicoClaw deletes
    after ~30 minutes. The hub downloads each file into chat_files_dir and
    rewrites the URL to the manager's own endpoint.
"""

import asyncio
import base64
import json
import logging
import mimetypes
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from urllib.parse import quote

import httpx
import websockets
from sqlalchemy import select

from ..db import session_factory
from ..models import Agent, ChatMessage
from ..settings import get_settings
from .picoclaw_config import GATEWAY_PORT

log = logging.getLogger(__name__)

IDLE_CLOSE_SECONDS = 180  # keep upstream open this long after the last browser leaves
INLINE_IMAGE_TYPES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
INLINE_IMAGE_MAX = 5 * 1024 * 1024
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")
UPLOAD_PATH_RE = re.compile(r"^uploads/[A-Za-z0-9._ -]{1,140}$")


class ChatUnavailable(Exception):
    pass


def safe_filename(name: str) -> str:
    base = os.path.basename(name or "").strip()
    base = SAFE_NAME_RE.sub("_", base).strip(" .") or "file"
    return base[:120]


def chat_files_dir(agent_id: str) -> str:
    d = os.path.join(get_settings().chat_files_dir, agent_id)
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


def format_tool_calls(calls) -> str:
    """PicoClaw sends tool calls as payload.tool_calls (name + JSON arguments)
    with no text; make them readable for the chat and the stored history."""
    lines = []
    for c in calls if isinstance(calls, list) else []:
        fn = (c or {}).get("function") or {}
        name = fn.get("name") or "tool"
        args = fn.get("arguments") or ""
        try:
            parsed = json.loads(args) if args else {}
            if isinstance(parsed, dict):
                args = ", ".join(f"{k}={json.dumps(v, ensure_ascii=False)}" for k, v in parsed.items())
        except ValueError:
            pass
        if len(args) > 300:
            args = args[:300] + "…"
        line = f"🔧 {name}({args})"
        why = ((c or {}).get("extra_content") or {}).get("tool_feedback_explanation")
        if why:
            line += f" — {why}"
        lines.append(line)
    return "\n".join(lines)


# ----------------------------------------------------------------- transcript
def _db():
    return session_factory()()


def record(agent_id: str, session_id: str, msg_type: str, payload: dict, role: str = "agent") -> None:
    """Apply one protocol message to the stored transcript."""
    db = _db()
    try:
        mid = str(payload.get("message_id") or "")
        if msg_type == "message.delete":
            if mid:
                row = db.scalars(select(ChatMessage).where(ChatMessage.agent_id == agent_id, ChatMessage.message_id == mid)).first()
                if row:
                    db.delete(row)
            db.commit()
            return
        if msg_type == "error":
            mid = mid or f"err-{uuid.uuid4()}"
            content = str(payload.get("message") or payload.get("code") or "error")
            kind = "error"
            role = "system"
        else:
            content = str(payload.get("content") or "")
            kind = str(payload.get("kind") or ("thought" if payload.get("thought") else ""))
            if payload.get("placeholder"):
                kind = "placeholder"  # "Thinking…" stand-in, later edited into the answer
        if not mid:
            return
        row = db.scalars(select(ChatMessage).where(ChatMessage.agent_id == agent_id, ChatMessage.message_id == mid)).first()
        if row is None:
            db.add(
                ChatMessage(
                    agent_id=agent_id,
                    session_id=session_id,
                    message_id=mid,
                    role=role,
                    kind=kind,
                    content=content,
                    attachments=payload.get("attachments") or payload.get("files") or [],
                )
            )
        else:
            row.content = content
            if kind:
                row.kind = kind
            elif row.kind == "placeholder":
                row.kind = ""  # the placeholder became the real answer
            if payload.get("attachments"):
                row.attachments = payload["attachments"]
        db.commit()
    except Exception:  # noqa: BLE001 - never break the relay because of the transcript
        log.exception("could not record chat message")
        db.rollback()
    finally:
        db.close()


def history(agent_id: str, session_id: str, limit: int = 500) -> list[dict]:
    db = _db()
    try:
        rows = db.scalars(
            select(ChatMessage)
            .where(ChatMessage.agent_id == agent_id, ChatMessage.session_id == session_id)
            .order_by(ChatMessage.id.desc())
            .limit(limit)
        ).all()
        return [
            {
                "message_id": r.message_id,
                "role": r.role,
                "kind": r.kind,
                "content": r.content,
                "attachments": r.attachments or [],
                "created_at": r.created_at.isoformat(),
            }
            for r in reversed(rows)
        ]
    finally:
        db.close()


def sessions(agent_id: str) -> list[dict]:
    """Conversations of an agent, newest first, titled by their first user message."""
    db = _db()
    try:
        rows = db.scalars(
            select(ChatMessage).where(ChatMessage.agent_id == agent_id).order_by(ChatMessage.id)
        ).all()
        out: dict[str, dict] = {}
        for r in rows:
            s = out.setdefault(r.session_id, {"session_id": r.session_id, "title": "", "updated_at": "", "messages": 0})
            s["messages"] += 1
            s["updated_at"] = r.created_at.isoformat()
            if not s["title"] and r.role == "user" and r.content.strip():
                s["title"] = r.content.strip().splitlines()[0][:60]
        return sorted(out.values(), key=lambda s: s["updated_at"], reverse=True)
    finally:
        db.close()


def delete_agent_chat(agent_id: str) -> None:
    db = _db()
    try:
        for r in db.scalars(select(ChatMessage).where(ChatMessage.agent_id == agent_id)):
            db.delete(r)
        db.commit()
    finally:
        db.close()
    d = os.path.join(get_settings().chat_files_dir, agent_id)
    if os.path.isdir(d):
        for f in os.listdir(d):
            os.remove(os.path.join(d, f))
        os.rmdir(d)


# ----------------------------------------------------------------- hub
@dataclass
class _Session:
    agent_id: str
    session_id: str
    browsers: set = field(default_factory=set)
    upstream: object = None
    reader: asyncio.Task | None = None
    last_activity: float = field(default_factory=time.monotonic)
    typing: bool = False
    closing: bool = False
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class ChatHub:
    def __init__(self, resolve, docker_factory):
        """resolve(agent_id) -> (address, pico_token, container_id); raises ChatUnavailable.
        docker_factory() -> DockerService (used to read uploaded images)."""
        self._resolve = resolve
        self._docker = docker_factory
        self._sessions: dict[tuple[str, str], _Session] = {}
        self._reaper: asyncio.Task | None = None

    # -- browser side
    async def join(self, agent_id: str, session_id: str, ws) -> _Session:
        key = (agent_id, session_id)
        s = self._sessions.get(key)
        if s is None:
            s = self._sessions[key] = _Session(agent_id, session_id)
        s.browsers.add(ws)
        s.last_activity = time.monotonic()
        if self._reaper is None or self._reaper.done():
            self._reaper = asyncio.create_task(self._reap())
        await self._ensure_upstream(s)
        if s.upstream is not None:  # on failure _ensure_upstream already told the browser why
            await self._send(ws, {"type": "status", "payload": {"connected": True, "typing": s.typing}})
        return s

    def leave(self, s: _Session, ws) -> None:
        s.browsers.discard(ws)
        s.last_activity = time.monotonic()

    async def from_browser(self, s: _Session, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        s.last_activity = time.monotonic()
        if msg.get("type") == "ping":
            return
        if msg.get("type") != "message.send":
            return
        payload = msg.get("payload") or {}
        content = str(payload.get("content") or "")
        # Only files the upload endpoint put in uploads/ (the path comes from the browser).
        files = [
            f
            for f in (payload.get("files") or [])
            if isinstance(f, dict) and UPLOAD_PATH_RE.match(str(f.get("path") or ""))
        ][:20]
        mid = str(msg.get("id") or uuid.uuid4())
        out_payload: dict = {"content": content}
        if files:
            out_payload["content"] = (content + "\n\n" if content.strip() else "") + self._files_note(files)
            media = await asyncio.to_thread(self._inline_images, s, files)
            if media:
                out_payload["media"] = media
        await asyncio.to_thread(
            record,
            s.agent_id,
            s.session_id,
            "message.create",
            {"message_id": mid, "content": content, "files": [self._public_file(s, f) for f in files]},
            "user",
        )
        # Echo to the other tabs on this session.
        await self._broadcast(
            s,
            {"type": "user.message", "payload": {"message_id": mid, "content": content,
                                                 "attachments": [self._public_file(s, f) for f in files]}},  # fmt: skip
        )
        await self._ensure_upstream(s)
        try:
            await s.upstream.send(json.dumps({"type": "message.send", "id": mid, "session_id": s.session_id, "payload": out_payload}))
        except Exception as e:  # noqa: BLE001
            await self._broadcast(s, {"type": "error", "payload": {"message": f"Could not reach the agent: {e.__class__.__name__}"}})

    @staticmethod
    def _files_note(files: list[dict]) -> str:
        lines = ["[The user attached files. They are saved in your workspace:]"]
        for f in files:
            size = f" ({_human(int(f['size']))})" if f.get("size") else ""
            ctype = f", {f['content_type']}" if f.get("content_type") else ""
            lines.append(f"- {f['path']}{size}{ctype}")
        lines.append("[Use read_file to open them. To send a file back to the user, use the send_file tool.]")
        return "\n".join(lines)

    @staticmethod
    def _public_file(s: _Session, f: dict) -> dict:
        return {
            "filename": f.get("name") or os.path.basename(f["path"]),
            "path": f["path"],
            "size": f.get("size"),
            "content_type": f.get("content_type") or "",
            "url": f"api/agents/{s.agent_id}/files/download?path={quote(f['path'])}",
            "type": "image" if (f.get("content_type") or "").startswith("image/") else "file",
        }

    def _inline_images(self, s: _Session, files: list[dict]) -> list[str]:
        out = []
        try:
            _, _, cid = self._resolve(s.agent_id)
        except ChatUnavailable:
            return out
        d = self._docker()
        for f in files:
            ctype = f.get("content_type") or mimetypes.guess_type(f["path"])[0] or ""
            if ctype not in INLINE_IMAGE_TYPES or int(f.get("size") or 0) > INLINE_IMAGE_MAX:
                continue
            data = d.read_file(cid, f"/root/.picoclaw/workspace/{f['path']}")
            if data:
                out.append(f"data:{ctype};base64,{base64.b64encode(data).decode()}")
        return out

    # -- agent side
    async def _ensure_upstream(self, s: _Session) -> None:
        async with s.lock:
            if s.upstream is not None and s.reader and not s.reader.done():
                return
            try:
                addr, token, _ = await asyncio.to_thread(self._resolve, s.agent_id)
                url = f"ws://{addr}:{GATEWAY_PORT}/pico/ws?session_id={s.session_id}"
                s.upstream = await websockets.connect(
                    url,
                    additional_headers={"Authorization": f"Bearer {token}"},
                    open_timeout=10,
                    max_size=32 * 1024 * 1024,
                    proxy=None,  # internal network: never through an HTTP(S)_PROXY from the environment
                )
            except ChatUnavailable as e:
                s.upstream = None
                await self._broadcast(s, {"type": "status", "payload": {"connected": False, "reason": str(e)}})
                return
            except Exception as e:  # noqa: BLE001
                s.upstream = None
                await self._broadcast(
                    s, {"type": "status", "payload": {"connected": False, "reason": f"Agent not reachable ({e.__class__.__name__})"}}
                )
                return
            s.reader = asyncio.create_task(self._read_upstream(s, s.upstream))

    async def _read_upstream(self, s: _Session, conn) -> None:
        try:
            async for raw in conn:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                t = msg.get("type", "")
                payload = msg.get("payload") or {}
                if t in ("typing.start", "typing.stop"):
                    s.typing = t == "typing.start"
                elif t in ("message.create", "message.update", "message.delete", "error"):
                    if payload.get("tool_calls"):
                        text = format_tool_calls(payload["tool_calls"])
                        payload["content"] = "\n".join(x for x in (str(payload.get("content") or "").strip(), text) if x)
                        msg["payload"] = payload
                    if payload.get("attachments"):
                        payload["attachments"] = await asyncio.to_thread(self._keep_attachments, s, payload["attachments"])
                        msg["payload"] = payload
                    await asyncio.to_thread(record, s.agent_id, s.session_id, t, payload)
                elif t == "pong":
                    continue
                await self._broadcast(s, msg)
        except Exception as e:  # noqa: BLE001
            log.info("chat upstream for %s/%s closed: %s", s.agent_id, s.session_id, e.__class__.__name__)
        finally:
            if s.upstream is conn:
                s.upstream = None
                s.typing = False
                await self._broadcast(s, {"type": "status", "payload": {"connected": False, "reason": "Reconnecting to the agent…"}})
                if s.browsers and not s.closing:
                    asyncio.create_task(self._reconnect(s))

    async def _reconnect(self, s: _Session) -> None:
        """The agent restarted or the connection dropped: retry while someone is watching."""
        delay = 2.0
        while s.browsers and s.upstream is None and not s.closing:
            await asyncio.sleep(delay)
            await self._ensure_upstream(s)
            if s.upstream is not None:
                await self._broadcast(s, {"type": "status", "payload": {"connected": True, "typing": False}})
                return
            delay = min(delay * 1.5, 15.0)

    def _keep_attachments(self, s: _Session, attachments: list[dict]) -> list[dict]:
        """Copy files the agent sent out of PicoClaw's short-lived media store."""
        try:
            addr, token, _ = self._resolve(s.agent_id)
        except ChatUnavailable:
            return attachments
        out = []
        for a in attachments:
            url = str(a.get("url") or "")
            if not url.startswith("/pico/media/"):
                out.append(a)
                continue
            name = safe_filename(a.get("filename") or "file")
            stored = f"{uuid.uuid4().hex[:12]}-{name}"
            try:
                with httpx.stream(
                    "GET",
                    f"http://{addr}:{GATEWAY_PORT}{url}",
                    headers={"Authorization": f"Bearer {token}"},
                    timeout=30,
                    trust_env=False,  # internal network: ignore proxy settings
                ) as r:
                    r.raise_for_status()
                    path = os.path.join(chat_files_dir(s.agent_id), stored)
                    size = 0
                    with open(path, "wb") as f:
                        for chunk in r.iter_bytes():
                            size += len(chunk)
                            f.write(chunk)
                out.append({**a, "url": f"api/agents/{s.agent_id}/chat/files/{stored}", "size": size, "filename": name})
            except Exception as e:  # noqa: BLE001
                log.warning("could not keep chat attachment %s: %s", url, e)
                out.append({**a, "url": "", "error": "File could not be retrieved from the agent"})
        return out

    # -- plumbing
    async def _broadcast(self, s: _Session, msg: dict) -> None:
        for ws in list(s.browsers):
            await self._send(ws, msg)

    @staticmethod
    async def _send(ws, msg: dict) -> None:
        try:
            await ws.send_text(json.dumps(msg))
        except Exception:  # noqa: BLE001
            pass

    async def _reap(self) -> None:
        while self._sessions:
            await asyncio.sleep(15)
            now = time.monotonic()
            for key, s in list(self._sessions.items()):
                if not s.browsers and now - s.last_activity > IDLE_CLOSE_SECONDS:
                    self._sessions.pop(key, None)
                    s.closing = True
                    if s.upstream is not None:
                        try:
                            await s.upstream.close()
                        except Exception:  # noqa: BLE001
                            pass

    async def drop_agent(self, agent_id: str) -> None:
        """Close all sessions of an agent (deleted, restarted, chat re-enabled)."""
        for key, s in list(self._sessions.items()):
            if key[0] == agent_id and s.upstream is not None:
                # Browsers stay; the reader's reconnect loop brings the session back.
                try:
                    await s.upstream.close()
                except Exception:  # noqa: BLE001
                    pass
