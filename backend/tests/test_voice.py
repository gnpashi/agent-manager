"""Voice messages: Groq key in Settings, recording + transcription endpoint
(admin and portal), playback, and what the hub accepts as a voice attachment."""

import os
import types

import httpx
import pytest
from test_api import H, _body
from test_portal import _login, _signup, env  # noqa: F401 - fixture

from app.services import chat, voice


@pytest.fixture
def groq(monkeypatch):
    """Stands in for api.groq.com."""
    state = {"text": "שלום, מה שלומך?", "calls": [], "key_ok": True}

    def get(url, headers=None, timeout=None):
        state["calls"].append(("GET", url, headers))
        return httpx.Response(200 if state["key_ok"] else 401, json={"data": []})

    def post(url, headers=None, files=None, data=None, timeout=None):
        state["calls"].append(("POST", url, headers, files, data))
        return httpx.Response(200, json={"text": state["text"]})

    monkeypatch.setattr(voice, "httpx", types.SimpleNamespace(get=get, post=post, HTTPError=httpx.HTTPError))
    return state


AUDIO = b"\x1aE\xdf\xa3fake-webm-opus-audio"


def test_voice_settings_and_voice_message(env, token, groq):  # noqa: F811
    admin, user, fake = env
    aid = admin.post("/api/agents", json=_body(token, name="voice-bot"), headers=H).json()["id"]
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_ids": [aid]}, headers=H)
    _login(user)
    assert user.get("/api/voice/status").json() == {"enabled": False}
    # The admin app has no chat: no voice messages there.
    assert admin.post(f"/api/agents/{aid}/chat/voice", content=AUDIO, headers={**H, "Content-Type": "audio/webm"}).status_code in (404, 405)
    r = user.post(f"/api/agents/{aid}/chat/voice", content=AUDIO, headers={**H, "Content-Type": "audio/webm"})
    assert r.status_code == 503 and "Groq API key" in r.json()["detail"]

    groq["key_ok"] = False
    assert admin.put("/api/settings/voice", json={"api_key": "gsk_bad"}, headers=H).status_code == 400
    groq["key_ok"] = True
    r = admin.put("/api/settings/voice", json={"api_key": "gsk_good_key_1234"}, headers=H)
    assert r.status_code == 200 and r.json()["key_masked"] == "••••1234"
    assert groq["calls"][-1][2] == {"Authorization": "Bearer gsk_good_key_1234"}
    assert user.get("/api/voice/status").json() == {"enabled": True}

    r = user.post(f"/api/agents/{aid}/chat/voice", content=AUDIO, headers={**H, "Content-Type": "audio/webm;codecs=opus"})
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["transcript"] == "שלום, מה שלומך?"
    att = out["attachment"]
    assert att["type"] == "audio" and att["content_type"] == "audio/webm" and att["filename"].endswith(".webm")
    _, url, headers, files, data = groq["calls"][-1]
    assert url.endswith("/audio/transcriptions") and headers["Authorization"] == "Bearer gsk_good_key_1234"
    assert files["file"][1] == AUDIO and files["file"][2] == "audio/webm" and data["model"] == "whisper-large-v3"

    # Plays back inline as audio (and is a plain download without inline=1).
    played = user.get(f"/{att['url']}?inline=1")
    assert played.content == AUDIO and played.headers["content-type"] == "audio/webm"
    assert played.headers["content-disposition"].startswith("inline")
    assert user.get(f"/{att['url']}").headers["content-disposition"].startswith("attachment")

    # Safari records mp4.
    r = user.post(f"/api/agents/{aid}/chat/voice", content=AUDIO, headers={**H, "Content-Type": "audio/mp4"})
    assert r.json()["attachment"]["filename"].endswith(".m4a")

    # Not audio, empty, or nothing was said: refused, nothing kept.
    before = set(os.listdir(chat.chat_files_dir(aid)))
    assert user.post(f"/api/agents/{aid}/chat/voice", content=b"<svg/>", headers={**H, "Content-Type": "image/svg+xml"}).status_code == 400
    assert user.post(f"/api/agents/{aid}/chat/voice", content=b"", headers={**H, "Content-Type": "audio/webm"}).status_code == 400
    groq["text"] = "   "
    r = user.post(f"/api/agents/{aid}/chat/voice", content=AUDIO, headers={**H, "Content-Type": "audio/webm"})
    assert r.status_code == 400 and "No speech" in r.json()["detail"]
    assert set(os.listdir(chat.chat_files_dir(aid))) == before

    # Removing the key turns it off.
    admin.put("/api/settings/voice", json={"api_key": ""}, headers=H)
    assert user.get("/api/voice/status").json() == {"enabled": False}


def test_portal_voice_messages(env, token, groq):  # noqa: F811
    admin, user, fake = env
    admin.put("/api/settings/voice", json={"api_key": "gsk_good_key_1234"}, headers=H)
    mine = admin.post("/api/agents", json=_body(token, name="dana-bot"), headers=H).json()["id"]
    other = admin.post("/api/agents", json=_body("987654321:AAAnotherFakeTokenForTests_abcdefghijk", name="other-bot"), headers=H).json()["id"]
    assert user.get("/api/voice/status").status_code == 401
    _signup(user)
    uid = admin.get("/api/users").json()[0]["id"]
    admin.patch(f"/api/users/{uid}", json={"status": "approved", "agent_id": mine}, headers=H)
    _login(user)
    assert user.get("/api/voice/status").json() == {"enabled": True}
    hdr = {**H, "Content-Type": "audio/webm"}
    r = user.post(f"/api/agents/{mine}/chat/voice", content=AUDIO, headers=hdr)
    assert r.status_code == 200 and r.json()["transcript"]
    assert user.get(f"/{r.json()['attachment']['url']}?inline=1").content == AUDIO
    assert user.post(f"/api/agents/{other}/chat/voice", content=AUDIO, headers=hdr).status_code == 404
    assert user.post(f"/api/agents/{mine}/chat/voice", content=AUDIO, headers={"Content-Type": "audio/webm"}).status_code == 403


def test_hub_accepts_only_this_agents_recordings(tmp_path):
    s = chat._Session("agent-a", "web")
    stored = "abcdef123456-voice-1.webm"
    with open(os.path.join(chat.chat_files_dir("agent-a"), stored), "wb") as f:
        f.write(b"x")
    ok = chat.ChatHub._voice_attachment(s, {"url": f"api/agents/agent-a/chat/files/{stored}", "content_type": "audio/webm"})
    assert ok == {"type": "audio", "url": f"api/agents/agent-a/chat/files/{stored}", "filename": "voice-1.webm",
                  "content_type": "audio/webm", "size": 1}  # fmt: skip
    for bad in [
        {"url": f"api/agents/agent-b/chat/files/{stored}"},  # another agent's
        {"url": "api/agents/agent-a/chat/files/abcdef123456-missing.webm"},  # not there
        {"url": f"https://evil.example/api/agents/agent-a/chat/files/{stored}"},
        {"url": f"api/agents/agent-a/chat/files/../{stored}"},
        "nope",
        None,
    ]:
        assert chat.ChatHub._voice_attachment(s, bad) is None, bad
    assert chat.ChatHub._voice_attachment(s, {"url": ok["url"], "content_type": "text/html"})["content_type"] == ""
