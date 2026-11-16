"""Push notifications, conversation management (rename/delete/search) and the
installable-app manifest."""

import asyncio
import base64
import json

import http_ece
import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
from fastapi.testclient import TestClient
from test_api import H, _body
from test_portal import _login, _signup, env  # noqa: F401 - fixture

from app.api import routes
from app.services import chat, push

FCM = "https://fcm.googleapis.com/fcm/send/"


class Browser:
    """A device's push subscription (its private key decrypts what we send)."""

    def __init__(self, name="dev1"):
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.auth = b"0123456789abcdef"
        pub = self.key.public_key().public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
        self.endpoint = FCM + name
        self.sub = {"endpoint": self.endpoint, "keys": {"p256dh": push.b64u(pub), "auth": push.b64u(self.auth)}}

    def decrypt(self, body: bytes) -> dict:
        return json.loads(http_ece.decrypt(body, private_key=self.key, auth_secret=self.auth, version="aes128gcm"))


@pytest.fixture
def push_service(monkeypatch):
    """Stands in for FCM: records every request; reply with `status`."""
    state = {"requests": [], "status": 201}

    def handler(request: httpx.Request):
        state["requests"].append(request)
        return httpx.Response(state["status"])

    real = httpx.Client
    monkeypatch.setattr(push.httpx, "Client", lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


def _b64d(s):
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def test_vapid_header_is_a_valid_es256_jwt():
    key = ec.generate_private_key(ec.SECP256R1())
    h = push._vapid_header(key, FCM + "abc")
    t, k = h.removeprefix("vapid t=").split(", k=")
    head, claims, sig = t.split(".")
    assert json.loads(_b64d(head)) == {"typ": "JWT", "alg": "ES256"}
    c = json.loads(_b64d(claims))
    assert c["aud"] == "https://fcm.googleapis.com" and c["sub"].startswith("mailto:")
    raw = _b64d(sig)
    der = encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
    pub = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), _b64d(k))
    pub.verify(der, f"{head}.{claims}".encode(), ec.ECDSA(hashes.SHA256()))  # raises if wrong


def test_only_known_push_services():
    assert push.host_allowed(FCM + "x")
    assert push.host_allowed("https://web.push.apple.com/abc")
    assert push.host_allowed("https://db5p.notify.windows.com/w/?token=1")
    for bad in ["http://fcm.googleapis.com/x", "https://evil.example/x", "https://127.0.0.1/x",
                "https://fcm.googleapis.com.evil.example/x", "file:///etc/passwd"]:  # fmt: skip
        assert not push.host_allowed(bad), bad


def _approved_user(admin, user, token, name="dana-bot"):
    aid = admin.post("/api/agents", json=_body(token, name=name), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user)
    return aid, uid, user.get("/api/portal/me").json()["session_prefix"]


def test_push_subscribe_and_send(env, token, push_service):  # noqa: F811
    admin, user, fake = env
    assert user.get("/api/push/key").status_code == 401  # not logged in
    _approved_user(admin, user, token)
    dev = Browser()
    key = user.get("/api/push/key").json()["public_key"]
    assert len(_b64d(key)) == 65 and user.get("/api/push/key").json()["public_key"] == key  # stable
    assert admin.get("/api/push/key").status_code == 404  # the admin app has no chat, so no push

    bad = dict(dev.sub, endpoint="https://evil.example/collect")
    assert user.post("/api/push/subscribe", json=bad, headers=H).status_code == 400
    assert user.post("/api/push/subscribe", json=dev.sub, headers=H).status_code == 204
    assert user.post("/api/push/status", json={"endpoint": dev.endpoint}, headers=H).json() == {"subscribed": True}

    assert user.post("/api/push/test", headers=H).json() == {"sent": 1}
    req = push_service["requests"][-1]
    assert str(req.url) == dev.endpoint and req.headers["content-encoding"] == "aes128gcm"
    assert req.headers["authorization"].startswith("vapid t=") and req.headers["ttl"]
    assert dev.decrypt(req.content)["title"] == "Notifications are on"

    # The push service says the device is gone: forget it.
    push_service["status"] = 410
    assert user.post("/api/push/test", headers=H).status_code == 502
    assert user.post("/api/push/status", json={"endpoint": dev.endpoint}, headers=H).json() == {"subscribed": False}

