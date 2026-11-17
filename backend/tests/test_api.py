"""API tests with Docker replaced by an in-memory fake."""

import json

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.main import create_app

H = {"X-Requested-With": "agent-manager"}


class FakeDocker:
    def __init__(self):
        self.containers: dict[str, dict] = {}
        self.volumes: set[str] = set()
        self.files: dict[str, dict] = {}
        self.volume_files: dict[str, dict[str, bytes]] = {}  # volume -> path -> data
        self.pulled: list[str] = []
        self.n = 0

    def ensure_network(self): ...
    def ensure_image(self, image):
        if "missing" in image:
            raise RuntimeError("manifest unknown")
        self.pulled.append(image)

    def create_volume(self, name, agent_id):
        self.volumes.add(name)

    def remove_volume(self, name):
        self.volumes.discard(name)
        self.volume_files.pop(name, None)

    def run_onboard(self, *a):
        return "ok"

    def create_agent_container(self, *, agent_id, name, image, volume, **kw):
        self.n += 1
        cid = f"cid-{name}" if self.n == 1 else f"cid-{name}-{self.n}"
        self.containers[cid] = {"status": "created", "agent_id": agent_id, "image": image, "volume": volume}
        self.volume_files.setdefault(volume, {"workspace/SOUL.md": b"default soul"})
        self.volumes.add(volume)
        return cid

    def _vol(self, cid):
        return self.volume_files[self.containers[cid]["volume"]]

    def get_archive(self, cid, path):
        """Tar of a folder in the volume, named like Docker does (last path part first)."""
        import io
        import tarfile

        from docker.errors import NotFound

        rel = path.removeprefix("/root/.picoclaw/")
        top = rel.rsplit("/", 1)[-1]
        vol = self._vol(cid)
        items = {k[len(rel) + 1 :]: v for k, v in vol.items() if k.startswith(rel + "/")}
        if not items:
            raise NotFound(f"{path} not found")
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            for name, data in items.items():
                info = tarfile.TarInfo(f"{top}/{name}")
                info.size, info.mtime = len(data), 1700000000
                tar.addfile(info, io.BytesIO(data))
        return buf.getvalue()

    def remove_path(self, cid, path):
        rel = path.removeprefix("/root/.picoclaw/")
        vol = self._vol(cid)
        for k in [k for k in vol if k == rel or k.startswith(rel + "/")]:
            del vol[k]
        return True

    def export_volume(self, cid):
        import json as _j

        return _j.dumps({k: v.decode() for k, v in self._vol(cid).items()}).encode()

    def put_archive(self, cid, path, data):
        import json as _j

        assert path == "/root"
        self._vol(cid).clear()
        self._vol(cid).update({k: v.encode() for k, v in _j.loads(data).items()})

    def read_file(self, cid, path):
        return self._vol(cid).get(path.removeprefix("/root/.picoclaw/"))

    def write_file(self, cid, path, data):
        self._vol(cid)[path.removeprefix("/root/.picoclaw/")] = data

    def write_files(self, cid, files):
        self.files.setdefault(cid, {}).update(files)
        for k, v in files.items():
            if k.startswith("workspace/"):
                self._vol(cid)[k] = v

    def start(self, cid):
        self.containers[cid]["status"] = "running"

    def stop(self, cid, timeout=10):
        if cid in self.containers:
            self.containers[cid]["status"] = "exited"

    def restart(self, cid):
        self.containers[cid]["status"] = "running"

    def remove_container(self, cid):
        self.containers.pop(cid, None)

    def wait_healthy(self, cid, timeout):
        c = self.containers[cid]
        if "broken" in c["image"]:
            c["status"] = "exited"
            return False, "exited/None"
        return c["status"] == "running", "running/healthy"

    def inspect(self, cid):
        c = self.containers.get(cid)
        if not c:
            return None
        return {"status": c["status"], "health": "healthy", "exit_code": 0, "restart_count": 0, "oom_killed": False}

    def logs(self, cid, tail=200):
        return "log line\n"

    def stats(self, cid):
        return {"memory_bytes": 1, "memory_limit_bytes": 2, "cpu_percent": 0.1}

    def managed_containers(self):
        return []


@pytest.fixture
def fake():
    f = FakeDocker()
    routes._docker = f
    yield f
    routes._docker = None


@pytest.fixture
def client(fake):
    with TestClient(create_app()) as c:
        yield c


@pytest.fixture
def authed(client):
    r = client.post("/api/login", json={"username": "admin", "password": "correct-horse-battery"})
    assert r.status_code == 200
    yield client
    for a in client.get("/api/agents").json():
        client.delete(f"/api/agents/{a['id']}", headers=H)


def _body(token, name="bot-one", **kw):
    b = {
        "name": name,
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_key": "sk-1234567890abcdef",
        "telegram_token": token,
        "allow_from": ["111", "@someone"],
    }
    b.update(kw)
    return b


def test_requires_login(client):
    assert client.get("/api/agents").status_code == 401
    assert client.post("/api/login", json={"username": "admin", "password": "wrong"}).status_code == 401


def test_csrf_header_required(authed, token):
    r = authed.post("/api/agents", json=_body(token))
    assert r.status_code == 403


