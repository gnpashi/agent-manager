"""User portal: sign-up, approval, one agent per user, and isolation."""

import pytest
from fastapi.testclient import TestClient
from test_api import H, FakeDocker, _body

from app.api import routes
from app.main import create_app
from app.portal_main import create_portal_app

T2 = "987654321:AAAnotherFakeTokenForTests_abcdefghijk"


@pytest.fixture
def env(token):
    from app.api import portal

    portal._hits.clear()
    fake = FakeDocker()
    routes._docker = fake
    with TestClient(create_app()) as admin, TestClient(create_portal_app()) as user:
        assert admin.post("/api/login", json={"username": "admin", "password": "correct-horse-battery"}).status_code == 200
        yield admin, user, fake
        for u in admin.get("/api/users").json():
            admin.delete(f"/api/users/{u['id']}", headers=H)
        for a in admin.get("/api/agents").json():
            admin.delete(f"/api/agents/{a['id']}", headers=H)
    routes._docker = None


def _signup(user, email="dana@example.com", password="s3cret-pass"):
    return user.post("/api/portal/register", json={"email": email, "name": "Dana", "password": password}, headers=H)


def _login(user, email="dana@example.com", password="s3cret-pass"):
    return user.post("/api/portal/login", json={"email": email, "password": password}, headers=H)


def test_signup_approval_and_assignment(env, token):
    admin, user, fake = env
    assert _signup(user, email="not-an-email").status_code == 400
    assert _signup(user, password="short").status_code == 400
    assert _signup(user).json() == {"status": "pending"}
    assert _signup(user).json() == {"status": "pending"}  # same answer: doesn't reveal the account exists

    assert _login(user, password="wrong-pass").status_code == 401
    me = _login(user).json()
    assert me["status"] == "pending" and me["agent"] is None

    users = admin.get("/api/users").json()
    assert [u["email"] for u in users] == ["dana@example.com"] and users[0]["status"] == "pending"
    uid = users[0]["id"]

    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    r = admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": aid}, headers=H)
    assert r.status_code == 200 and r.json()["agent_name"] == "dana-bot"

    me = user.get("/api/portal/me").json()
    assert me["status"] == "approved" and me["agent"]["id"] == aid and me["agent"]["chat_enabled"]
    assert set(me["agent"]) == {"id", "name", "description", "status", "chat_enabled"}  # no keys, tokens, config

    # One user per agent.
    _signup(user, email="eve@example.com")
    eve = next(u for u in admin.get("/api/users").json() if u["email"] == "eve@example.com")
    r = admin.patch(f"/api/users/{eve['id']}", json={"status": "approved", "agent_id": aid}, headers=H)
    assert r.status_code == 409 and "already assigned" in r.json()["detail"]

    # Deleting the agent unassigns it.
    admin.delete(f"/api/agents/{aid}", headers=H)
    assert user.get("/api/portal/me").json()["agent"] is None


def test_user_isolation(env, token):
    admin, user, fake = env
    from app.db import session_factory
    from app.models import ChatMessage

    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    mine = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    other = admin.post("/api/agents", json=_body(T2, name="other-bot"), headers=H).json()["id"]

    # Before approval: no chat access at all.
    _login(user)
    assert user.get(f"/api/agents/{mine}/chat/sessions").status_code == 404
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": mine}, headers=H)
    prefix = user.get("/api/portal/me").json()["session_prefix"]

    db = session_factory()()
    for sid, text in [("web", "admin's private chat"), (f"{prefix}main", "my chat")]:
        db.add(ChatMessage(agent_id=mine, session_id=sid, message_id=f"m-{sid}", role="user", content=text))
    db.commit()
    db.close()

    sessions = user.get(f"/api/agents/{mine}/chat/sessions").json()
    assert [s["title"] for s in sessions] == ["my chat"]  # the admin's conversation is not listed
    assert user.get(f"/api/agents/{mine}/chat/history?session_id=web").status_code == 404
    assert user.get(f"/api/agents/{mine}/chat/history?session_id={prefix}main").json()[0]["content"] == "my chat"

    # Someone else's agent: indistinguishable from a missing one.
    assert user.get(f"/api/agents/{other}/chat/sessions").status_code == 404
    assert user.get(f"/api/agents/{other}/chat/files/abcdef123456-x.txt").status_code == 404

    # Files: uploads go to uploads/; only uploads/ can be downloaded (not config, memory, persona).
    r = user.post(f"/api/agents/{mine}/files/upload?filename=notes.txt", content=b"hi", headers=H)
    assert r.status_code == 200 and r.json()["path"] == "uploads/notes.txt"
    assert user.get(f"/api/agents/{mine}/files/download?path=uploads/notes.txt").content == b"hi"
    for path in ["config.json", "../config.json", "SOUL.md", "uploads/../SOUL.md", "memory/MEMORY.md"]:
        assert user.get(f"/api/agents/{mine}/files/download?path={path}").status_code == 404, path

    # CSRF header required for state changes.
    assert user.post(f"/api/agents/{mine}/files/upload?filename=x.txt", content=b"x").status_code == 403

    # WebSocket: other people's sessions and unauthenticated clients are refused.
    from starlette.websockets import WebSocketDisconnect

    for sid in ["web", f"{prefix}x/../web"]:
        with pytest.raises(WebSocketDisconnect) as e:
            with user.websocket_connect(f"/api/agents/{mine}/chat/ws?session_id={sid}") as ws:
                ws.receive_text()
        assert e.value.code == 4401
    anon = TestClient(create_portal_app())
    with pytest.raises(WebSocketDisconnect):
        with anon.websocket_connect(f"/api/agents/{mine}/chat/ws?session_id={prefix}main") as ws:
            ws.receive_text()