def test_answer_notifications_reach_the_right_person(env, token, push_service):  # noqa: F811
    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    _login(user)
    assert user.get("/api/push/key").status_code == 403  # pending users get nothing
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": aid}, headers=H)
    prefix = user.get("/api/portal/me").json()["session_prefix"]

    user_dev = Browser("user")
    assert user.post("/api/push/subscribe", json=user_dev.sub, headers=H).status_code == 204

    routes.notify_answer(aid, f"{prefix}main", "Here is **your** [report](https://x.example).\n```py\nprint(1)\n```")
    routes.notify_answer(aid, "u00000000-other", "someone else's conversation")
    sent = {str(r.url): r for r in push_service["requests"]}
    assert set(sent) == {user_dev.endpoint}
    u = user_dev.decrypt(sent[user_dev.endpoint].content)
    assert u["title"] == "dana-bot" and u["body"] == "Here is your report. [code]"
    assert u["url"] == f"/?agent={aid}&session={prefix}main"

    # A deleted user's devices are forgotten.
    admin.delete(f"/api/users/{uid}", headers=H)
    push_service["requests"].clear()
    routes.notify_answer(aid, f"{prefix}main", "again")
    assert push_service["requests"] == []


def _add(aid, sid, mid, role, text, kind="", attachments=None):
    chat.record(aid, sid, "message.create", {"message_id": mid, "content": text, "kind": kind, "attachments": attachments or []}, role)


def test_rename_delete_search_conversations(env, token):  # noqa: F811
    import os

    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": aid}, headers=H)
    _login(user)
    prefix = user.get("/api/portal/me").json()["session_prefix"]
    mine, theirs = f"{prefix}main", "web-adm"

    stored = "abcdef123456-report.txt"
    with open(os.path.join(chat.chat_files_dir(aid), stored), "w") as f:
        f.write("x")
    _add(aid, mine, "m1", "user", "How do I bake bread?")
    _add(aid, mine, "m2", "agent", "Mix flour_and water; bake 100% of the time.",
         attachments=[{"url": f"api/agents/{aid}/chat/files/{stored}", "filename": "report.txt"}])  # fmt: skip
    _add(aid, mine, "m3", "agent", "thinking about bread", kind="thought")
    _add(aid, theirs, "m4", "user", "admin bread secret")

    # Search: own conversations only, answers and questions but not thinking; LIKE wildcards are literal.
    hits = user.get(f"/api/agents/{aid}/chat/search?q=bread").json()
    assert [h["message_id"] for h in hits] == ["m1"] and hits[0]["title"] == "How do I bake bread?"
    assert [h["message_id"] for h in user.get(f"/api/agents/{aid}/chat/search?q=BAKE").json()] == ["m2", "m1"]
    assert [h["message_id"] for h in user.get(f"/api/agents/{aid}/chat/search?q=r_a").json()] == ["m2"]  # "flour_and"
    assert user.get(f"/api/agents/{aid}/chat/search?q=0%25 o").json()[0]["message_id"] == "m2"
    assert user.get(f"/api/agents/{aid}/chat/search?q=%25").json() == []  # too short
    assert {h["message_id"] for h in chat.search(aid, "bread")} == {"m1", "m4"}

    # Rename: shows the new name; an empty name goes back to the first message.
    assert user.patch(f"/api/agents/{aid}/chat/sessions/{mine}", json={"title": "  Bread  ideas "}, headers=H).status_code == 204
    s = user.get(f"/api/agents/{aid}/chat/sessions").json()
    assert [(x["title"], x["renamed"]) for x in s] == [("Bread ideas", True)]
    user.patch(f"/api/agents/{aid}/chat/sessions/{mine}", json={"title": ""}, headers=H)
    assert user.get(f"/api/agents/{aid}/chat/sessions").json()[0]["title"] == "How do I bake bread?"

    # Users can't touch other people's conversations.
    assert user.patch(f"/api/agents/{aid}/chat/sessions/{theirs}", json={"title": "x"}, headers=H).status_code == 404
    assert user.delete(f"/api/agents/{aid}/chat/sessions/{theirs}", headers=H).status_code == 404
    assert user.delete(f"/api/agents/{aid}/chat/sessions/{mine}").status_code == 403  # CSRF header

    # Delete: transcript and the files the agent sent in it.
    assert user.delete(f"/api/agents/{aid}/chat/sessions/{mine}", headers=H).status_code == 204
    assert user.get(f"/api/agents/{aid}/chat/sessions").json() == []
    assert user.get(f"/api/agents/{aid}/chat/history?session_id={mine}").json() == []
    assert not os.path.exists(os.path.join(chat.chat_files_dir(aid), stored))
    assert [s["session_id"] for s in chat.sessions(aid)] == [theirs]  # other conversations untouched


