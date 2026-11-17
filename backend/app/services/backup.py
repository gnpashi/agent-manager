"""Backups of all agents (settings, secrets and volume data) and app settings.

One backup = one file `backup-YYYYmmdd-HHMMSS.amb`: a gzipped tar encrypted with
Fernet using SECRETS_KEY. Inside:

    manifest.json                 format, created_at, reason, agent list
    settings.json                 app_settings rows (alerts config)
    users.json                    portal users (login hashes, status)
    agents/<name>/agent.json      agent record incl. plaintext secrets (the file is encrypted)
    agents/<name>/data.tar        docker get_archive of /root/.picoclaw (workspace, memory, ...)
    agents/<name>/chat.json       web chat transcript, conversation names, the agent's user
    agents/<name>/chat-files.tar  files the agent sent in chat and voice recordings

A small unencrypted sidecar `<file>.json` holds listing metadata (time, size,
agent names) so the list page doesn't decrypt every file.

Restoring needs the same SECRETS_KEY, i.e. the same .env.
"""

import io
import json
import logging
import os
import re
import tarfile
import uuid
from datetime import datetime, timezone

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import select
from sqlalchemy.orm import Session

from .. import crypto
from ..models import Agent, AgentOwner, AgentSecret, AgentStatus, AppSetting, ChatMessage, ChatSessionMeta, Event, User
from ..settings import get_settings
from .docker_service import DockerService

log = logging.getLogger(__name__)

FORMAT = 1
NAME_RE = re.compile(r"^backup-\d{8}-\d{6}(-\d+)?\.amb$")
AGENT_FIELDS = [
    "id", "name", "description", "image", "provider", "model", "api_base", "telegram_bot_username",
    "allow_from", "exec_enabled", "mem_limit", "cpus",
]  # fmt: skip


class BackupError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


def backup_dir() -> str:
    d = get_settings().backup_dir
    os.makedirs(d, mode=0o700, exist_ok=True)
    return d


def _path(name: str) -> str:
    if not NAME_RE.match(name):
        raise BackupError("Invalid backup name", 404)
    p = os.path.join(backup_dir(), name)
    if not os.path.isfile(p):
        raise BackupError("Backup not found", 404)
    return p


def _fernet() -> Fernet:
    return Fernet(get_settings().secrets_key.encode())


def _add(tar: tarfile.TarFile, name: str, data: bytes) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = int(datetime.now(timezone.utc).timestamp())
    info.mode = 0o600
    tar.addfile(info, io.BytesIO(data))


def _write_atomic(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)


# ---------------------------------------------------------------- create
def create_backup(db: Session, docker: DockerService, reason: str = "manual") -> dict:
    now = datetime.now(timezone.utc)
    agents = list(db.scalars(select(Agent).order_by(Agent.name)))
    buf = io.BytesIO()
    included, warnings = [], []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for a in agents:
            record = {f: getattr(a, f) for f in AGENT_FIELDS}
            record["secrets"] = {s.kind: crypto.decrypt(s.value_encrypted) for s in a.secrets}
            _add(tar, f"agents/{a.name}/agent.json", json.dumps(record, indent=2).encode())
            has_data = False
            if a.container_id:
                try:
                    _add(tar, f"agents/{a.name}/data.tar", docker.export_volume(a.container_id))
                    has_data = True
                except Exception as e:  # noqa: BLE001
                    warnings.append(f"{a.name}: data not included ({e.__class__.__name__})")
            else:
                warnings.append(f"{a.name}: no container yet, data not included")
            chat = _export_chat(db, a.id)
            _add(tar, f"agents/{a.name}/chat.json", json.dumps(chat).encode())
            files = _chat_files_tar(a.id)
            if files:
                _add(tar, f"agents/{a.name}/chat-files.tar", files)
            included.append({"name": a.name, "has_data": has_data, "image": a.image, "messages": len(chat["messages"])})
        settings_rows = {r.key: r.value for r in db.scalars(select(AppSetting))}
        _add(tar, "settings.json", json.dumps(settings_rows).encode())
        _add(tar, "users.json", json.dumps([_user_record(u) for u in db.scalars(select(User))]).encode())
        manifest = {
            "format": FORMAT,
            "created_at": now.isoformat(),
            "reason": reason,
            "agents": included,
            "warnings": warnings,
        }
        _add(tar, "manifest.json", json.dumps(manifest, indent=2).encode())

    name = f"backup-{now.strftime('%Y%m%d-%H%M%S')}.amb"
    d = backup_dir()
    n = 1
    while os.path.exists(os.path.join(d, name)):
        n += 1
        name = f"backup-{now.strftime('%Y%m%d-%H%M%S')}-{n}.amb"
    path = os.path.join(d, name)
    _write_atomic(path, _fernet().encrypt(buf.getvalue()))
    meta = {**manifest, "name": name, "size": os.path.getsize(path)}
    _write_atomic(path + ".json", json.dumps(meta).encode())
    db.add(Event(action="backup", details=f"{name} ({reason}, {len(included)} agents)"))
    db.commit()
    log.info("backup %s written (%d agents)", name, len(included))
    return meta