def test_create_lifecycle_delete(authed, fake, token):
    r = authed.post("/api/agents", json=_body(token), headers=H)
    assert r.status_code == 202, r.text
    a = r.json()
    assert a["api_key_masked"] == "••••cdef"
    assert "sk-1234567890abcdef" not in r.text and token not in r.text
    assert a["allow_from"] == ["111", "@someone"]

    a = authed.get(f"/api/agents/{a['id']}").json()
    assert a["status"] == "running"
    cid = "cid-bot-one"
    cfg = fake.files[cid]["config.json"].decode()
    assert token in cfg and "deepseek/deepseek-chat" in cfg

    assert authed.post(f"/api/agents/{a['id']}/stop", headers=H).json()["status"] == "stopped"
    assert authed.post(f"/api/agents/{a['id']}/start", headers=H).json()["status"] == "running"

    r = authed.patch(f"/api/agents/{a['id']}", json={"model": "deepseek-reasoner", "allow_from": ["999"]}, headers=H)
    assert r.status_code == 200 and r.json()["model"] == "deepseek-reasoner"
    assert "deepseek/deepseek-reasoner" in fake.files[cid]["config.json"].decode()

    assert authed.get(f"/api/agents/{a['id']}/logs").json()["logs"] == "log line\n"
    assert authed.delete(f"/api/agents/{a['id']}", headers=H).status_code == 204
    assert fake.containers == {} and fake.volumes == set()
    assert authed.get(f"/api/agents/{a['id']}").status_code == 404
    actions = [e["action"] for e in authed.get("/api/events").json()]
    assert "deleted" in actions and "created" in actions


def test_duplicate_token_and_name(authed, token, token2):
    assert authed.post("/api/agents", json=_body(token), headers=H).status_code == 202
    r = authed.post("/api/agents", json=_body(token, name="bot-two"), headers=H)
    assert r.status_code == 409 and "already used" in r.json()["detail"]
    r = authed.post("/api/agents", json=_body(token2), headers=H)
    assert r.status_code == 409 and "already exists" in r.json()["detail"]


def test_validation(authed, token):
    assert authed.post("/api/agents", json=_body(token, name="Bad Name!"), headers=H).status_code in (400, 422)
    assert authed.post("/api/agents", json=_body(token, allow_from=[]), headers=H).status_code == 400
    assert authed.post("/api/agents", json=_body(token, provider="nope"), headers=H).status_code == 400
    assert authed.post("/api/agents", json=_body("bad-token"), headers=H).status_code == 400


def test_reconcile_marks_crashed(authed, fake, token):
    from app.db import session_factory
    from app.services.agent_service import AgentService

    a = authed.post("/api/agents", json=_body(token), headers=H).json()
    fake.containers["cid-bot-one"]["status"] = "exited"
    db = session_factory()()
    try:
        AgentService(db, fake).reconcile()
    finally:
        db.close()
    a = authed.get(f"/api/agents/{a['id']}").json()
    assert a["status"] == "error" and "exited" in a["status_detail"]


def test_base_path(fake, tmp_path, monkeypatch):
    from app.settings import get_settings

    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "app.js").write_text("console.log(1)")
    (tmp_path / "index.html").write_text('<html><head><script src="./assets/app.js"></script></head></html>')
    monkeypatch.setattr(get_settings(), "base_path", "/manager")
    monkeypatch.setattr(get_settings(), "frontend_dist", str(tmp_path))
    with TestClient(create_app()) as c:
        r = c.get("/manager", follow_redirects=False)
        assert r.status_code == 308 and r.headers["location"] == "/manager/"
        html = c.get("/manager/agents/abc").text
        assert '<base href="/manager/" />' in html and 'window.__BASE__ = "/manager"' in html
        assert c.get("/manager/assets/app.js").text == "console.log(1)"
        r = c.post("/manager/api/login", json={"username": "admin", "password": "correct-horse-battery"})
        assert r.status_code == 200
        assert c.get("/manager/api/me").json() == {"user": "admin"}
        # Also works when a proxy (e.g. tailscale serve --set-path) strips the prefix.
        assert c.get("/api/me").json() == {"user": "admin"}



# The admin has no access to agents' content (persona, files, site); tests
# that need it go through the service layer.
def _svc_call(fn, *args):
    from app.db import session_factory
    from app.services.agent_service import AgentService

    db = session_factory()()
    try:
        return getattr(AgentService(db, routes.docker_service()), fn)(*args)
    finally:
        db.close()


def _persona(aid):
    return {f["name"]: f for f in _svc_call("read_persona", aid)}


def _put_persona(aid, name, content):
    return _svc_call("write_persona", aid, name, content)


class _Resp:
    def __init__(self, status_code, data):
        self.status_code, self._data = status_code, data

    def json(self):
        return self._data


def _publish(aid):
    from app.services.agent_service import AgentError

    try:
        return _Resp(200, _svc_call("publish_site", aid))
    except AgentError as e:
        return _Resp(e.status_code, {"detail": str(e)})

def _create(authed, token, name="bot-one"):
    r = authed.post("/api/agents", json=_body(token, name=name), headers=H)
    assert r.status_code == 202, r.text
    return r.json()["id"]


