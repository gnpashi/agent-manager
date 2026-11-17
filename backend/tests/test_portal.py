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

    # Files: the workspace is the user's (their persona and memory too), but not
    # the config with the keys (outside the workspace) or the manager's skills.
    r = user.post(f"/api/agents/{mine}/files/upload?filename=notes.txt", content=b"hi", headers=H)
    assert r.status_code == 200 and r.json()["path"] == "uploads/notes.txt"
    assert user.get(f"/api/agents/{mine}/files/download?path=uploads/notes.txt").content == b"hi"
    assert user.get(f"/api/agents/{mine}/files/download?path=SOUL.md").status_code == 200
    for path in ["config.json", "../config.json", "uploads/../../config.json", "skills/website/SKILL.md"]:
        assert user.get(f"/api/agents/{mine}/files/download?path={path}").status_code in (400, 404), path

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


def test_backup_restores_chats_users_and_owners(env, token):
    """Chats, conversation names, chat files, the portal user and which agent
    is theirs all come back from a backup."""
    import os

    from app.services import chat

    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user)
    prefix = user.get("/api/portal/me").json()["session_prefix"]
    sid = f"{prefix}main"
    stored = "abcdef123456-report.txt"
    with open(os.path.join(chat.chat_files_dir(aid), stored), "w") as f:
        f.write("the report")
    chat.record(aid, sid, "message.create", {"message_id": "q1", "content": "make me a report"}, "user")
    chat.record(aid, sid, "message.create", {"message_id": "a1", "content": "here it is",
                "attachments": [{"url": f"api/agents/{aid}/chat/files/{stored}", "filename": "report.txt"}]})  # fmt: skip
    chat.rename_session(aid, sid, "Reports")

    name = admin.post("/api/backups", headers=H).json()["name"]
    admin.delete(f"/api/agents/{aid}", headers=H)
    admin.delete(f"/api/users/{uid}", headers=H)
    assert admin.get("/api/users").json() == []

    r = admin.post(f"/api/backups/{name}/restore", json={}, headers=H)
    assert r.json()["restored"] == ["dana-bot"], r.text
    new_aid = admin.get("/api/agents").json()[0]["id"]
    users = admin.get("/api/users").json()
    assert [u["email"] for u in users] == ["dana@example.com"] and users[0]["agents"][0]["name"] == "dana-bot"

    _login(user)  # the same password still works
    hist = user.get(f"/api/agents/{new_aid}/chat/history?session_id={sid}").json()
    assert [m["content"] for m in hist] == ["make me a report", "here it is"]
    att = hist[1]["attachments"][0]
    assert att["url"] == f"api/agents/{new_aid}/chat/files/{stored}"
    assert user.get(f"/{att['url']}").content == b"the report"
    assert user.get(f"/api/agents/{new_aid}/chat/sessions").json()[0]["title"] == "Reports"


def test_my_space_files_memory_and_website(env, token):
    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user)
    from app.db import session_factory
    from app.models import Agent

    db = session_factory()()
    cid = db.get(Agent, aid).container_id
    db.close()
    for path, data in {"notes/plan.md": b"plan", "skills/openrouter-balance/SKILL.md": b"$12 left",
                       "memory/202611/20261117.md": b"met Dana", "site/index.html": b"<h1>hi</h1>"}.items():  # fmt: skip
        fake.write_file(cid, f"/root/.picoclaw/workspace/{path}", data)

    # Files: the whole workspace except what the manager maintains (skills/).
    paths = {f["path"] for f in user.get(f"/api/agents/{aid}/files").json()}
    assert {"notes/plan.md", "SOUL.md", "site/index.html", "memory/202611/20261117.md"} <= paths
    assert not any(p.startswith("skills/") for p in paths)
    assert user.get(f"/api/agents/{aid}/files/download?path=notes/plan.md").content == b"plan"
    for bad in ["skills/openrouter-balance/SKILL.md", "../config.json", "notes/../../config.json"]:
        assert user.get(f"/api/agents/{aid}/files/download?path={bad}").status_code in (400, 404), bad
    assert user.delete(f"/api/agents/{aid}/files?path=SOUL.md", headers=H).status_code == 400  # cleared in Memory instead
    assert user.delete(f"/api/agents/{aid}/files?path=notes/plan.md", headers=H).status_code == 204
    events = admin.get(f"/api/events?agent_id={aid}").json()
    assert not any("plan.md" in (e.get("details") or "") for e in events)  # the admin doesn't learn file names

    # Memory: read, edit, forget.
    m = user.get(f"/api/agents/{aid}/memory").json()
    assert {f["name"] for f in m["files"]} >= {"USER.md", "memory/MEMORY.md", "SOUL.md"}
    assert [n["path"] for n in m["notes"]] == ["memory/202611/20261117.md"]
    assert user.put(f"/api/agents/{aid}/memory/USER.md", json={"content": "Dana, likes tea"}, headers=H).status_code == 200
    assert user.put(f"/api/agents/{aid}/memory/config.json", json={"content": "x"}, headers=H).status_code == 404
    files = {f["name"]: f for f in user.get(f"/api/agents/{aid}/memory").json()["files"]}
    assert files["USER.md"]["content"] == "Dana, likes tea"
    assert user.post(f"/api/agents/{aid}/memory/clear", headers=H).status_code == 200
    m = user.get(f"/api/agents/{aid}/memory").json()
    files = {f["name"]: f for f in m["files"]}
    assert files["USER.md"]["content"] == "" and m["notes"] == [] and files["SOUL.md"]["content"] == "default soul"

    # Website status (publishing itself is tested with Netlify elsewhere).
    st = user.get(f"/api/agents/{aid}/site").json()
    assert st["has_index"] and st["files"] == 1 and st["published"] is None

    # Someone else's agent: nothing.
    other = admin.post("/api/agents", json=_body(T2, name="other-bot"), headers=H).json()["id"]
    for path in [f"/api/agents/{other}/files", f"/api/agents/{other}/memory", f"/api/agents/{other}/site"]:
        assert user.get(path).status_code == 404, path


