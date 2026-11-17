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
from sqlalchemy import or_, select

from ..db import session_factory
from ..models import Agent, ChatMessage, ChatSessionMeta
from ..settings import get_settings
from .picoclaw_config import GATEWAY_PORT

log = logging.getLogger(__name__)

IDLE_CLOSE_SECONDS = 180  # keep upstream open this long after the last browser leaves
TURN_MAX_SECONDS = 30 * 60  # ...or while the agent is still working on an answer, up to this long
FINISH_DELAY = 3.0  # typing can pause between steps; the turn is done if it stays off this long
STEP_KINDS = ("thought", "tool_calls")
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


HISTORY_PAGE = 100


def history(agent_id: str, session_id: str, limit: int = HISTORY_PAGE, before: str = "") -> list[dict]:
    """The newest `limit` messages of a conversation, oldest first; with
    `before` (a message id), the page of older messages before it."""
    db = _db()
    try:
        q = select(ChatMessage).where(ChatMessage.agent_id == agent_id, ChatMessage.session_id == session_id)
        if before:
            anchor = db.scalars(
                select(ChatMessage.id).where(ChatMessage.agent_id == agent_id, ChatMessage.message_id == before)
            ).first()
            if anchor is None:
                return []
            q = q.where(ChatMessage.id < anchor)
        rows = db.scalars(q.order_by(ChatMessage.id.desc()).limit(max(1, min(limit, 500)))).all()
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


def sessions(agent_id: str, prefix: str = "") -> list[dict]:
    """Conversations of an agent, newest first, titled by the name the user gave
    them or else their first user message. Aggregated in SQL: long histories
    stay fast."""
    from sqlalchemy import func

    db = _db()
    try:
        scope = [ChatMessage.agent_id == agent_id]
        if prefix:
            scope.append(ChatMessage.session_id.startswith(prefix, autoescape=True))
        stats = db.execute(
            select(ChatMessage.session_id, func.count(), func.max(ChatMessage.id))
            .where(*scope)
            .group_by(ChatMessage.session_id)
        ).all()
        first_user = db.execute(
            select(ChatMessage.session_id, func.min(ChatMessage.id))
            .where(*scope, ChatMessage.role == "user", ChatMessage.content != "")
            .group_by(ChatMessage.session_id)
        ).all()
        ids = [i for _, i in first_user] + [i for _, _, i in stats]
        rows = {r.id: r for r in db.scalars(select(ChatMessage).where(ChatMessage.id.in_(ids)))} if ids else {}
        names = {m.session_id: m.title for m in db.scalars(select(ChatSessionMeta).where(ChatSessionMeta.agent_id == agent_id))}
        firsts = dict(first_user)
        out = []
        for sid, count, last_id in stats:
            first = rows.get(firsts.get(sid))
            title = first.content.strip().splitlines()[0][:60] if first and first.content.strip() else ""
            out.append({
                "session_id": sid,
                "title": names.get(sid) or title,
                "updated_at": rows[last_id].created_at.isoformat() if last_id in rows else "",
                "messages": count,
                "renamed": bool(names.get(sid)),
            })  # fmt: skip
        return sorted(out, key=lambda s: s["updated_at"], reverse=True)
    finally:
        db.close()


def rename_session(agent_id: str, session_id: str, title: str) -> None:
    title = " ".join(title.split())[:120]
    db = _db()
    try:
        row = db.get(ChatSessionMeta, (agent_id, session_id))
        if row is None:
            if title:
                db.add(ChatSessionMeta(agent_id=agent_id, session_id=session_id, title=title))
        elif title:
            row.title = title
        else:  # empty name: back to the automatic title
            db.delete(row)
        db.commit()
    finally:
        db.close()


STORED_FILE_RE = re.compile(r"/chat/files/([0-9a-f]{12}-[A-Za-z0-9._ -]{1,120})$")


