import json

import httpx
import pytest

from app import crypto
from app.services import telegram
from app.services.picoclaw_config import AgentConfigInput, build_config, render_config


def _cfg(**kw):
    base = dict(
        provider="deepseek",
        model="deepseek-chat",
        api_key="sk-test",
        telegram_token="1:abc",
        allow_from=["12345", "someuser"],
    )
    base.update(kw)
    return AgentConfigInput(**base)


def test_config_shape_matches_picoclaw_v3():
    c = build_config(_cfg())
    assert c["version"] == 3
    assert c["agents"]["defaults"]["model_name"] == "default"
    assert c["agents"]["defaults"]["restrict_to_workspace"] is True
    assert c["model_list"] == [{"model_name": "default", "model": "deepseek/deepseek-chat", "api_keys": ["sk-test"]}]
    tg = c["channel_list"]["telegram"]
    assert tg["enabled"] is True and tg["type"] == "telegram"
    assert tg["allow_from"] == ["12345", "@someuser"]
    assert tg["settings"]["token"] == "1:abc"
    assert c["tools"]["exec"]["enabled"] is False
    assert c["gateway"]["host"] == "0.0.0.0" and c["gateway"]["port"] == 18790


def test_config_api_base_and_exec():
    c = build_config(_cfg(api_base="https://example.com/v1", exec_enabled=True))
    assert c["model_list"][0]["api_base"] == "https://example.com/v1"
    assert c["tools"]["exec"]["enabled"] is True
    json.loads(render_config(_cfg()))


def test_config_rejects_unknown_provider():
    with pytest.raises(ValueError):
        build_config(_cfg(provider="nope"))


def test_crypto_roundtrip_and_mask():
    enc = crypto.encrypt("secret-value-1234")
    assert "secret" not in enc
    assert crypto.decrypt(enc) == "secret-value-1234"
    assert crypto.mask("secret-value-1234") == "••••1234"
    assert crypto.token_fingerprint("a") == crypto.token_fingerprint(" a ")
    assert crypto.token_fingerprint("a") != crypto.token_fingerprint("b")


def test_telegram_token_format():
    telegram.check_token_format("123456789:AAFakeTokenForTestsOnly_abcdefghijklmn")
    with pytest.raises(telegram.TelegramError):
        telegram.check_token_format("not-a-token")


def test_telegram_getme(monkeypatch, token):
    from app.settings import get_settings

    monkeypatch.setattr(get_settings(), "validate_telegram", True)

    def fake_get(url, timeout):
        assert url.endswith(f"/bot{token}/getMe")
        return httpx.Response(200, json={"ok": True, "result": {"username": "my_bot"}})

    monkeypatch.setattr(telegram.httpx, "get", fake_get)
    assert telegram.get_bot_username(token) == "my_bot"

    monkeypatch.setattr(telegram.httpx, "get", lambda url, timeout: httpx.Response(401, json={"ok": False}))
    with pytest.raises(telegram.TelegramError, match="rejected"):
        telegram.get_bot_username(token)


def test_allow_from_normalization():
    from app.services.picoclaw_config import normalize_allow_entry as n

    assert n("123456789") == "123456789"
    assert n(" alice ") == "@alice"
    assert n("@alice") == "@alice"
    assert n("*") == "*"
    assert n("telegram:123") == "telegram:123"


def test_format_tool_calls():
    from app.services.chat import format_tool_calls

    calls = [
        {"function": {"name": "read_file", "arguments": '{"path": "a.html"}'}, "extra_content": {"tool_feedback_explanation": "checking"}},
        {"function": {"name": "exec", "arguments": "not json"}},
        {"function": {"name": "write_file", "arguments": json.dumps({"content": "x" * 400})}},
        None,
    ]
    lines = format_tool_calls(calls).split("\n")
    assert lines[0] == '🔧 read_file(path="a.html") — checking'
    assert lines[1] == "🔧 exec(not json)"
    assert lines[2].endswith("…)") and len(lines[2]) < 330
    assert lines[3] == "🔧 tool()"
    assert format_tool_calls("bad") == ""



def test_time_skill_follows_israel_summer_and_winter_time():
    from datetime import datetime, timezone

    from app.services.agent_service import AgentService

    svc = AgentService(None, None)
    winter = svc._time_skill(datetime(2026, 1, 15, 12, tzinfo=timezone.utc)).decode()
    summer = svc._time_skill(datetime(2026, 7, 15, 12, tzinfo=timezone.utc)).decode()
    assert "description: Your clock and the user's: Israel (Jerusalem) time, Asia/Jerusalem, now UTC+02:00 — winter time" in winter
    assert "now UTC+03:00 — summer time (daylight saving)" in summer
    assert winter.startswith("---\nname: local-time\n")


def test_times_leave_the_api_in_utc():
    """SQLite drops the zone; without it browsers read UTC as local time."""
    from app.db import init_engine
    from app.services import chat

    init_engine()
    chat.record("agent-tz", "web", "message.create", {"message_id": "tz1", "content": "hi"}, "user")
    stamp = chat.history("agent-tz", "web")[0]["created_at"]
    assert stamp.endswith("+00:00"), stamp
    chat.delete_agent_chat("agent-tz")


def test_config_sets_max_tool_iterations():
    cfg = AgentConfigInput(provider="deepseek", model="deepseek-chat", api_key="k", telegram_token="", allow_from=[],
                           pico_token="p", max_tool_iterations=200)  # fmt: skip
    assert build_config(cfg)["agents"]["defaults"]["max_tool_iterations"] == 200
    assert build_config(cfg)["agents"]["defaults"]["max_parallel_turns"] == 3