# ---------------------------------------------------------------- chat in backups
def _iso(dt) -> str | None:
    return dt.isoformat() if dt else None


def _user_record(u: User) -> dict:
    return {"id": u.id, "email": u.email, "name": u.name, "password_hash": u.password_hash, "status": u.status,
            "created_at": _iso(u.created_at), "approved_at": _iso(u.approved_at)}  # fmt: skip


def _export_chat(db: Session, agent_id: str) -> dict:
    rows = db.scalars(select(ChatMessage).where(ChatMessage.agent_id == agent_id).order_by(ChatMessage.id))
    owner = db.get(AgentOwner, agent_id)
    user = db.get(User, owner.user_id) if owner else None
    return {
        "agent_id": agent_id,
        "owner": {"id": user.id, "email": user.email} if user else None,
        "sessions": [{"session_id": m.session_id, "title": m.title}
                     for m in db.scalars(select(ChatSessionMeta).where(ChatSessionMeta.agent_id == agent_id))],  # fmt: skip
        "messages": [
            {"session_id": r.session_id, "message_id": r.message_id, "role": r.role, "kind": r.kind, "content": r.content,
             "attachments": r.attachments or [], "created_at": _iso(r.created_at)}  # fmt: skip
            for r in rows
        ],
    }


def _chat_files_tar(agent_id: str) -> bytes | None:
    d = os.path.join(get_settings().chat_files_dir, agent_id)
    if not os.path.isdir(d) or not os.listdir(d):
        return None
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for fn in sorted(os.listdir(d)):
            p = os.path.join(d, fn)
            if os.path.isfile(p) and not os.path.islink(p):
                tar.add(p, arcname=fn)
    return buf.getvalue()


def _restore_users(db: Session, users: list[dict]) -> None:
    """Portal users missing here (by email) come back with their password."""
    for u in users:
        if db.scalars(select(User).where(User.email == u["email"])).first():
            continue
        uid = u["id"] if not db.get(User, u["id"]) else str(uuid.uuid4())
        db.add(User(id=uid, email=u["email"], name=u.get("name", ""), password_hash=u["password_hash"], status=u.get("status", "pending"),
                    created_at=_parse_time(u.get("created_at")), approved_at=_parse_time(u.get("approved_at"))))  # fmt: skip
    db.commit()


def _parse_time(value):
    try:
        return datetime.fromisoformat(value) if value else None
    except ValueError:
        return None


def _restore_chat(db: Session, agent: Agent, chat: dict, files: bytes | None) -> None:
    """Replace the agent's transcript, conversation names, chat files and owner."""
    from .chat import chat_files_dir

    old_id = chat.get("agent_id") or agent.id
    for r in db.scalars(select(ChatMessage).where(ChatMessage.agent_id == agent.id)):
        db.delete(r)
    for m in db.scalars(select(ChatSessionMeta).where(ChatSessionMeta.agent_id == agent.id)):
        db.delete(m)
    db.flush()

    def fix(att):  # links point at the agent's id, which may have changed
        if old_id != agent.id and isinstance(att, dict) and isinstance(att.get("url"), str):
            att = {**att, "url": att["url"].replace(f"api/agents/{old_id}/", f"api/agents/{agent.id}/")}
        return att

    for m in chat.get("messages", []):
        db.add(ChatMessage(agent_id=agent.id, session_id=m["session_id"], message_id=m["message_id"], role=m["role"],
                           kind=m.get("kind", ""), content=m.get("content", ""),
                           attachments=[fix(a) for a in m.get("attachments") or []],
                           created_at=_parse_time(m.get("created_at")) or datetime.now(timezone.utc)))  # fmt: skip
    for s in chat.get("sessions", []):
        db.add(ChatSessionMeta(agent_id=agent.id, session_id=s["session_id"], title=s.get("title", "")))
    owner = chat.get("owner")
    if owner:
        user = db.scalars(select(User).where(User.email == owner["email"])).first()
        current = db.get(AgentOwner, agent.id)
        if user and current is None:
            db.add(AgentOwner(agent_id=agent.id, user_id=user.id))
        elif user and current.user_id != user.id:
            current.user_id = user.id
    db.commit()

    d = chat_files_dir(agent.id)
    for fn in os.listdir(d):
        os.remove(os.path.join(d, fn))
    if files:
        with tarfile.open(fileobj=io.BytesIO(files)) as tar:
            for member in tar.getmembers():
                name = os.path.basename(member.name)
                if member.isfile() and name and name == member.name and not name.startswith("."):
                    with open(os.path.join(d, name), "wb") as f:
                        f.write(tar.extractfile(member).read())


