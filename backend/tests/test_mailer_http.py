"""Email over an HTTP API (Resend-compatible) for hosts that block SMTP ports."""

import io
import json
import urllib.error

import pytest
from test_api import H
from test_portal import env  # noqa: F401 - fixture

from app.db import session_factory
from app.services import mailer

HTTP_CFG = {"host": "api.resend.com", "port": 443, "username": "", "password": "test-key",
            "from_addr": "no-reply@mail.example.com", "from_name": "My assistants", "security": "http"}  # fmt: skip


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


@pytest.fixture
def db(env):  # noqa: F811 - the app (and its database) is set up
    s = session_factory()()
    yield s
    s.close()


@pytest.fixture
def http_db(db):
    mailer.save_config(db, HTTP_CFG)
    yield db
    mailer.save_config(db, {"host": "", "from_addr": "", "username": "", "from_name": "", "password": "", "security": "starttls"})


def _capture(monkeypatch):
    seen = []

    def urlopen(req, timeout=None):
        seen.append((req, timeout))
        return _Resp(b'{"id":"abc"}')

    monkeypatch.setattr(mailer.urllib.request, "urlopen", urlopen)
    return seen


def test_http_send_request(http_db, monkeypatch):
    seen = _capture(monkeypatch)
    mailer.send(http_db, "dana@example.com", "Hello", "plain text")
    req, timeout = seen[0]
    assert req.full_url == "https://api.resend.com/emails" and req.get_method() == "POST" and timeout == 20
    headers = {k.lower(): v for k, v in req.header_items()}
    assert headers["authorization"] == "Bearer test-key"
    assert headers["content-type"] == "application/json" and headers["accept"] == "application/json"
    assert headers["user-agent"] and not headers["user-agent"].lower().startswith("python-urllib")
    body = json.loads(req.data)
    assert body == {"from": "My assistants <no-reply@mail.example.com>", "to": ["dana@example.com"], "subject": "Hello", "text": "plain text"}

    mailer.send(http_db, "dana@example.com", "Hello", "plain text", html="<p>hi</p>")
    assert json.loads(seen[1][0].data)["html"] == "<p>hi</p>"


def test_http_base_url_forms(db, monkeypatch):
    seen = _capture(monkeypatch)
    for host, url in [("", "https://api.resend.com/emails"), ("https://mail.example.com/", "https://mail.example.com/emails"),
                      ("http://127.0.0.1:9000", "http://127.0.0.1:9000/emails")]:  # fmt: skip
        mailer._send_http({**HTTP_CFG, "host": host, "from_name": ""}, "a@b.co", "s", "t", None)
        assert seen[-1][0].full_url == url
    assert json.loads(seen[-1][0].data)["from"] == "no-reply@mail.example.com"


def test_http_error_raises(http_db, monkeypatch, caplog):
    def urlopen(req, timeout=None):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b'{"message":"error code: 1010"}'))

    monkeypatch.setattr(mailer.urllib.request, "urlopen", urlopen)
    with pytest.raises(mailer.MailError) as e:
        mailer.send(http_db, "dana@example.com", "s", "t")
    assert "HTTP 403" in str(e.value) and "error code: 1010" in str(e.value)
    assert "test-key" not in caplog.text and "dana@example.com" not in caplog.text and "example.com" in caplog.text


def test_network_error_raises(http_db, monkeypatch, caplog):
    def urlopen(req, timeout=None):
        raise OSError("timed out")

    monkeypatch.setattr(mailer.urllib.request, "urlopen", urlopen)
    with pytest.raises(mailer.MailError, match="OSError"):
        mailer.send(http_db, "dana@example.com", "s", "t")
    monkeypatch.setattr(mailer.urllib.request, "urlopen", lambda req, timeout=None: (_ for _ in ()).throw(urllib.error.URLError("no route")))
    with pytest.raises(mailer.MailError, match="URLError"):
        mailer.send(http_db, "dana@example.com", "s", "t")
    assert "test-key" not in caplog.text


def test_save_config_http_round_trip(http_db):
    pub = mailer.public_config(http_db)
    assert pub["security"] == "http" and pub["configured"] is True
    assert pub["password_masked"] == "••••-key" and "password" not in pub
    assert mailer.get_config(http_db)["password"] == "test-key"
    # An unknown transport doesn't replace the saved one.
    mailer.save_config(http_db, {"security": "carrier-pigeon"})
    assert mailer.get_config(http_db)["security"] == "http"


def test_settings_api_validates_security(env):  # noqa: F811
    admin, _user, _fake = env
    r = admin.put("/api/settings/email", headers=H, json={"host": "api.resend.com", "port": 443, "password": "re_123456",
                                                          "from_addr": "no-reply@mail.example.com", "security": "http"})  # fmt: skip
    assert r.status_code == 200 and r.json()["security"] == "http" and r.json()["password_masked"] == "••••3456"
    assert admin.put("/api/settings/email", headers=H, json={"host": "x", "security": "smoke-signals"}).status_code == 422
    admin.put("/api/settings/email", headers=H, json={"host": "", "from_addr": "", "password": "", "security": "starttls"})


def test_ssl_still_uses_smtp(db, monkeypatch):
    mailer.save_config(db, {**HTTP_CFG, "host": "smtp.example.com", "port": 465, "username": "me", "security": "ssl"})
    sent = []

    class FakeSMTP:
        def __init__(self, host, port, timeout=None, context=None):
            sent.append(("connect", host, port))

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def login(self, user, pw):
            sent.append(("login", user, pw))

        def send_message(self, msg):
            sent.append(("send", msg["To"]))

    monkeypatch.setattr(mailer.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setattr(mailer.urllib.request, "urlopen", lambda *a, **k: pytest.fail("HTTP used for SMTP config"))
    try:
        mailer.send(db, "dana@example.com", "s", "t")
    finally:
        mailer.save_config(db, {"host": "", "from_addr": "", "username": "", "from_name": "", "password": "", "security": "starttls"})
    assert sent == [("connect", "smtp.example.com", 465), ("login", "me", "test-key"), ("send", "dana@example.com")]