def test_persona_read_write(authed, fake, token):
    from app.services.agent_service import AgentError

    aid = _create(authed, token)
    files = _persona(aid)
    assert set(files) == {"AGENT.md", "SOUL.md", "USER.md", "HEARTBEAT.md", "memory/MEMORY.md"}
    assert files["SOUL.md"]["exists"] and files["SOUL.md"]["content"] == "default soul"
    assert not files["AGENT.md"]["exists"]
    _put_persona(aid, "AGENT.md", "You are a support bot.\r\n")
    _put_persona(aid, "memory/MEMORY.md", "likes tea")
    files = _persona(aid)
    assert files["AGENT.md"]["content"] == "You are a support bot.\n"
    assert files["memory/MEMORY.md"]["content"] == "likes tea"
    # Only whitelisted files, no path tricks, size limit.
    for name, content, code in [("config.json", "x", 404), ("../config.json", "x", 404), ("SOUL.md", "x" * (300 * 1024), 413)]:
        with pytest.raises(AgentError) as e:
            _put_persona(aid, name, content)
        assert e.value.status_code == code


def test_admin_has_no_access_to_agents_content(authed, fake, token):
    """The admin sees technical information only: no chat, files, persona,
    website files, reminders or data export, in the API too."""
    aid = _create(authed, token)
    for method, path in [
        ("GET", f"/api/agents/{aid}/persona"),
        ("PUT", f"/api/agents/{aid}/persona/AGENT.md"),
        ("GET", f"/api/agents/{aid}/files"),
        ("GET", f"/api/agents/{aid}/files/download?path=AGENT.md"),
        ("POST", f"/api/agents/{aid}/files/upload?filename=x.txt"),
        ("DELETE", f"/api/agents/{aid}/files?path=AGENT.md"),
        ("GET", f"/api/agents/{aid}/chat/sessions"),
        ("GET", f"/api/agents/{aid}/chat/history?session_id=web"),
        ("GET", f"/api/agents/{aid}/chat/search?q=hello"),
        ("DELETE", f"/api/agents/{aid}/chat/sessions/web"),
        ("GET", f"/api/agents/{aid}/chat/files/abcdef123456-x.txt"),
        ("POST", f"/api/agents/{aid}/chat/voice"),
        ("GET", f"/api/agents/{aid}/reminders"),
        ("GET", f"/api/agents/{aid}/export"),
        ("POST", f"/api/agents/{aid}/site/publish"),
        ("GET", "/api/push/key"),
    ]:
        r = authed.request(method, path, headers=H, json={"content": "x"} if method == "PUT" else None)
        assert r.status_code in (404, 405), (method, path, r.status_code)
    from starlette.websockets import WebSocketDisconnect

    with pytest.raises(WebSocketDisconnect):
        with authed.websocket_connect(f"/api/agents/{aid}/chat/ws?session_id=web") as ws:
            ws.receive_text()
    # Technical information is still there.
    for path in [f"/api/agents/{aid}", f"/api/agents/{aid}/logs", f"/api/agents/{aid}/stats", f"/api/agents/{aid}/site"]:
        assert authed.get(path).status_code == 200, path


def test_upgrade_keeps_volume(authed, fake, token):
    aid = _create(authed, token)
    _put_persona(aid, "AGENT.md", "keep me")
    r = authed.post(f"/api/agents/{aid}/upgrade", json={"image": "ghcr.io/sipeed/picoclaw:v9.9.9"}, headers=H)
    assert r.status_code == 202
    a = authed.get(f"/api/agents/{aid}").json()
    assert a["status"] == "running" and a["image"] == "ghcr.io/sipeed/picoclaw:v9.9.9"
    assert list(fake.containers) == ["cid-bot-one-2"]  # old container replaced
    assert fake.containers["cid-bot-one-2"]["image"] == "ghcr.io/sipeed/picoclaw:v9.9.9"
    persona = _persona(aid)
    assert persona["AGENT.md"]["content"] == "keep me"
    assert "config.json" in fake.files["cid-bot-one-2"]
    assert any(e["action"] == "upgraded" for e in authed.get(f"/api/events?agent_id={aid}").json())


def test_upgrade_rolls_back(authed, fake, token, monkeypatch):
    sent = []
    monkeypatch.setattr("app.services.agent_service.notify", lambda db, text: sent.append(text))
    aid = _create(authed, token)
    old = authed.get(f"/api/agents/{aid}").json()["image"]
    authed.post(f"/api/agents/{aid}/upgrade", json={"image": "example.com/picoclaw:broken"}, headers=H)
    a = authed.get(f"/api/agents/{aid}").json()
    assert a["status"] == "running" and a["image"] == old
    assert "rolled back" in a["status_detail"]
    assert len(fake.containers) == 1 and next(iter(fake.containers.values()))["image"] == old
    assert len(sent) == 1 and "Rolled back" in sent[0]  # one upgrade alert, no "down" alert


def test_upgrade_pull_failure_leaves_agent_running(authed, fake, token):
    aid = _create(authed, token)
    authed.post(f"/api/agents/{aid}/upgrade", json={"image": "example.com/missing:1"}, headers=H)
    a = authed.get(f"/api/agents/{aid}").json()
    assert a["status"] == "running"
    assert list(fake.containers) == ["cid-bot-one"]  # untouched
    assert authed.post(f"/api/agents/{aid}/upgrade", json={"image": "Bad Image!"}, headers=H).status_code == 400


