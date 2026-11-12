import httpx
import pytest

from app.services import openrouter


def _fake_get(routes):
    calls = []

    def get(url, headers, timeout):
        path = url.rsplit("/api/v1", 1)[-1] if "/api/v1" in url else url[url.rfind("/"):]
        key = headers["Authorization"].removeprefix("Bearer ")
        calls.append((path, key))
        resp = routes.get((path, key), routes.get(path))
        if isinstance(resp, Exception):
            raise resp
        if resp is None:
            return httpx.Response(404, json={})
        code, body = resp
        return httpx.Response(code, json=body)

    return get, calls


def test_key_limit_and_account(monkeypatch):
    get, calls = _fake_get(
        {
            "/key": (200, {"data": {"limit": 20, "limit_remaining": 12.5, "limit_reset": "monthly", "usage": 7.5,
                                    "usage_daily": 0.4, "usage_monthly": 7.5}}),
            "/credits": (200, {"data": {"total_credits": 50, "total_usage": 41.25}}),
        }
    )  # fmt: skip
    monkeypatch.setattr(openrouter.httpx, "get", get)
    b = openrouter.fetch_balance("sk-or-agent")
    assert b["account"]["remaining"] == 8.75
    assert b["remaining"] == 8.75 and b["source"] == "account credits"  # tighter than the key's 12.5
    assert b["key"]["limit_remaining"] == 12.5 and b["error"] == ""
    skill = openrouter.render_skill(b).decode()
    assert 'description: "OpenRouter credit remaining: $8.75 (account credits).' in skill
    assert "- Spending limit: $20.00, resets monthly" in skill and "- Used today (UTC): $0.40" in skill
    assert "fetched_at" not in skill and b["fetched_at"] not in skill  # no timestamps -> stable content


def test_unlimited_key_uses_management_key(monkeypatch):
    get, calls = _fake_get(
        {
            "/key": (200, {"data": {"limit": None, "limit_remaining": None, "usage": 3}}),
            ("/credits", "sk-or-mgmt"): (200, {"data": {"total_credits": 10, "total_usage": 3}}),
            ("/credits", "sk-or-agent"): (403, {"error": {"message": "management key required"}}),
        }
    )
    monkeypatch.setattr(openrouter.httpx, "get", get)
    b = openrouter.fetch_balance("sk-or-agent")
    assert b["remaining"] is None and "management key" in b["error"]
    assert "currently unavailable" in openrouter.render_skill(b).decode()
    b = openrouter.fetch_balance("sk-or-agent", "sk-or-mgmt")
    assert b["remaining"] == 7.0 and b["error"] == ""
    assert ("/credits", "sk-or-mgmt") in calls


@pytest.mark.parametrize(
    "route,expect",
    [((401, {}), "rejected the API key"), (httpx.ConnectError("boom"), "Could not reach OpenRouter")],
)
def test_errors(monkeypatch, route, expect):
    get, _ = _fake_get({"/key": route})
    monkeypatch.setattr(openrouter.httpx, "get", get)
    b = openrouter.fetch_balance("sk-or-x")
    assert expect in b["error"] and b["remaining"] is None


def test_skill_frontmatter_parses_like_picoclaw():
    import re

    import yaml

    b = {"remaining": 1234.5, "source": "account credits", "account": None, "key": None, "error": ""}
    text = openrouter.render_skill(b).decode()
    meta = yaml.safe_load(text.split("---")[1])
    assert meta["name"] == "openrouter-balance"
    assert re.fullmatch(r"[a-zA-Z0-9]+(-[a-zA-Z0-9]+)*", meta["name"])  # PicoClaw's skill name pattern
    assert meta["description"].startswith("OpenRouter credit remaining: $1,234.50")
    assert len(meta["description"]) <= 1024


def test_is_openrouter():
    assert openrouter.is_openrouter("openrouter", "")
    assert openrouter.is_openrouter("openai", "https://openrouter.ai/api/v1")
    assert not openrouter.is_openrouter("deepseek", "")