def test_portal_has_no_admin_api(env, token, tmp_path, monkeypatch):
    admin, user, fake = env
    # With a frontend present, unknown /api paths must still be 404 (not the HTML shell).
    from app.settings import get_settings

    (tmp_path / "assets").mkdir()
    (tmp_path / "index.html").write_text("<html><head><title>Agent Manager</title></head></html>")
    monkeypatch.setattr(get_settings(), "frontend_dist", str(tmp_path))
    user = TestClient(create_portal_app())
    aid = admin.post("/api/agents", json=_body(token, name="some-bot"), headers=H).json()["id"]
    _signup(user)
    _login(user)
    assert "window.__PORTAL__ = true" in user.get("/").text  # the shell is still served for pages
    for method, path in [
        ("GET", "/api/agents"),
        ("GET", f"/api/agents/{aid}"),
        ("POST", f"/api/agents/{aid}/stop"),
        ("DELETE", f"/api/agents/{aid}"),
        ("GET", "/api/users"),
        ("GET", "/api/backups"),
        ("GET", "/api/settings/alerts"),
        ("POST", "/api/login"),
        ("GET", f"/api/agents/{aid}/files"),
        ("GET", f"/api/agents/{aid}/persona"),
    ]:
        r = user.request(method, path, headers=H)
        assert r.status_code in (404, 405), (method, path, r.status_code)
    # The admin session cookie is not valid on the portal and vice versa.
    assert user.get("/api/portal/me").status_code == 200
    assert admin.get("/api/portal/me").status_code == 404


def test_password_reset_and_disable_end_sessions(env, token):
    admin, user, fake = env
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved"}, headers=H)
    _login(user)
    assert user.get("/api/portal/me").status_code == 200

    assert admin.put(f"/api/users/{uid}/password", json={"password": "new-password-1"}, headers=H).status_code == 200
    assert user.get("/api/portal/me").status_code == 401  # old session is gone
    assert _login(user).status_code == 401
    assert _login(user, password="new-password-1").status_code == 200

    admin.patch(f"/api/users/{uid}", json={"status": "disabled"}, headers=H)
    assert user.get("/api/portal/me").status_code == 401
    assert _login(user, password="new-password-1").status_code == 403


def test_login_rate_limit(env):
    admin, user, fake = env
    _signup(user)
    codes = [_login(user, password=f"wrong-{i}").status_code for i in range(10)]
    assert codes[:8] == [401] * 8 and codes[8:] == [429, 429]


def test_user_with_several_agents(env, token):
    admin, user, fake = env
    a1 = admin.post("/api/agents", json=_body(token, name="home-bot"), headers=H).json()["id"]
    a2 = admin.post("/api/agents", json=_body(T2, name="work-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    r = admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [a2, a1]}, headers=H)
    assert [a["name"] for a in r.json()["agents"]] == ["home-bot", "work-bot"]
    _login(user)
    me = user.get("/api/portal/me").json()
    assert [a["name"] for a in me["agents"]] == ["home-bot", "work-bot"]
    prefix = me["session_prefix"]
    for aid in (a1, a2):
        assert user.get(f"/api/agents/{aid}/chat/history?session_id={prefix}main").status_code == 200

    # Another user can't get an agent that's taken.
    _signup(user, email="eve@example.com")
    eve = next(u for u in admin.get("/api/users").json() if u["email"] == "eve@example.com")
    assert admin.patch(f"/api/users/{eve['id']}", json={"agent_ids": [a1]}, headers=H).status_code == 409

    # Removing one agent from the user takes away access to it only.
    admin.patch(f"/api/users/{uid}", json={"agent_ids": [a1]}, headers=H)
    assert user.get(f"/api/agents/{a2}/chat/history?session_id={prefix}main").status_code == 404
    assert user.get(f"/api/agents/{a1}/chat/history?session_id={prefix}main").status_code == 200
    assert admin.patch(f"/api/users/{eve['id']}", json={"agent_ids": [a2]}, headers=H).status_code == 200


def test_old_single_agent_assignments_are_migrated(env, token):
    admin, user, fake = env
    from app.db import _migrate_owners, session_factory
    from app.models import AgentOwner, User

    aid = admin.post("/api/agents", json=_body(token, name="old-bot"), headers=H).json()["id"]
    _signup(user)
    db = session_factory()()
    u = db.query(User).one()
    u.agent_id, u.status = aid, "approved"  # as stored by an older version
    db.commit()
    db.close()
    _migrate_owners()
    db = session_factory()()
    assert db.get(AgentOwner, aid).user_id == u.id and db.get(User, u.id).agent_id is None
    db.close()
    _login(user)
    assert [a["id"] for a in user.get("/api/portal/me").json()["agents"]] == [aid]