def test_usage_report_and_daily_limit(env, token):
    import asyncio
    import json as _json

    from app.services import chat, usage

    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user)
    prefix = user.get("/api/portal/me").json()["session_prefix"]
    for i in range(3):
        chat.record(aid, f"{prefix}main", "message.create", {"message_id": f"q{i}", "content": f"question {i}"}, "user")
        chat.record(aid, f"{prefix}main", "message.create", {"message_id": f"a{i}", "content": "answer"})

    rep = admin.get("/api/usage").json()
    a = rep["agents"][0]
    assert a["name"] == "dana-bot" and a["owner"] == "dana@example.com" and a["messages"] == {"today": 3, "week": 3, "month": 3}
    assert "question" not in _json.dumps(rep)  # counts only, never content
    u = rep["users"][0]
    assert u["agents"] == ["dana-bot"] and u["messages"]["today"] == 3 and u["limit"] is None and rep["default_limit"] == 0

    # Limits: a default for everyone, and per user.
    rep = admin.put("/api/usage/limits", json={"default_limit": 10, "users": {uid: 3}}, headers=H).json()
    assert rep["default_limit"] == 10 and rep["users"][0]["limit"] == 3
    assert usage.quota_left(aid, f"{prefix}main") == (False, 3)
    assert usage.quota_left(aid, "web-x") == (True, 0)  # not a portal conversation
    assert user.post(f"/api/agents/{aid}/chat/voice", content=b"x", headers={**H, "Content-Type": "audio/webm"}).status_code == 429

    # The hub refuses the message before it reaches the agent.
    class B:
        def __init__(self):
            self.got = []

        async def send_text(self, text):
            self.got.append(_json.loads(text))

    hub = chat.ChatHub(lambda _: (_ for _ in ()).throw(chat.ChatUnavailable("x")), None, allow_send=usage.quota_left)

    async def run():
        s = chat._Session(aid, f"{prefix}main")
        b = B()
        s.browsers.add(b)
        await hub.from_browser(s, _json.dumps({"type": "message.send", "id": "q9", "payload": {"content": "one more"}}), b)
        return b.got

    got = asyncio.run(run())
    assert got == [{"type": "quota", "payload": {"message_id": "q9", "limit": 3}}]
    assert not any(h["message_id"] == "q9" for h in chat.history(aid, f"{prefix}main"))

    admin.put("/api/usage/limits", json={"default_limit": 0, "users": {uid: None}}, headers=H)
    assert usage.quota_left(aid, f"{prefix}main") == (True, 0)