def delete_session(agent_id: str, session_id: str) -> int:
    """Remove a conversation's transcript and the files the agent sent in it.
    Returns the number of messages removed."""
    db = _db()
    stored: set[str] = set()
    try:
        rows = db.scalars(
            select(ChatMessage).where(ChatMessage.agent_id == agent_id, ChatMessage.session_id == session_id)
        ).all()
        for r in rows:
            for a in r.attachments or []:
                m = STORED_FILE_RE.search(str((a or {}).get("url") or ""))
                if m:
                    stored.add(m.group(1))
            db.delete(r)
        meta = db.get(ChatSessionMeta, (agent_id, session_id))
        if meta:
            db.delete(meta)
        db.commit()
    finally:
        db.close()
    d = os.path.join(get_settings().chat_files_dir, agent_id)
    for name in stored:
        try:
            os.remove(os.path.join(d, name))
        except OSError:
            pass
    return len(rows)


def _reply_ref(agent_id: str, session_id: str, ref) -> dict | None:
    """{type: reply, message_id, role, excerpt} for a message of this conversation."""
    mid = str((ref or {}).get("message_id") or "") if isinstance(ref, dict) else ""
    if not mid:
        return None
    db = _db()
    try:
        row = db.scalars(
            select(ChatMessage).where(ChatMessage.agent_id == agent_id, ChatMessage.session_id == session_id, ChatMessage.message_id == mid)
        ).first()
    finally:
        db.close()
    if row is None:
        return None
    text = " ".join((row.content or "").split()) or "(a file)"
    return {"type": "reply", "message_id": mid, "role": row.role, "excerpt": text[:280] + ("…" if len(text) > 280 else "")}