def test_manifest_and_service_worker(tmp_path, monkeypatch):
    from app.main import create_app
    from app.portal_main import create_portal_app
    from app.settings import get_settings

    (tmp_path / "assets").mkdir()
    (tmp_path / "icons").mkdir()
    (tmp_path / "icons" / "icon-192.png").write_bytes(b"png")
    (tmp_path / "sw.js").write_text("// sw")
    (tmp_path / "index.html").write_text("<html><head><title>Agent Manager</title></head></html>")
    monkeypatch.setattr(get_settings(), "frontend_dist", str(tmp_path))
    monkeypatch.setattr(get_settings(), "portal_title", "Dana's Assistant")
    for app, name in ((create_app(), "Agent Manager"), (create_portal_app(), "Dana's Assistant")):
        c = TestClient(app)
        m = c.get("/manifest.webmanifest")
        assert m.headers["content-type"].startswith("application/manifest+json")
        assert m.json()["name"] == name and m.json()["display"] == "standalone" and m.json()["start_url"] == "./"
        assert c.get("/sw.js").text == "// sw" and c.get("/icons/icon-192.png").content == b"png"


class _WS:
    def __init__(self):
        self.got = []

    async def send_text(self, text):
        self.got.append(json.loads(text))


def test_turn_end_notifies_only_when_nobody_is_watching(monkeypatch):
    """Drive the hub's turn logic with protocol messages, no agent needed."""
    monkeypatch.setattr(chat, "FINISH_DELAY", 0.05)
    monkeypatch.setattr(chat, "record", lambda *a, **k: None)
    calls = []
    hub = chat.ChatHub(lambda _: (_ for _ in ()).throw(chat.ChatUnavailable("x")), None, on_answer=lambda *a: calls.append(a))

    async def run():
        s = chat._Session("a1", "web-1")
        tab = _WS()
        s.browsers.add(tab)

        async def turn(*msgs):
            s.turn_open, s.answer = True, ""
            for t, p in msgs:
                if t.startswith("typing"):
                    hub._on_typing(s, t == "typing.start")
                else:
                    hub._note_answer(s, t, p)
                await asyncio.sleep(0.01)
            await asyncio.sleep(0.15)

        answer = [("typing.start", {}), ("message.create", {"message_id": "p", "content": "Thinking...", "placeholder": True}),
                  ("message.create", {"message_id": "t", "content": "hmm", "kind": "thought"}),
                  ("message.create", {"message_id": "c", "content": "🔧 x()", "kind": "tool_calls"}),
                  ("typing.stop", {}), ("typing.start", {}),
                  ("message.update", {"message_id": "p", "content": "The answer"}), ("typing.stop", {})]  # fmt: skip
        await turn(*answer)
        assert calls == []  # the tab is visible

        await hub.from_browser(s, json.dumps({"type": "visibility", "payload": {"visible": False}}), tab)
        await turn(*answer)
        assert calls == [("a1", "web-1", "The answer")]

        # Only thinking so far, then typing stops: not finished, no notification.
        calls.clear()
        await turn(("typing.start", {}), ("message.create", {"message_id": "t2", "content": "hmm", "kind": "thought"}), ("typing.stop", {}))
        assert calls == []

        # Visible again on another tab -> no notification.
        other = _WS()
        s.browsers.add(other)
        await turn(*answer)
        assert calls == []

    asyncio.run(run())