def test_invite_links(env, token, monkeypatch):
    """An invite link approves the user and creates their own agent with the
    chosen settings; when expired or used up it's an ordinary sign-up."""
    from datetime import datetime, timedelta, timezone

    from app.db import session_factory
    from app.models import Invite

    admin, user, fake = env
    tpl = admin.post("/api/agents", json=_body(token, name="template-bot"), headers=H).json()["id"]
    assert admin.post("/api/invites", json={"max_agents": 2}, headers=H).status_code == 400  # no model or key
    r = admin.post("/api/invites", headers=H, json={
        "label": "Course", "max_agents": 2, "expires_days": 7, "template_agent_id": tpl,
        "settings": {"name_prefix": "course", "welcome": "Welcome to the course!", "starters": ["What's on today?"], "self_publish": False},
    })  # fmt: skip
    assert r.status_code == 200, r.text
    inv = r.json()
    assert inv["state"] == "active" and inv["used"] == 0 and inv["api_key_masked"].startswith("••••")
    tok = inv["link"].split("invite=")[1]
    assert admin.put("/api/invites/portal-url", json={"url": "https://chat.example.com/"}, headers=H).json() == {"portal_url": "https://chat.example.com"}
    assert admin.get("/api/invites").json()["invites"][0]["link"] == f"https://chat.example.com/?invite={tok}"

    assert user.get(f"/api/portal/invite/{tok}").json() == {"valid": True}
    assert user.get("/api/portal/invite/nope").json() == {"valid": False}

    def signup(email):
        return user.post("/api/portal/register", headers=H, json={"email": email, "password": "s3cret-pass", "invite": tok}).json()

    assert signup("dana@example.com") == {"status": "approved", "invite": "used"}
    _login(user, "dana@example.com")
    me = user.get("/api/portal/me").json()
    assert me["status"] == "approved" and len(me["agents"]) == 1
    agent = me["agents"][0]
    assert agent["name"].startswith("course-dana-") and agent["status"] == "running"  # provisioned in the background
    full = admin.get(f"/api/agents/{agent['id']}").json()
    assert full["model"] == "deepseek-chat" and full["api_key_masked"] == "••••cdef" and not full["self_publish"]
    assert user.get(f"/api/agents/{agent['id']}/chat/intro").json() == {"welcome": "Welcome to the course!", "starters": ["What's on today?"]}

    assert signup("eve@example.com")["status"] == "approved"
    # Used up: a third person signs up normally and waits for approval.
    assert user.get(f"/api/portal/invite/{tok}").json() == {"valid": False}
    assert signup("finn@example.com") == {"status": "pending", "invite": "invalid"}
    rows = {u["email"]: u for u in admin.get("/api/users").json()}
    assert rows["finn@example.com"]["status"] == "pending" and rows["finn@example.com"]["agents"] == []
    assert admin.get("/api/invites").json()["invites"][0]["state"] == "used up"

    # More places, then expiry and disabling also close it.
    assert admin.patch(f"/api/invites/{inv['id']}", json={"max_agents": 1}, headers=H).status_code == 400  # 2 already used
    admin.patch(f"/api/invites/{inv['id']}", json={"max_agents": 5}, headers=H)
    assert user.get(f"/api/portal/invite/{tok}").json() == {"valid": True}
    db = session_factory()()
    db.get(Invite, inv["id"]).expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
    db.commit()
    db.close()
    assert signup("gil@example.com") == {"status": "pending", "invite": "invalid"}
    assert admin.get("/api/invites").json()["invites"][0]["state"] == "expired"
    admin.patch(f"/api/invites/{inv['id']}", json={"expires_days": 0, "disabled": True}, headers=H)
    assert admin.get("/api/invites").json()["invites"][0]["state"] == "disabled"
    assert admin.delete(f"/api/invites/{inv['id']}", headers=H).status_code == 204
    assert admin.get("/api/invites").json()["invites"] == []
    assert user.get("/api/invites").status_code == 404  # admin only


def test_invite_tools(env, token, monkeypatch):
    from app.services import sandbox

    monkeypatch.setattr(sandbox, "ensure_image_in_background", lambda: None)
    admin, user, fake = env
    tpl = admin.post("/api/agents", json=_body(token, name="template-bot"), headers=H).json()["id"]
    inv = admin.post("/api/invites", headers=H, json={
        "max_agents": 2, "template_agent_id": tpl,
        "settings": {"exec_enabled": True, "python": True, "self_publish": False},
    }).json()  # fmt: skip
    assert inv["settings"]["exec_enabled"] is True and inv["settings"]["python"] is True
    tok = inv["link"].split("invite=")[1]
    user.post("/api/portal/register", headers=H, json={"email": "dana@example.com", "password": "s3cret-pass", "invite": tok})
    _login(user, "dana@example.com")
    aid = user.get("/api/portal/me").json()["agents"][0]["id"]
    a = admin.get(f"/api/agents/{aid}").json()
    assert a["exec_enabled"] is True and a["python"] is True and a["self_publish"] is False

    # Unchecked boxes win over the template agent's settings.
    inv2 = admin.post("/api/invites", headers=H, json={"max_agents": 1, "template_agent_id": tpl,
                                                       "settings": {"exec_enabled": False, "python": False}}).json()  # fmt: skip
    assert inv2["settings"]["exec_enabled"] is False and inv2["settings"]["python"] is False