def test_alert_settings_and_crash_alerts(authed, fake, token, monkeypatch):
    from app.db import session_factory
    from app.services import agent_service, notifier
    from app.services.agent_service import AgentService

    r = authed.put("/api/settings/alerts", json={"token": token, "chat_id": "42", "enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["token_masked"].endswith(token[-4:]) and token not in r.text

    sent = []
    monkeypatch.setattr(notifier, "send_message", lambda tok, chat, text: sent.append((tok, chat, text)))
    monkeypatch.setattr(notifier.threading, "Thread", lambda target, **kw: type("T", (), {"start": lambda self: target()})())
    agent_service._last_down.clear()
    agent_service._down_open.clear()

    assert authed.post("/api/settings/alerts/test", headers=H).status_code == 200
    assert sent[-1] == (token, "42", "✅ Agent Manager alerts are working.")
    sent.clear()

    aid = _create(authed, token)

    def reconcile():
        db = session_factory()()
        try:
            AgentService(db, fake).reconcile()
        finally:
            db.close()

    fake.containers["cid-bot-one"]["status"] = "exited"
    reconcile()
    reconcile()  # still down: no second alert
    assert [s[2] for s in sent] == ["⚠️ Agent 'bot-one' is down\nContainer exited, exit code 0"]
    fake.containers["cid-bot-one"]["status"] = "running"
    reconcile()
    assert sent[-1][2] == "✅ Agent 'bot-one' is running again"
    fake.containers["cid-bot-one"]["status"] = "exited"
    reconcile()  # within cooldown: suppressed
    reconcile()
    assert len(sent) == 2
    # Once the cooldown is over, the admin learns it is still down.
    from datetime import timedelta

    agent_service._last_down[aid] -= timedelta(minutes=16)
    reconcile()
    assert sent[-1][2] == "⚠️ Agent 'bot-one' is still down\nContainer exited, exit code 0"
    reconcile()
    assert len(sent) == 3

    authed.put("/api/settings/alerts", json={"enabled": False}, headers=H)
    agent_service._last_down.clear()
    agent_service._down_open.clear()
    fake.containers["cid-bot-one"]["status"] = "running"
    reconcile()
    fake.containers["cid-bot-one"]["status"] = "exited"
    reconcile()
    assert len(sent) == 3  # disabled: nothing new


def test_backup_and_restore(authed, fake, token, token2):
    import os

    from app.settings import get_settings

    for b in authed.get("/api/backups").json()["backups"]:
        authed.delete(f"/api/backups/{b['name']}", headers=H)
    a1 = _create(authed, token, "bot-one")
    a2 = _create(authed, token2, "bot-two")
    _put_persona(a1, "AGENT.md", "original")

    r = authed.post("/api/backups", headers=H)
    assert r.status_code == 200, r.text
    name = r.json()["name"]
    assert [a["name"] for a in r.json()["agents"]] == ["bot-one", "bot-two"]
    listed = authed.get("/api/backups").json()["backups"]
    assert listed[0]["name"] == name and listed[0]["size"] > 0
    raw = open(os.path.join(get_settings().backup_dir, name), "rb").read()
    assert token.encode() not in raw and b"original" not in raw  # encrypted at rest

    # Change one agent, delete the other, then restore everything.
    _put_persona(a1, "AGENT.md", "changed")
    authed.delete(f"/api/agents/{a2}", headers=H)
    r = authed.post(f"/api/backups/{name}/restore", json={}, headers=H)
    assert r.status_code == 200 and r.json() == {"restored": ["bot-one", "bot-two"], "errors": {}}, r.text

    agents = {a["name"]: a for a in authed.get("/api/agents").json()}
    assert set(agents) == {"bot-one", "bot-two"}
    assert all(a["status"] == "running" for a in agents.values())
    p = _persona(agents['bot-one']['id'])
    assert p["AGENT.md"]["content"] == "original"
    cid2 = [c for c, v in fake.containers.items() if v["agent_id"] == agents["bot-two"]["id"]][0]
    assert token2 in fake.files[cid2]["config.json"].decode()  # secrets came back
    assert agents["bot-two"]["api_key_masked"] == "••••cdef"

    # Restoring a single agent works too.
    r = authed.post(f"/api/backups/{name}/restore", json={"agents": ["bot-two"]}, headers=H)
    assert r.json()["restored"] == ["bot-two"]

    # Download + upload round trip; a file from another key is rejected.
    blob = authed.get(f"/api/backups/{name}").content
    assert blob == raw
    r = authed.post("/api/backups/upload?filename=" + name, content=blob, headers=H)
    assert r.status_code == 200 and r.json()["name"] != name and r.json()["uploaded"]
    from cryptography.fernet import Fernet

    other = Fernet(Fernet.generate_key()).encrypt(b"not ours")
    r = authed.post("/api/backups/upload", content=other, headers=H)
    assert r.status_code == 400 and "different SECRETS_KEY" in r.json()["detail"]
    assert authed.get("/api/backups/..%2Fagent-manager.db").status_code == 404
    assert authed.get("/api/backups/backup-20990101-000000.amb").status_code == 404


def test_restore_refuses_token_in_use(authed, fake, token):
    a1 = _create(authed, token, "bot-one")
    name = authed.post("/api/backups", headers=H).json()["name"]
    # Rename scenario: the same bot now belongs to a different agent.
    authed.delete(f"/api/agents/{a1}", headers=H)
    _create(authed, token, "bot-renamed")
    r = authed.post(f"/api/backups/{name}/restore", json={"agents": ["bot-one"]}, headers=H)
    assert r.json()["restored"] == [] and "already used by agent 'bot-renamed'" in r.json()["errors"]["bot-one"]


def test_backup_prune(authed, fake):
    from app.services import backup

    for b in backup.list_backups():
        backup.delete_backup(b["name"])
    names = []
    for _ in range(4):
        names.append(authed.post("/api/backups", headers=H).json()["name"])
    removed = backup.prune(2)
    assert sorted(removed) == sorted(names[:2])
    # Newest first, by creation time (names created in the same second get -N suffixes,
    # which plain string sorting would order wrongly).
    assert [b["name"] for b in backup.list_backups()] == list(reversed(names[2:]))


T3 = "111111111:AAThirdFakeTokenForTests_abcdefghijklm"
T4 = "222222222:AAFourthFakeTokenForTests_abcdefghijkl"


def test_duplicate_agent(authed, fake, token, token2):
    src = _create(authed, token, "bot-one")
    _put_persona(src, "AGENT.md", "be helpful")
    _put_persona(src, "memory/MEMORY.md", "secret memory")

    r = authed.post(f"/api/agents/{src}/duplicate", json={"name": "bot-copy", "telegram_token": token2}, headers=H)
    assert r.status_code == 202, r.text
    copy = r.json()
    assert copy["model"] == "deepseek-chat" and copy["allow_from"] == ["111", "@someone"]
    assert copy["api_key_masked"] == "••••cdef"  # same LLM key reused
    copy = authed.get(f"/api/agents/{copy['id']}").json()
    assert copy["status"] == "running"
    files = _persona(copy["id"])
    # The persona and memory belong to the agent's user: never copied, even if asked.
    assert not files["AGENT.md"]["exists"] and not files["memory/MEMORY.md"]["exists"]

    r = authed.post(
        f"/api/agents/{src}/duplicate",
        json={"name": "bot-copy2", "telegram_token": T3, "copy_memory": True, "api_key": "sk-other-key-9999"},
        headers=H,
    )
    c2 = r.json()
    assert c2["api_key_masked"] == "••••9999"
    assert not _persona(c2["id"])["memory/MEMORY.md"]["exists"]

    # Same bot token or name as an existing agent is refused.
    r = authed.post(f"/api/agents/{src}/duplicate", json={"name": "bot-x", "telegram_token": token}, headers=H)
    assert r.status_code == 400 and "already used" in r.json()["detail"]
    r = authed.post(f"/api/agents/{src}/duplicate", json={"name": "bot-copy", "telegram_token": T4}, headers=H)
    assert r.status_code == 400 and "already used" in r.json()["detail"]


def test_batch_check_and_create(authed, fake, token, token2, monkeypatch):
    from app.services import agent_service

    names = {token: "SupportBot_1", token2: "Sales-Bot", T3: "x"}  # "x" is too short to use as a name
    monkeypatch.setattr(agent_service, "get_bot_username", lambda t: names.get(t, ""))
    tpl = _create(authed, T4, "template")
    _put_persona(tpl, "SOUL.md", "friendly")

    body = {
        "template_agent_id": tpl,
        "copy_persona": True,
        "name_prefix": "shop",
        "items": [
            {"line": 1, "telegram_token": token},
            {"line": 2, "telegram_token": token2},
            {"line": 3, "telegram_token": T3},
            {"line": 4, "name": "custom-name", "telegram_token": "999999999:AAFifthFakeTokenForTests_abcdefghijklm"},
        ],
    }
    r = authed.post("/api/agents/batch", json={**body, "dry_run": True}, headers=H)
    plan = r.json()
    assert plan["ok"], plan
    assert [i["name"] for i in plan["items"]] == ["supportbot-1", "sales-bot", "shop-1", "custom-name"]
    assert plan["settings"]["model"] == "deepseek-chat" and plan["copied_files"] == []  # no persona copied
    assert "_token" not in str(plan) and token not in r.text
    assert len(authed.get("/api/agents").json()) == 1  # dry run created nothing

    r = authed.post("/api/agents/batch", json=body, headers=H)
    out = r.json()
    assert out["ok"] and len(out["created"]) == 4
    agents = {a["name"]: a for a in authed.get("/api/agents").json()}
    assert set(agents) == {"template", "supportbot-1", "sales-bot", "shop-1", "custom-name"}
    assert all(a["status"] == "running" for a in agents.values())
    assert _persona(agents["shop-1"]["id"])["SOUL.md"]["content"] == "default soul"


def test_batch_errors_create_nothing(authed, fake, token, token2):
    _create(authed, token, "existing")
    body = {
        "provider": "deepseek",
        "model": "deepseek-chat",
        "api_key": "sk-batch-0000",
        "allow_from": ["42"],
        "items": [
            {"line": 1, "telegram_token": token2},
            {"line": 2, "telegram_token": token2},  # duplicate in batch
            {"line": 3, "telegram_token": token},  # used by an existing agent
            {"line": 4, "telegram_token": "garbage"},
            {"line": 5, "name": "existing", "telegram_token": T3},
        ],
    }
    out = authed.post("/api/agents/batch", json=body, headers=H).json()
    assert not out["ok"] and "nothing was created" in out["error"]
    errs = {i["line"]: i["error"] for i in out["items"]}
    assert errs[1] == "" and "twice" in errs[2] and "already used" in errs[3]
    assert "Telegram bot token" in errs[4] and "already used" in errs[5]
    assert [a["name"] for a in authed.get("/api/agents").json()] == ["existing"]

    out = authed.post("/api/agents/batch", json={**body, "api_key": "", "items": body["items"][:1]}, headers=H).json()
    assert not out["ok"] and out["error"] == "API key is required"

    from app.settings import get_settings

    many = [{"telegram_token": f"{100000000 + i}:AAManyFakeTokensForTests_abcdefghijk{i:02d}"} for i in range(get_settings().max_agents)]
    out = authed.post("/api/agents/batch", json={**body, "items": many}, headers=H).json()
    assert not out["ok"] and "limit" in out["error"]


def test_openrouter_balance_skill(authed, fake, token, monkeypatch):
    from app.services import openrouter

    balance = {"v": 8.0}

    def fake_fetch(api_key, management_key=""):
        assert api_key == "sk-1234567890abcdef"
        return {"fetched_at": "t", "key": {"limit": None, "limit_remaining": None}, "error": "",
                "account": {"total_credits": 10.0, "total_usage": 10.0 - balance["v"], "remaining": balance["v"]},
                "remaining": balance["v"], "source": "account credits"}  # fmt: skip

    monkeypatch.setattr(openrouter, "fetch_balance", fake_fetch)
    writes = []
    orig = fake.write_files
    fake.write_files = lambda cid, files: (writes.append(sorted(files)), orig(cid, files))

    aid = authed.post("/api/agents", json=_body(token, provider="openrouter", model="openai/gpt-5.4"), headers=H).json()["id"]
    skill_key = "workspace/skills/openrouter-balance/SKILL.md"
    vol = fake.volume_files["picoclaw-bot-one-data"]
    assert "$8.00" in vol[skill_key].decode()  # written right after creation

    r = authed.get(f"/api/agents/{aid}/balance").json()
    assert r["applicable"] and r["remaining"] == 8.0
    n = sum(skill_key in w for w in writes)
    authed.get(f"/api/agents/{aid}/balance?refresh=1")
    assert sum(skill_key in w for w in writes) == n  # unchanged balance -> no rewrite
    balance["v"] = 7.25
    authed.get(f"/api/agents/{aid}/balance?refresh=1")
    assert sum(skill_key in w for w in writes) == n + 1 and "$7.25" in vol[skill_key].decode()

    # Management key is stored as a secret and never returned.
    r = authed.patch(f"/api/agents/{aid}", json={"openrouter_management_key": "sk-or-mgmt-secret"}, headers=H)
    assert r.json()["has_openrouter_management_key"] and "sk-or-mgmt-secret" not in r.text

    # Switching away from OpenRouter removes the skill.
    r = authed.patch(f"/api/agents/{aid}", json={"provider": "deepseek", "model": "deepseek-chat"}, headers=H)
    assert r.status_code == 200
    assert skill_key not in vol
    assert authed.get(f"/api/agents/{aid}/balance").json() == {"applicable": False}


def test_docker_unreachable_gives_clear_503(monkeypatch):
    from docker.errors import DockerException

    from app.api import routes

    routes._docker = None

    def boom():
        raise DockerException("Error while fetching server API version: connection refused")

    monkeypatch.setattr(routes, "DockerService", boom)
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        c.post("/api/login", json={"username": "admin", "password": "correct-horse-battery"})
        r = c.get("/api/agents")
        assert r.status_code == 503 and "can't reach Docker" in r.json()["detail"]


def test_agent_without_telegram(authed, fake, token):
    body = {"name": "web-only", "provider": "deepseek", "model": "deepseek-chat", "api_key": "sk-1234567890abcdef"}
    r = authed.post("/api/agents", json=body, headers=H)
    assert r.status_code == 202, r.text
    a = r.json()
    assert not a["telegram_enabled"] and a["chat_enabled"] and a["telegram_token_masked"] == ""
    cfg = json.loads(fake.files[[c for c, v in fake.containers.items() if v["agent_id"] == a["id"]][0]]["config.json"])
    assert list(cfg["channel_list"]) == ["pico"] and cfg["channel_list"]["pico"]["settings"]["token"]
    assert authed.get(f"/api/agents/{a['id']}").json()["status"] == "running"

    # A second web-only agent doesn't clash on the (unique) token-hash column.
    r = authed.post("/api/agents", json={**body, "name": "web-only-2"}, headers=H)
    assert r.status_code == 202, r.text

    # Connect a bot later: allowed users become required.
    r = authed.patch(f"/api/agents/{a['id']}", json={"telegram_token": token}, headers=H)
    assert r.status_code == 400 and "allowed" in r.json()["detail"]
    r = authed.patch(f"/api/agents/{a['id']}", json={"telegram_token": token, "allow_from": ["42"]}, headers=H)
    assert r.status_code == 200 and r.json()["telegram_enabled"]
    cid = [c for c, v in fake.containers.items() if v["agent_id"] == a["id"]][0]
    assert set(json.loads(fake.files[cid]["config.json"])["channel_list"]) == {"telegram", "pico"}

    # ...and disconnect it again; the token is free for another agent afterwards.
    r = authed.patch(f"/api/agents/{a['id']}", json={"remove_telegram": True}, headers=H)
    assert r.status_code == 200 and not r.json()["telegram_enabled"]
    assert list(json.loads(fake.files[cid]["config.json"])["channel_list"]) == ["pico"]
    r = authed.post("/api/agents", json=_body(token, name="takes-token"), headers=H)
    assert r.status_code == 202, r.text


def test_batch_and_duplicate_without_telegram(authed, fake, token):
    out = authed.post(
        "/api/agents/batch",
        json={
            "provider": "deepseek", "model": "deepseek-chat", "api_key": "sk-batch-0000",
            "items": [{"line": 1, "name": "helper-a"}, {"line": 2}],
        },
        headers=H,
    ).json()  # fmt: skip
    assert out["ok"], out
    assert [i["name"] for i in out["items"]] == ["helper-a", "agent-1"]
    a = next(x for x in authed.get("/api/agents").json() if x["name"] == "helper-a")
    assert not a["telegram_enabled"] and a["chat_enabled"]
    r = authed.post(f"/api/agents/{a['id']}/duplicate", json={"name": "helper-b"}, headers=H)
    assert r.status_code == 202 and not r.json()["telegram_enabled"]

    # Mixing in a Telegram line requires allowed users again.
    out = authed.post(
        "/api/agents/batch",
        json={"provider": "deepseek", "model": "deepseek-chat", "api_key": "sk-x0000",
              "items": [{"name": "c-one"}, {"telegram_token": token}]},
        headers=H,
    ).json()  # fmt: skip
    assert not out["ok"] and "allowed" in out["error"].lower()


@pytest.fixture
def netlify_fake(monkeypatch):
    import sys

    sys.path.insert(0, "tests")
    from fake_netlify import FakeNetlify

    from app.settings import get_settings

    f = FakeNetlify()
    monkeypatch.setattr(get_settings(), "netlify_api_base", f.url)
    yield f
    f.close()


def _write_site(fake, agent_name, files):
    vol = fake.volume_files[f"picoclaw-{agent_name}-data"]
    for k, v in files.items():
        vol[f"workspace/site/{k}"] = v


def test_publish_site_to_netlify(authed, fake, netlify_fake, token):
    from fake_netlify import GOOD_TOKEN

    aid = _create(authed, token, "bot-one")
    r = _publish(aid)
    assert r.status_code == 400 and "Netlify token" in r.json()["detail"]

    r = authed.put("/api/settings/netlify", json={"token": "wrong", "prefix": "me"}, headers=H)
    assert r.status_code == 400 and "rejected" in r.json()["detail"]
    r = authed.put("/api/settings/netlify", json={"token": GOOD_TOKEN, "prefix": "me"}, headers=H)
    assert r.status_code == 200 and r.json()["account"] == {"name": "Test User"} and GOOD_TOKEN not in r.text

    r = _publish(aid)
    assert r.status_code == 400 and "no site/ folder" in r.json()["detail"]
    _write_site(fake, "bot-one", {"about.html": b"<p>about</p>"})
    r = _publish(aid)
    assert r.status_code == 400 and "index.html is missing" in r.json()["detail"]

    _write_site(fake, "bot-one", {"index.html": b"<h1>Hi</h1>", "css/style.css": b"h1{}"})
    st = authed.get(f"/api/agents/{aid}/site").json()
    assert st["configured"] and st["has_index"] and st["files"] == 3 and st["published"] is None

    r = _publish(aid)
    assert r.status_code == 200, r.text
    pub = r.json()["published"]
    assert pub["url"] == "https://me-bot-one.netlify.app" and pub["files"] == 3
    (site,) = netlify_fake.sites.values()
    assert site["files"] == {"index.html": b"<h1>Hi</h1>", "css/style.css": b"h1{}", "about.html": b"<p>about</p>"}
    skill = fake.volume_files["picoclaw-bot-one-data"]["workspace/skills/website/SKILL.md"].decode()
    assert "live at https://me-bot-one.netlify.app" in skill  # the agent knows its address

    assert sorted(netlify_fake.uploads) == ["/about.html", "/css/style.css", "/index.html"]

    # Republish: same Netlify site, new deploy; only the changed file is uploaded.
    netlify_fake.uploads.clear()
    _write_site(fake, "bot-one", {"index.html": b"<h1>v2</h1>"})
    _publish(aid)
    assert len(netlify_fake.sites) == 1 and len(netlify_fake.deploys) == 2
    assert netlify_fake.uploads == ["/index.html"]
    assert next(iter(netlify_fake.sites.values()))["files"]["index.html"] == b"<h1>v2</h1>"

    # Deleted on Netlify's side: the next publish creates a new site.
    netlify_fake.sites.clear()
    r = _publish(aid)
    assert r.status_code == 200 and len(netlify_fake.sites) == 1

    r = authed.post(f"/api/agents/{aid}/site/unpublish", headers=H)
    assert r.status_code == 200 and r.json()["published"] is None and netlify_fake.sites == {}
    skill = fake.volume_files["picoclaw-bot-one-data"]["workspace/skills/website/SKILL.md"].decode()
    assert "not published yet" in skill


def test_site_name_taken_and_delete_agent_removes_site(authed, fake, netlify_fake, token):
    from fake_netlify import GOOD_TOKEN

    authed.put("/api/settings/netlify", json={"token": GOOD_TOKEN, "prefix": "me"}, headers=H)
    aid = _create(authed, token, "taken-agent")  # me-taken-agent belongs to someone else
    _write_site(fake, "taken-agent", {"index.html": b"<h1>x</h1>"})
    pub = _publish(aid).json()["published"]
    assert pub["site_name"] == "me-taken-agent-2"
    assert len(netlify_fake.sites) == 1
    authed.delete(f"/api/agents/{aid}", headers=H)
    assert netlify_fake.sites == {}  # deleting the agent removes its website


def test_collect_files_skips_links_and_unsafe_paths():
    import io
    import tarfile

    from app.services.netlify import NetlifyError, collect_files

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for name, data in {"site/index.html": b"hi", "site/a/b.txt": b"b"}.items():
            i = tarfile.TarInfo(name)
            i.size = len(data)
            tar.addfile(i, io.BytesIO(data))
        link = tarfile.TarInfo("site/secrets")
        link.type, link.linkname = tarfile.SYMTYPE, "/root/.picoclaw/config.json"
        tar.addfile(link)
        evil = tarfile.TarInfo("site/../config.json")
        evil.size = 1
        tar.addfile(evil, io.BytesIO(b"x"))
    files, info = collect_files(buf.getvalue(), max_files=100, max_bytes=10_000)
    assert files == {"index.html": b"hi", "a/b.txt": b"b"}
    assert info["has_index"] and len(info["skipped"]) == 2
    with pytest.raises(NetlifyError, match="too large"):
        collect_files(buf.getvalue(), max_files=100, max_bytes=2)


def test_html_problem_detection():
    from app.services.netlify import html_problem

    assert html_problem(b"<!DOCTYPE html><html><body>hi</body></html>") == ""
    assert html_problem("\ufeff<html><body>x</body></html>".encode()) == ""
    assert "code fence" in html_problem(b"```html\n<html></html>\n```")
    assert "escaped" in html_problem(b"&lt;!DOCTYPE html&gt;&lt;html&gt;")
    assert "does not look like HTML" in html_problem(b"Just some text about my bakery")


def test_publish_checks_html_and_reports_wrong_content_type(authed, fake, netlify_fake, token, monkeypatch):
    import httpx

    from app.services import netlify
    from app.settings import get_settings
    from fake_netlify import GOOD_TOKEN

    authed.put("/api/settings/netlify", json={"token": GOOD_TOKEN, "prefix": "me"}, headers=H)
    aid = _create(authed, token, "bot-one")
    _write_site(fake, "bot-one", {"index.html": b"```html\n<h1>Hi</h1>\n```"})
    r = _publish(aid)
    assert r.status_code == 400 and "code fence" in r.json()["detail"] and netlify_fake.uploads == []

    _write_site(fake, "bot-one", {"index.html": b"<h1>Hi</h1>"})
    monkeypatch.setattr(get_settings(), "site_verify", True)
    monkeypatch.setattr(
        netlify.httpx, "get", lambda url, **kw: httpx.Response(200, headers={"content-type": "text/plain"}, text="<h1>Hi</h1>")
    )
    r = _publish(aid)
    assert r.status_code == 200 and "instead of HTML" in r.json()["warning"]

def test_publish_warns_when_netlify_project_is_private(authed, fake, netlify_fake, token, monkeypatch):
    import httpx

    from app.services import netlify
    from app.settings import get_settings
    from fake_netlify import GOOD_TOKEN

    authed.put("/api/settings/netlify", json={"token": GOOD_TOKEN, "prefix": "me"}, headers=H)
    aid = _create(authed, token, "bot-one")
    _write_site(fake, "bot-one", {"index.html": b"<h1>Hi</h1>"})
    monkeypatch.setattr(get_settings(), "site_verify", True)
    monkeypatch.setattr(netlify.httpx, "get", lambda url, **kw: httpx.Response(401, request=httpx.Request("GET", url)))
    r = _publish(aid)
    assert r.status_code == 200
    w = r.json()["warning"]
    assert "private on Netlify" in w and "Project visibility > Public" in w


def test_python_toggle_through_the_api(authed, fake, token, monkeypatch):
    from app.services import sandbox

    monkeypatch.setattr(sandbox, "ensure_image_in_background", lambda: None)
    aid = _create(authed, token)
    a = authed.get(f"/api/agents/{aid}").json()
    assert a["python"] is False and a["self_publish"] is True
    r = authed.post(f"/api/agents/{aid}/tools/python", json={"enabled": True}, headers=H)
    assert r.status_code == 200 and r.json()["python"] is True and r.json()["self_publish"] is True
    # Publishing off keeps Python (and the agent's connection to the manager's tools).
    r = authed.post(f"/api/agents/{aid}/site/self-publish", json={"enabled": False}, headers=H)
    assert r.json()["python"] is True and r.json()["self_publish"] is False
    r = authed.post(f"/api/agents/{aid}/tools/python", json={"enabled": False}, headers=H)
    assert r.json()["python"] is False and r.json()["self_publish"] is False
    assert authed.get("/api/sandbox/status").status_code == 200