def test_long_conversations_load_in_pages_and_list_fast():
    import time as _t

    from app.db import session_factory
    from app.models import ChatMessage

    db = session_factory()()
    for i in range(3000):
        sid = "web-long" if i < 2500 else f"web-{i % 5}"
        db.add(ChatMessage(agent_id="agent-long", session_id=sid, message_id=f"L{i}", role="user" if i % 2 == 0 else "agent",
                           content=f"message {i}"))  # fmt: skip
    db.commit()
    db.close()
    try:
        page = chat.history("agent-long", "web-long")
        assert len(page) == 100 and page[0]["content"] == "message 2400" and page[-1]["content"] == "message 2499"
        older = chat.history("agent-long", "web-long", before=page[0]["message_id"])
        assert older[0]["content"] == "message 2300" and older[-1]["content"] == "message 2399"
        assert chat.history("agent-long", "web-long", before="L0") == []
        assert chat.history("agent-long", "web-long", before="nope") == []

        t0 = _t.monotonic()
        s = chat.sessions("agent-long")
        assert _t.monotonic() - t0 < 0.5
        long = next(x for x in s if x["session_id"] == "web-long")
        assert long["messages"] == 2500 and long["title"] == "message 0"
        assert len(s) == 6 and s[0]["session_id"] != "web-long"  # newest first
    finally:
        chat.delete_agent_chat("agent-long")


def test_chat_intro_and_portal_reminders(env, token):  # noqa: F811
    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    assert admin.get(f"/api/agents/{aid}/chat/intro").json() == {"welcome": "", "starters": []}
    r = admin.put(f"/api/agents/{aid}/chat/intro", headers=H,
                  json={"welcome": "שלום! אני העוזר של דנה.", "starters": ["  מה אתה יודע לעשות? ", "", "תזכיר לי מחר ל…"] + [f"s{i}" for i in range(9)]})  # fmt: skip
    assert r.json()["starters"][:2] == ["מה אתה יודע לעשות?", "תזכיר לי מחר ל…"] and len(r.json()["starters"]) == 6

    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    _login(user)
    assert user.get(f"/api/agents/{aid}/chat/intro").status_code == 404  # not approved yet
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": aid}, headers=H)
    prefix = user.get("/api/portal/me").json()["session_prefix"]
    assert user.get(f"/api/agents/{aid}/chat/intro").json()["welcome"] == "שלום! אני העוזר של דנה."
    assert user.put(f"/api/agents/{aid}/chat/intro", json={"welcome": "x"}, headers=H).status_code == 405  # admin only

    # Reminders: users see and cancel only the ones from their own conversations.
    from app.db import session_factory
    from app.models import Agent

    db = session_factory()()
    cid = db.get(Agent, aid).container_id
    db.close()
    jobs = {"version": 1, "jobs": [
        {"id": "mine", "name": "Call mom", "enabled": True, "schedule": {"kind": "at", "atMs": 2}, "state": {"nextRunAtMs": 2},
         "payload": {"kind": "agent_turn", "message": "m", "channel": "pico", "to": f"pico:{prefix}main"}},
        {"id": "admins", "name": "Backup", "enabled": True, "schedule": {"kind": "at", "atMs": 1}, "state": {"nextRunAtMs": 1},
         "payload": {"kind": "agent_turn", "message": "b", "channel": "pico", "to": "pico:web"}},
    ]}  # fmt: skip
    fake.write_file(cid, "/root/.picoclaw/workspace/cron/jobs.json", json.dumps(jobs).encode())
    from test_api import _svc_call

    assert [j["id"] for j in _svc_call("list_reminders", aid)] == ["admins", "mine"]
    mine = user.get(f"/api/agents/{aid}/reminders").json()
    assert [(j["id"], j["session_id"]) for j in mine] == [("mine", f"{prefix}main")]
    assert user.delete(f"/api/agents/{aid}/reminders/admins", headers=H).status_code == 404
    assert user.delete(f"/api/agents/{aid}/reminders/mine", headers=H).status_code == 204
    assert [j["id"] for j in _svc_call("list_reminders", aid)] == ["admins"]