def prune(keep: int) -> list[str]:
    items = list_backups()
    removed = []
    for b in items[keep:]:
        delete_backup(b["name"])
        removed.append(b["name"])
    return removed


# ---------------------------------------------------------------- list / files
def list_backups() -> list[dict]:
    d = backup_dir()
    out = []
    for fn in os.listdir(d):
        if not NAME_RE.match(fn):
            continue
        p = os.path.join(d, fn)
        meta = {}
        try:
            with open(p + ".json") as f:
                meta = json.load(f)
        except (OSError, ValueError):
            pass
        meta.update(name=fn, size=os.path.getsize(p))
        meta.setdefault("created_at", datetime.fromtimestamp(os.path.getmtime(p), timezone.utc).isoformat())
        meta.setdefault("agents", [])
        out.append(meta)
    # created_at has microseconds; the name only has seconds (and a -N suffix that
    # would sort wrongly as a string).
    return sorted(out, key=lambda m: (m["created_at"], m["name"]), reverse=True)


def path_for_download(name: str) -> str:
    return _path(name)


def delete_backup(name: str) -> None:
    p = _path(name)
    os.remove(p)
    try:
        os.remove(p + ".json")
    except OSError:
        pass


def _open(name: str) -> tarfile.TarFile:
    with open(_path(name), "rb") as f:
        token = f.read()
    try:
        raw = _fernet().decrypt(token)
    except InvalidToken:
        raise BackupError(
            "Cannot decrypt this backup. It was made with a different SECRETS_KEY: "
            "copy the .env from the server that created it."
        ) from None
    return tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz")


def _read_json(tar: tarfile.TarFile, member: str) -> dict:
    try:
        f = tar.extractfile(member)
    except KeyError:
        raise BackupError(f"Backup is missing {member}") from None
    return json.loads(f.read())


def upload_tmp_path() -> str:
    return os.path.join(backup_dir(), f".upload-{uuid.uuid4().hex}")


def save_upload(tmp: str, original_name: str | None = None) -> dict:
    """Move an uploaded file (already on disk at `tmp`) into place.
    Validates it decrypts with this server's key."""
    now = datetime.now(timezone.utc)
    base = original_name if original_name and NAME_RE.match(original_name) else f"backup-{now:%Y%m%d-%H%M%S}.amb"
    d = backup_dir()
    name, n = base, 1
    while os.path.exists(os.path.join(d, name)):
        n += 1
        name = base.replace(".amb", f"-{n}.amb")
    path = os.path.join(d, name)
    size = os.path.getsize(tmp)
    os.replace(tmp, path)
    os.chmod(path, 0o600)
    try:
        with _open(name) as tar:
            manifest = _read_json(tar, "manifest.json")
    except Exception:
        os.remove(path)
        raise
    if manifest.get("format") != FORMAT:
        os.remove(path)
        raise BackupError("Unsupported backup format")
    meta = {**manifest, "name": name, "size": size, "uploaded": True}
    _write_atomic(path + ".json", json.dumps(meta).encode())
    return meta