def _snippet(text: str, q: str, width: int = 140) -> str:
    flat = " ".join(text.split())
    i = flat.lower().find(q.lower())
    if i < 0:
        return flat[:width]
    start = max(0, i - width // 3)
    out = flat[start : start + width]
    return ("…" if start else "") + out + ("…" if start + width < len(flat) else "")


def search(agent_id: str, q: str, prefix: str = "", limit: int = 40) -> list[dict]:
    """Messages (questions and answers, not thinking) that contain q, newest first."""
    q = q.strip()[:100]
    if len(q) < 2:
        return []
    pattern = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    db = _db()
    try:
        rows = db.scalars(
            select(ChatMessage)
            .where(
                ChatMessage.agent_id == agent_id,
                ChatMessage.session_id.startswith(prefix, autoescape=True),
                ChatMessage.role.in_(("user", "agent")),
                or_(ChatMessage.kind == "", ChatMessage.kind.is_(None)),
                ChatMessage.content.ilike(pattern, escape="\\"),
            )
            .order_by(ChatMessage.id.desc())
            .limit(limit)
        ).all()
    finally:
        db.close()
    titles = {s["session_id"]: s["title"] for s in sessions(agent_id, prefix)} if rows else {}
    return [
        {
            "session_id": r.session_id,
            "title": titles.get(r.session_id, ""),
            "message_id": r.message_id,
            "role": r.role,
            "snippet": _snippet(r.content, q),
            "created_at": r.created_at.isoformat(),
        }
        for r in rows
    ]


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


# ----------------------------------------------------------------- intro
INTRO_KEY = "chat_intro:{}"
MAX_STARTERS = 6


def get_intro(agent_id: str) -> dict:
    """What a new conversation shows before anything is said: a welcome
    message and a few suggested first messages (set by the admin per agent)."""
    from ..models import AppSetting

    db = _db()
    try:
        row = db.get(AppSetting, INTRO_KEY.format(agent_id))
        data = json.loads(row.value) if row and row.value else {}
    except ValueError:
        data = {}
    finally:
        db.close()
    return {"welcome": str(data.get("welcome") or ""), "starters": [str(s) for s in data.get("starters") or []][:MAX_STARTERS]}


def save_intro(agent_id: str, welcome: str, starters: list[str]) -> dict:
    from ..models import AppSetting

    clean = {
        "welcome": welcome.strip()[:2000],
        "starters": [" ".join(s.split())[:200] for s in starters if s and s.strip()][:MAX_STARTERS],
    }
    db = _db()
    try:
        key = INTRO_KEY.format(agent_id)
        row = db.get(AppSetting, key)
        if row is None:
            db.add(AppSetting(key=key, value=json.dumps(clean, ensure_ascii=False)))
        else:
            row.value = json.dumps(clean, ensure_ascii=False)
        db.commit()
    finally:
        db.close()
    return clean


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
    hidden: set = field(default_factory=set)  # browsers whose page is in the background
    # Kept connected without any browser: the conversation has scheduled
    # messages (reminders), which PicoClaw delivers only to open connections.
    pinned: bool = False
    # The turn in progress: from the user's message until the agent's answer
    # is in and it has stopped typing.
    turn_open: bool = False
    turn_started: float = 0.0
    answer: str = ""
    finisher: asyncio.Task | None = None

    def watched(self) -> bool:
        """Someone is looking at this conversation right now."""
        return any(ws not in self.hidden for ws in self.browsers)


class ChatHub:
    def __init__(self, resolve, docker_factory, on_answer=None, allow_send=None):
        """resolve(agent_id) -> (address, pico_token, container_id); raises ChatUnavailable.
        docker_factory() -> DockerService (used to read uploaded images).
        on_answer(agent_id, session_id, text) runs in a thread when a turn
        finishes while nobody is looking at the conversation (push notifications)."""
        self._resolve = resolve
        self._docker = docker_factory
        self._on_answer = on_answer
        # allow_send(agent_id, session_id) -> (ok, limit): the daily message limit.
        self._allow_send = allow_send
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
            # "working": the agent hasn't finished answering the last message, so a
            # reloaded page keeps showing the dots even between typing signals.
            await self._send(ws, {"type": "status", "payload": {"connected": True, "typing": s.typing, "working": s.turn_open}})
        return s

    def leave(self, s: _Session, ws) -> None:
        s.browsers.discard(ws)
        s.hidden.discard(ws)
        s.last_activity = time.monotonic()

    async def from_browser(self, s: _Session, raw: str, ws=None) -> None:
        try:
            msg = json.loads(raw)
        except ValueError:
            return
        if not isinstance(msg, dict):
            return
        s.last_activity = time.monotonic()
        if msg.get("type") == "ping":
            return
        if msg.get("type") == "visibility":
            if ws is not None:
                (s.hidden.discard if (msg.get("payload") or {}).get("visible") else s.hidden.add)(ws)
            return
        if msg.get("type") == "stop":
            # PicoClaw's /stop cancels the task in progress in this conversation
            # (and messages waiting for it). Not shown as the user's message.
            await self._ensure_upstream(s)
            if s.upstream is not None:
                try:
                    await s.upstream.send(json.dumps({"type": "message.send", "id": f"stop-{uuid.uuid4().hex[:8]}",
                                                      "session_id": s.session_id, "payload": {"content": "/stop"}}))  # fmt: skip
                except Exception:  # noqa: BLE001
                    pass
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
        if self._allow_send is not None:
            ok, limit = await asyncio.to_thread(self._allow_send, s.agent_id, s.session_id)
            if not ok:
                note = {"type": "quota", "payload": {"message_id": mid, "limit": limit}}
                await (self._send(ws, note) if ws is not None else self._broadcast(s, note))
                return
        # A voice message: the recording stays with the manager's chat files
        # (shown as a player); the agent gets the transcription.
        voice = self._voice_attachment(s, payload.get("voice"))
        if voice is None and not content.strip() and not files:
            return
        # A reply to an earlier message: the agent gets a quote of it (looked up
        # here, not taken from the browser), the transcript keeps the link.
        reply = await asyncio.to_thread(_reply_ref, s.agent_id, s.session_id, payload.get("reply"))
        s.turn_open, s.turn_started, s.answer = True, time.monotonic(), ""
        out_payload: dict = {"content": content}
        if voice is not None:
            out_payload["content"] = "[Voice message from the user, transcribed automatically; it may contain transcription mistakes:]\n" + content
        if reply is not None:
            whose = "your" if reply["role"] == "agent" else "my own"
            out_payload["content"] = f'[Replying to {whose} earlier message: "{reply["excerpt"]}"]\n' + out_payload["content"]
        if files:
            body = out_payload["content"]
            out_payload["content"] = (body + "\n\n" if body.strip() else "") + self._files_note(files)
            media = await asyncio.to_thread(self._inline_images, s, files)
            if media:
                out_payload["media"] = media
        await asyncio.to_thread(
            record,
            s.agent_id,
            s.session_id,
            "message.create",
            {"message_id": mid, "content": content,
             "files": ([reply] if reply else []) + ([voice] if voice else []) + [self._public_file(s, f) for f in files]},  # fmt: skip
            "user",
        )
        # Echo to the other tabs on this session.
        await self._broadcast(
            s,
            {"type": "user.message", "payload": {"message_id": mid, "content": content,
                                                 "attachments": ([reply] if reply else []) + ([voice] if voice else []) + [self._public_file(s, f) for f in files]}},  # fmt: skip
        )
        await self._ensure_upstream(s)
        try:
            await s.upstream.send(json.dumps({"type": "message.send", "id": mid, "session_id": s.session_id, "payload": out_payload}))
        except Exception as e:  # noqa: BLE001
            await self._broadcast(s, {"type": "error", "payload": {"message": f"Could not reach the agent: {e.__class__.__name__}"}})

    @staticmethod
    def _voice_attachment(s: _Session, v) -> dict | None:
        """Only a recording the voice endpoint stored for this agent."""
        if not isinstance(v, dict):
            return None
        url = str(v.get("url") or "")
        m = STORED_FILE_RE.search(url)
        if not m or url != f"api/agents/{s.agent_id}/chat/files/{m.group(1)}":
            return None
        path = os.path.join(get_settings().chat_files_dir, s.agent_id, m.group(1))
        if not os.path.isfile(path):
            return None
        ctype = str(v.get("content_type") or "")
        return {"type": "audio", "url": url, "filename": m.group(1)[13:], "content_type": ctype if ctype.startswith("audio/") else "",
                "size": os.path.getsize(path)}  # fmt: skip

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
                s.last_activity = time.monotonic()
                if t in ("typing.start", "typing.stop"):
                    self._on_typing(s, t == "typing.start")
                elif t in ("message.create", "message.update", "message.delete", "error"):
                    if payload.get("tool_calls"):
                        text = format_tool_calls(payload["tool_calls"])
                        payload["content"] = "\n".join(x for x in (str(payload.get("content") or "").strip(), text) if x)
                        msg["payload"] = payload
                    if payload.get("attachments"):
                        payload["attachments"] = await asyncio.to_thread(self._keep_attachments, s, payload["attachments"])
                        msg["payload"] = payload
                    await asyncio.to_thread(record, s.agent_id, s.session_id, t, payload)
                    self._note_answer(s, t, payload)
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
                if (s.browsers or s.pinned) and not s.closing:
                    asyncio.create_task(self._reconnect(s))

    async def _reconnect(self, s: _Session) -> None:
        """The agent restarted or the connection dropped: retry while someone is watching."""
        delay = 2.0
        while (s.browsers or s.pinned) and s.upstream is None and not s.closing:
            await asyncio.sleep(delay)
            await self._ensure_upstream(s)
            if s.upstream is not None:
                await self._broadcast(s, {"type": "status", "payload": {"connected": True, "typing": False, "working": s.turn_open}})
                return
            delay = min(delay * 1.5, 15.0)

    # -- end of turn (for notifications)
    def _on_typing(self, s: _Session, typing: bool) -> None:
        s.typing = typing
        if typing:
            if s.finisher:
                s.finisher.cancel()
        else:
            self._schedule_finish(s)

    def _note_answer(self, s: _Session, t: str, payload: dict) -> None:
        if not s.turn_open:
            # A message nobody asked for right now (a scheduled reminder, a
            # heartbeat task): handle it like an answer, so it's notified.
            kind = str(payload.get("kind") or ("thought" if payload.get("thought") else ""))
            content = str(payload.get("content") or "").strip()
            if t != "message.create" or kind in STEP_KINDS or payload.get("placeholder") or not (content or payload.get("attachments")):
                return
            s.turn_open, s.turn_started, s.answer = True, time.monotonic(), ""
        if t == "error":
            s.answer = "⚠️ " + str(payload.get("message") or "The agent reported an error")
        elif t in ("message.create", "message.update"):
            kind = str(payload.get("kind") or ("thought" if payload.get("thought") else ""))
            content = str(payload.get("content") or "").strip()
            if kind in STEP_KINDS or payload.get("placeholder"):
                return
            if content and content != "…":
                s.answer = content
            elif payload.get("attachments"):
                s.answer = s.answer or "📎 Sent you a file"
        else:
            return
        if s.answer and not s.typing:
            self._schedule_finish(s)

    def _schedule_finish(self, s: _Session) -> None:
        if not s.turn_open or not s.answer:
            return
        if s.finisher and not s.finisher.done():
            s.finisher.cancel()
        s.finisher = asyncio.create_task(self._finish(s))

    async def _finish(self, s: _Session) -> None:
        await asyncio.sleep(FINISH_DELAY)
        if s.typing or not s.turn_open or not s.answer:
            return
        s.turn_open = False
        await self._broadcast(s, {"type": "turn", "payload": {"working": False}})
        if self._on_answer and not s.watched():
            try:
                await asyncio.to_thread(self._on_answer, s.agent_id, s.session_id, s.answer)
            except Exception:  # noqa: BLE001
                log.exception("answer notification failed")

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
                # A reply still being worked on keeps the connection, so it is
                # saved (and notified) even if the phone was locked right after asking.
                working = s.turn_open and now - s.turn_started < TURN_MAX_SECONDS
                if not s.browsers and not s.pinned and not working and now - s.last_activity > IDLE_CLOSE_SECONDS:
                    self._sessions.pop(key, None)
                    s.closing = True
                    if s.upstream is not None:
                        try:
                            await s.upstream.close()
                        except Exception:  # noqa: BLE001
                            pass

    async def keep_listening(self, wanted: dict[str, set[str]], owns=lambda sid: True) -> None:
        """Keep exactly these conversations connected without a browser
        ({agent id: session ids}); owns(session id) limits it to the
        conversations this app serves (admin vs portal)."""
        for (agent_id, sid), s in list(self._sessions.items()):
            if s.pinned and sid not in wanted.get(agent_id, set()):
                s.pinned = False  # the reaper closes it once idle
        for agent_id, sids in wanted.items():
            for sid in sids:
                if not owns(sid):
                    continue
                key = (agent_id, sid)
                s = self._sessions.get(key)
                if s is None:
                    s = self._sessions[key] = _Session(agent_id, sid)
                s.pinned = True
                s.last_activity = time.monotonic()
                if s.upstream is None or not s.reader or s.reader.done():
                    await self._ensure_upstream(s)
        if self._sessions and (self._reaper is None or self._reaper.done()):
            self._reaper = asyncio.create_task(self._reap())

    async def drop_session(self, agent_id: str, session_id: str) -> None:
        """The conversation was deleted: disconnect it and tell open tabs."""
        s = self._sessions.pop((agent_id, session_id), None)
        if s is None:
            return
        s.closing = True
        await self._broadcast(s, {"type": "session.deleted", "payload": {}})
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
