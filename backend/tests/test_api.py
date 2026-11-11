"""API tests with Docker replaced by an in-memory fake."""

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

    def ensure_network(self): ...
    def ensure_image(self, image): ...

    def create_volume(self, name, agent_id):
        self.volumes.add(name)

    def remove_volume(self, name):
        self.volumes.discard(name)

    def run_onboard(self, *a):
        return "ok"

    def create_agent_container(self, *, agent_id, name, **kw):
        cid = f"cid-{name}"
        self.containers[cid] = {"status": "created", "agent_id": agent_id}
        return cid

    def write_files(self, cid, files):
        self.files[cid] = files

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
        return self.containers[cid]["status"] == "running", "running/healthy"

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