# ---------------------------------------------------------------- restore
def restore(db: Session, svc, name: str, agent_names: list[str] | None = None, restore_settings: bool = False) -> dict:
    """Restore agents (all, or the given names) from a backup.

    An agent that exists here with the same name is replaced (container and data).
    Otherwise it is created. Returns {"restored": [...], "errors": {...}}.
    """
    with _open(name) as tar:
        manifest = _read_json(tar, "manifest.json")
        wanted = agent_names or [a["name"] for a in manifest["agents"]]
        result: dict = {"restored": [], "errors": {}}
        try:
            _restore_users(db, json.loads(tar.extractfile("users.json").read()))
        except KeyError:
            pass  # backups from before users were included
        for agent_name in wanted:
            try:
                record = _read_json(tar, f"agents/{agent_name}/agent.json")
                try:
                    data = tar.extractfile(f"agents/{agent_name}/data.tar").read()
                except KeyError:
                    data = None
                agent = _restore_agent(db, svc, record, data, name)
                try:
                    chat = json.loads(tar.extractfile(f"agents/{agent_name}/chat.json").read())
                except KeyError:
                    chat = None  # older backup: the transcript here is kept
                if chat is not None:
                    try:
                        files = tar.extractfile(f"agents/{agent_name}/chat-files.tar").read()
                    except KeyError:
                        files = None
                    _restore_chat(db, agent, chat, files)
                result["restored"].append(agent_name)
            except Exception as e:  # noqa: BLE001
                log.exception("restore of %s failed", agent_name)
                db.rollback()
                result["errors"][agent_name] = str(e)
        if restore_settings:
            for k, v in _read_json(tar, "settings.json").items():
                row = db.get(AppSetting, k)
                if row:
                    row.value = v
                else:
                    db.add(AppSetting(key=k, value=v))
            db.commit()
    return result


def _restore_agent(db: Session, svc, record: dict, data: bytes | None, backup_name: str) -> Agent:
    from .agent_service import AgentError, _config_files

    docker: DockerService = svc.docker
    secrets = record.get("secrets", {})
    token = secrets.get("telegram_token", "")
    token_hash = crypto.token_fingerprint(token) if token else ""

    agent = db.scalars(select(Agent).where(Agent.name == record["name"])).first()
    other = db.scalars(select(Agent).where(Agent.telegram_token_hash == token_hash)).first() if token_hash else None
    if other and (agent is None or other.id != agent.id):
        raise AgentError(f"Bot token is already used by agent '{other.name}'", 409)

    if agent is None:
        if len(svc.all()) >= svc.s.max_agents:
            raise AgentError(f"Agent limit reached ({svc.s.max_agents})", 409)
        agent_id = record.get("id") or str(uuid.uuid4())
        if db.get(Agent, agent_id):
            agent_id = str(uuid.uuid4())
        agent = Agent(id=agent_id, name=record["name"], volume_name=f"picoclaw-{record['name']}-data")
        db.add(agent)
    elif agent.status in (AgentStatus.CREATING, AgentStatus.DELETING, AgentStatus.STARTING):
        raise AgentError(f"Agent is {agent.status}; try again in a moment", 409)

    for f in AGENT_FIELDS:
        if f not in ("id", "name") and f in record:
            setattr(agent, f, record[f])
    agent.telegram_token_hash = token_hash or agent.telegram_token_hash or crypto.token_fingerprint(agent.id)
    agent.secrets = [AgentSecret(kind=k, value_encrypted=crypto.encrypt(v)) for k, v in secrets.items()]
    agent.status = AgentStatus.CREATING
    agent.status_detail = f"Restoring from {backup_name}"
    db.commit()

    # Replace container and data.
    if agent.container_id:
        docker.stop(agent.container_id)
        docker.remove_container(agent.container_id)
        agent.container_id = None
    docker.remove_volume(agent.volume_name)
    docker.ensure_network()
    docker.ensure_image(agent.image)
    docker.create_volume(agent.volume_name, agent.id)
    if data is None:
        docker.run_onboard(agent.image, agent.volume_name, agent.id)
    agent.container_id = docker.create_agent_container(
        agent_id=agent.id,
        name=agent.name,
        image=agent.image,
        volume=agent.volume_name,
        mem_limit=agent.mem_limit,
        cpus=agent.cpus,
    )
    db.commit()
    if data is not None:
        docker.put_archive(agent.container_id, "/root", data)
    # Re-render config so it matches this manager version (keys from the backup).
    docker.write_files(agent.container_id, _config_files(agent))
    docker.start(agent.container_id)
    db.add(Event(agent_id=agent.id, agent_name=agent.name, action="restored", details=f"from {backup_name}"))
    db.commit()
    svc._await_health(agent, "restored")
    return agent
