"""Portal accounts: change and reset the password, export and delete my data,
sign in with Google, "new" markers."""

import base64
import io
import json
import zipfile

import httpx
from test_api import H, _body
from test_portal import _login, _signup, env  # noqa: F401 - fixture

from app.services import chat


def _approved(admin, user, token, email="dana@example.com", name="dana-bot"):
    aid = admin.post("/api/agents", json=_body(token, name=name), headers=H).json()["id"]
    _signup(user, email=email)
    uid = next(u for u in admin.get("/api/users").json() if u["email"] == email)["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user, email)
    return aid, uid, user.get("/api/portal/me").json()["session_prefix"]


def test_change_password(env, token):  # noqa: F811
    admin, user, fake = env
    _approved(admin, user, token)
    other = type(user)(user.app)  # a second device, signed in too
    _login(other)
    assert user.post("/api/portal/password", json={"current": "wrong", "new": "brand-new-pass"}, headers=H).status_code == 400
    assert user.post("/api/portal/password", json={"current": "s3cret-pass", "new": "short"}, headers=H).status_code == 400
    assert user.post("/api/portal/password", json={"current": "s3cret-pass", "new": "brand-new-pass"}, headers=H).status_code == 200
    assert user.get("/api/portal/me").status_code == 200  # this device stays signed in
    assert other.get("/api/portal/me").status_code == 401  # others are signed out
    assert _login(other).status_code == 401
    assert _login(other, password="brand-new-pass").status_code == 200


def test_forgot_password_email(env, token, monkeypatch):  # noqa: F811
    from app.services import mailer

    admin, user, fake = env
    _approved(admin, user, token)
    user.post("/api/portal/logout", headers=H)
    assert user.get("/api/portal/features").json() == {"google": False, "email_reset": False}
    assert user.post("/api/portal/forgot", json={"email": "dana@example.com"}, headers=H).status_code == 503

    sent = []
    monkeypatch.setattr(mailer.smtplib, "SMTP", lambda *a, **k: (_ for _ in ()).throw(OSError("unused")))
    monkeypatch.setattr(mailer, "send", lambda db, to, subject, text, html=None: sent.append((to, text)))
    r = admin.put("/api/settings/email", headers=H, json={"host": "smtp.gmail.com", "port": 587, "username": "me@gmail.com",
                                                          "password": "app-password-1234", "from_addr": "me@gmail.com"})  # fmt: skip
    assert r.json()["configured"] and r.json()["password_masked"] == "••••1234" and "password" not in r.json()
    admin.put("/api/invites/portal-url", json={"url": "https://chat.example.com"}, headers=H)
    assert user.get("/api/portal/features").json()["email_reset"] is True

    # The same answer for an unknown email; only a real account gets mail.
    assert user.post("/api/portal/forgot", json={"email": "nobody@example.com"}, headers=H).json() == {"ok": True}
    assert user.post("/api/portal/forgot", json={"email": "dana@example.com"}, headers=H).json() == {"ok": True}
    assert [to for to, _ in sent] == ["dana@example.com"]
    link = next(w for w in sent[0][1].split() if w.startswith("https://chat.example.com/?reset="))
    tok = link.split("reset=")[1]

    assert user.post("/api/portal/reset", json={"token": tok, "password": "short"}, headers=H).status_code == 400
    r = user.post("/api/portal/reset", json={"token": tok, "password": "after-reset-1"}, headers=H)
    assert r.status_code == 200 and r.json()["email"] == "dana@example.com"  # signed in
    assert user.post("/api/portal/reset", json={"token": tok, "password": "again-again-2"}, headers=H).status_code == 400  # once
    assert user.post("/api/portal/reset", json={"token": "forged.token", "password": "again-again-2"}, headers=H).status_code == 400
    user.post("/api/portal/logout", headers=H)
    assert _login(user, password="after-reset-1").status_code == 200


def test_export_and_delete_account(env, token):  # noqa: F811
    import os

    admin, user, fake = env
    aid, uid, prefix = _approved(admin, user, token)
    stored = "abcdef123456-report.txt"
    with open(os.path.join(chat.chat_files_dir(aid), stored), "w") as f:
        f.write("the report")
    chat.record(aid, f"{prefix}main", "message.create", {"message_id": "q1", "content": "make me a report"}, "user")
    chat.record(aid, f"{prefix}main", "message.create", {"message_id": "a1", "content": "here it is",
                "attachments": [{"url": f"api/agents/{aid}/chat/files/{stored}", "filename": "report.txt"}]})  # fmt: skip
    chat.record(aid, "web-admin", "message.create", {"message_id": "x1", "content": "not the user's"}, "user")

    r = user.get("/api/portal/export")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    names = set(z.namelist())
    assert {"account.json", f"dana-bot/conversations/{prefix}main.md", f"dana-bot/chat-files/{stored}", "dana-bot/workspace/SOUL.md"} <= names
    md = z.read(f"dana-bot/conversations/{prefix}main.md").decode()
    assert "make me a report" in md and "here it is" in md and "not the user's" not in "".join(z.read(n).decode(errors="ignore") for n in names)

    assert user.post("/api/portal/delete-account", json={"password": "wrong"}, headers=H).status_code == 400
    assert user.post("/api/portal/delete-account", json={"password": "s3cret-pass"}, headers=H).json() == {"ok": True}
    assert user.get("/api/portal/me").status_code == 401
    assert admin.get("/api/users").json() == [] and admin.get("/api/agents").json() == []
    assert chat.history(aid, f"{prefix}main") == []


def _id_token(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    return f"{enc({'alg': 'RS256'})}.{enc(claims)}.sig"


def test_sign_in_with_google(env, token, monkeypatch):  # noqa: F811
    from app.services import google_auth

    admin, user, fake = env
    admin.put("/api/invites/portal-url", json={"url": "https://chat.example.com"}, headers=H)
    g = admin.put("/api/settings/google", json={"client_id": "cid.apps.googleusercontent.com", "client_secret": "gsec-123456"}, headers=H).json()
    assert g["redirect_uri"] == "https://chat.example.com/api/portal/google/callback" and g["secret_masked"] == "••••3456"
    assert user.get("/api/portal/features").json()["google"] is True

    claims = {"aud": "cid.apps.googleusercontent.com", "iss": "https://accounts.google.com", "email": "Gil@Example.com",
              "email_verified": True, "name": "Gil"}  # fmt: skip
    seen = []

    def token_endpoint(url, data=None, timeout=None):
        seen.append(data)
        return httpx.Response(200, json={"id_token": _id_token(claims)}, request=httpx.Request("POST", url))

    monkeypatch.setattr(google_auth.httpx, "post", token_endpoint)

    r = user.get("/api/portal/google/start", follow_redirects=False)
    assert r.status_code == 302 and r.headers["location"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    state = dict(httpx.URL(r.headers["location"]).params)["state"]
    assert user.get(f"/api/portal/google/callback?code=c1&state=wrong", follow_redirects=False).headers["location"].endswith("signin=failed")

    r = user.get("/api/portal/google/start", follow_redirects=False)
    state = dict(httpx.URL(r.headers["location"]).params)["state"]
    r = user.get(f"/api/portal/google/callback?code=c1&state={state}", follow_redirects=False)
    assert r.headers["location"] == "https://chat.example.com/"
    assert seen[-1]["client_secret"] == "gsec-123456" and seen[-1]["redirect_uri"] == "https://chat.example.com/api/portal/google/callback"
    me = user.get("/api/portal/me").json()
    assert me["email"] == "gil@example.com" and me["status"] == "pending" and me["has_password"] is False
    assert _login(user, "gil@example.com", "anything-at-all").status_code == 401  # no password until they set one
    assert user.post("/api/portal/password", json={"new": "now-a-password"}, headers=H).status_code == 200
    assert user.get("/api/portal/me").json()["has_password"] is True

    # A token for another app is refused.
    claims["aud"] = "someone-else"
    user.post("/api/portal/logout", headers=H)
    r = user.get("/api/portal/google/start", follow_redirects=False)
    state = dict(httpx.URL(r.headers["location"]).params)["state"]
    assert user.get(f"/api/portal/google/callback?code=c2&state={state}", follow_redirects=False).headers["location"].endswith("signin=failed")
    assert user.get("/api/portal/me").status_code == 401


def test_google_sign_up_with_invite(env, token, monkeypatch):  # noqa: F811
    from app.services import google_auth

    admin, user, fake = env
    tpl = admin.post("/api/agents", json=_body(token, name="template-bot"), headers=H).json()["id"]
    inv = admin.post("/api/invites", json={"max_agents": 1, "template_agent_id": tpl}, headers=H).json()
    tok = inv["link"].split("invite=")[1]
    admin.put("/api/settings/google", json={"client_id": "cid", "client_secret": "s"}, headers=H)
    monkeypatch.setattr(google_auth.httpx, "post", lambda url, data=None, timeout=None: httpx.Response(
        200, json={"id_token": _id_token({"aud": "cid", "iss": "accounts.google.com", "email": "hila@example.com", "email_verified": True})},
        request=httpx.Request("POST", url)))  # fmt: skip
    r = user.get(f"/api/portal/google/start?invite={tok}", follow_redirects=False)
    state = dict(httpx.URL(r.headers["location"]).params)["state"]
    user.get(f"/api/portal/google/callback?code=c&state={state}", follow_redirects=False)
    me = user.get("/api/portal/me").json()
    assert me["status"] == "approved" and len(me["agents"]) == 1
    admin.delete(f"/api/invites/{inv['id']}", headers=H)


def test_activity_for_new_markers(env, token):  # noqa: F811
    admin, user, fake = env
    aid, uid, prefix = _approved(admin, user, token)
    chat.record(aid, f"{prefix}a", "message.create", {"message_id": "q", "content": "hi"}, "user")
    chat.record(aid, f"{prefix}a", "message.create", {"message_id": "r", "content": "hello"})
    chat.record(aid, "web-admin", "message.create", {"message_id": "z", "content": "x"})
    act = user.get("/api/portal/activity").json()
    assert list(act) == [aid] and list(act[aid]) == [f"{prefix}a"]
