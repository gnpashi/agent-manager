"""The MCP server agents use to publish their own website, and self-healing."""

import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from test_api import H, FakeDocker, _body

from app.api import mcp, routes
from app.main import create_app


@pytest.fixture
def env(token, monkeypatch):
    import sys

    sys.path.insert(0, "tests")
    from fake_netlify import GOOD_TOKEN, FakeNetlify

    from app.settings import get_settings

    nf = FakeNetlify()
    monkeypatch.setattr(get_settings(), "netlify_api_base", nf.url)
    mcp._publishes.clear()
    fake = FakeDocker()
    routes._docker = fake
    with TestClient(create_app()) as c:
        c.post("/api/login", json={"username": "admin", "password": "correct-horse-battery"})
        c.put("/api/settings/netlify", json={"token": GOOD_TOKEN, "prefix": "me"}, headers=H)
        a = c.post("/api/agents", json=_body(token, name="site-bot"), headers=H).json()
        cid = next(k for k, v in fake.containers.items() if v["agent_id"] == a["id"])
        cfg = json.loads(fake.files[cid]["config.json"])
        yield c, fake, nf, a, cid, cfg
        for x in c.get("/api/agents").json():
            c.delete(f"/api/agents/{x['id']}", headers=H)
    routes._docker = None
    nf.close()


def rpc(c, token, method, params=None, id=1):
    body = {"jsonrpc": "2.0", "method": method, **({"id": id} if id is not None else {}), "params": params or {}}
    return c.post("/internal/mcp", json=body, headers={"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"})


def test_agent_config_points_at_mcp(env):
    c, fake, nf, a, cid, cfg = env
    srv = cfg["tools"]["mcp"]["servers"]["agent-manager"]
    assert cfg["tools"]["mcp"]["enabled"] and srv["type"] == "http"
    assert srv["url"] == "http://agent-manager:8000/internal/mcp"
    assert srv["headers"]["Authorization"].startswith("Bearer ") and a["self_publish"]


def test_mcp_protocol_and_publish(env):
    c, fake, nf, a, cid, cfg = env
    token = cfg["tools"]["mcp"]["servers"]["agent-manager"]["headers"]["Authorization"][7:]

    assert rpc(c, "wrong-token", "initialize").status_code == 401
    r = rpc(c, token, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
    res = r.json()["result"]
    assert res["protocolVersion"] == "2025-06-18" and "tools" in res["capabilities"]
    assert rpc(c, token, "notifications/initialized", id=None).status_code == 202
    names = [t["name"] for t in rpc(c, token, "tools/list").json()["result"]["tools"]]
    assert names == ["publish_website", "website_status"]
    assert rpc(c, token, "nope").json()["error"]["code"] == -32601
    assert c.get("/internal/mcp").status_code == 405

    st = rpc(c, token, "tools/call", {"name": "website_status", "arguments": {}}).json()["result"]
    assert "Not published yet" in st["content"][0]["text"] and not st["isError"]
    r = rpc(c, token, "tools/call", {"name": "publish_website", "arguments": {}}).json()["result"]
    assert r["isError"] and "no site/ folder" in r["content"][0]["text"]  # helpful error, not a crash

    mcp._publishes.clear()
    fake.volume_files["picoclaw-site-bot-data"]["workspace/site/index.html"] = b"<h1>by the agent</h1>"
    r = rpc(c, token, "tools/call", {"name": "publish_website", "arguments": {}}).json()["result"]
    assert not r["isError"] and "live at https://me-site-bot.netlify.app" in r["content"][0]["text"]
    assert next(iter(nf.sites.values()))["files"] == {"index.html": b"<h1>by the agent</h1>"}
    r = rpc(c, token, "tools/call", {"name": "publish_website", "arguments": {}}).json()["result"]
    assert r["isError"] and "Wait a moment" in r["content"][0]["text"]  # rate limited
    events = [e["action"] for e in c.get(f"/api/events?agent_id={a['id']}").json()]
    assert "published_by_agent" in events

    # Another agent's token can't touch this agent's site (each token is its own agent).
    from conftest import TOKEN2

    b = c.post("/api/agents", json=_body(TOKEN2, name="other-bot"), headers=H).json()
    cid_b = next(k for k, v in fake.containers.items() if v["agent_id"] == b["id"])
    tok_b = json.loads(fake.files[cid_b]["config.json"])["tools"]["mcp"]["servers"]["agent-manager"]["headers"]["Authorization"][7:]
    st = rpc(c, tok_b, "tools/call", {"name": "website_status", "arguments": {}}).json()["result"]
    assert "Not published yet" in st["content"][0]["text"]


def test_self_publish_toggle(env):
    c, fake, nf, a, cid, cfg = env
    r = c.post(f"/api/agents/{a['id']}/site/self-publish", json={"enabled": False}, headers=H)
    assert r.status_code == 200 and not r.json()["self_publish"]
    assert "mcp" not in json.loads(fake.files[cid]["config.json"])["tools"]
    skill = fake.volume_files["picoclaw-site-bot-data"]["workspace/skills/website/SKILL.md"].decode()
    assert "cannot publish the site yourself" in skill
    old = cfg["tools"]["mcp"]["servers"]["agent-manager"]["headers"]["Authorization"][7:]
    assert rpc(c, old, "tools/list").status_code == 401  # old token revoked

    r = c.post(f"/api/agents/{a['id']}/site/self-publish", json={"enabled": True}, headers=H)
    assert r.json()["self_publish"]
    skill = fake.volume_files["picoclaw-site-bot-data"]["workspace/skills/website/SKILL.md"].decode()
    assert "call the `publish_website` tool" in skill


def test_portal_has_no_mcp():
    from app.portal_main import create_portal_app

    with TestClient(create_portal_app()) as p:
        assert p.post("/internal/mcp", json={}).status_code == 404


def test_self_heal_restarts_agent_that_missed_mcp(env, monkeypatch):
    c, fake, nf, a, cid, cfg = env
    from app.db import session_factory
    from app.models import AppSetting
    from app.services import agent_service
    from app.services.agent_service import AgentService

    agent_service._mcp_heals.clear()
    restarts = []
    monkeypatch.setattr(fake, "restart", lambda cid: restarts.append(cid))
    started = datetime.now(timezone.utc) - timedelta(minutes=5)
    base_inspect = fake.inspect
    monkeypatch.setattr(fake, "inspect", lambda cid: {**base_inspect(cid), "started_at": started.strftime("%Y-%m-%dT%H:%M:%S.123456789Z")})

    def reconcile():
        db = session_factory()()
        try:
            AgentService(db, fake).reconcile()
        finally:
            db.close()

    def set_init(when):
        db = session_factory()()
        db.merge(AppSetting(key=mcp.INIT_KEY + a["id"], value=when.isoformat()))
        db.commit()
        db.close()

    db = session_factory()()
    row = db.get(AppSetting, mcp.INIT_KEY + a["id"])
    if row:
        db.delete(row)
        db.commit()
    db.close()
    reconcile()
    assert restarts == []  # never seen connecting: don't guess

    set_init(started + timedelta(seconds=3))
    reconcile()
    assert restarts == []  # connected after this start: fine

    set_init(started - timedelta(hours=1))  # last connection was before this start
    reconcile()
    reconcile()
    reconcile()
    assert restarts == [cid, cid]  # restarted, at most twice for the same start
