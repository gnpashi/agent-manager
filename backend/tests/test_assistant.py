"""The manager assistant: reads freely, changes only after Confirm, can't delete."""

import json

import httpx
import pytest
from test_api import H, _create, authed, client, fake  # noqa: F401 - fixtures

from app.services import assistant


class FakeModel:
    """Answers with the scripted replies, recording what it was sent."""

    def __init__(self):
        self.replies: list[dict] = []
        self.requests: list[dict] = []

    def post(self, url, headers=None, json=None, timeout=None):
        self.requests.append({"url": url, "headers": headers, "json": json})
        reply = self.replies.pop(0)
        return httpx.Response(200, json={"choices": [{"message": reply}]}, request=httpx.Request("POST", url))


def call(name, args=None, cid="c1"):
    return {"role": "assistant", "content": "", "tool_calls": [{"id": cid, "type": "function",
            "function": {"name": name, "arguments": json.dumps(args or {})}}]}  # fmt: skip


def text(t):
    return {"role": "assistant", "content": t}


@pytest.fixture
def model(monkeypatch):
    m = FakeModel()
    monkeypatch.setattr(assistant, "httpx", type("X", (), {"post": m.post, "HTTPError": httpx.HTTPError}))
    return m


def test_assistant_reads_and_changes_only_after_confirm(authed, fake, token, model):  # noqa: F811
    aid = _create(authed, token, "bot-one")
    r = authed.post("/api/assistant/message", json={"text": "hi"}, headers=H)
    assert r.status_code == 409 and "Choose which agent" in r.json()["detail"]
    cfg = authed.put("/api/assistant/config", json={"agent_id": aid}, headers=H).json()
    assert cfg["agent_name"] == "bot-one" and cfg["effective_model"] == "deepseek-chat"

    # Reading needs no confirmation.
    model.replies = [call("list_agents"), text("You have one agent, bot-one, running.")]
    v = authed.post("/api/assistant/message", json={"text": "Which agents do I have?"}, headers=H).json()
    assert [m["content"] for m in v["messages"]] == ["Which agents do I have?", "You have one agent, bot-one, running."]
    first = model.requests[0]
    assert first["url"] == "https://api.deepseek.com/v1/chat/completions"
    assert first["headers"]["Authorization"].startswith("Bearer sk-")  # bot-one's own key, from the server
    names = {t["function"]["name"] for t in first["json"]["tools"]}
    assert not any("delete" in n or "remove" in n for n in names)  # nothing can be deleted
    assert not names & {"web_search", "web_fetch", "exec", "run_python"}  # no internet, no code
    tool_result = json.loads(model.requests[1]["json"]["messages"][-1]["content"])
    assert tool_result[0]["name"] == "bot-one" and tool_result[0]["status"] == "running"

    # A change waits for the button.
    model.replies = [call("create_agent", {"name": "dana-bot", "copy_from": "bot-one", "python": True}, "c2")]
    v = authed.post("/api/assistant/message", json={"text": "Make dana-bot like bot-one, with Python"}, headers=H).json()
    action = v["messages"][-1]["action"]
    assert action["status"] == "pending"
    assert action["summary"] == "Create agent 'dana-bot' with the model and key of 'bot-one' (deepseek/deepseek-chat); tools: python on"
    assert [a["name"] for a in authed.get("/api/agents").json()] == ["bot-one"]  # nothing yet

    model.replies = [text("Done: dana-bot is being created.")]
    v = authed.post(f"/api/assistant/actions/{action['id']}", json={"approve": True}, headers=H).json()
    assert v["messages"][-2]["action"]["status"] == "done" and v["messages"][-1]["content"] == "Done: dana-bot is being created."
    import time

    for _ in range(50):
        agents = {a["name"]: a for a in authed.get("/api/agents").json()}
        if agents.get("dana-bot", {}).get("status") == "running":
            break
        time.sleep(0.1)
    assert agents["dana-bot"]["python"] is True and agents["dana-bot"]["model"] == "deepseek-chat"
    assert authed.post(f"/api/assistant/actions/{action['id']}", json={"approve": True}, headers=H).status_code == 409  # only once

    # Cancel: nothing happens, and the model is told.
    model.replies = [call("stop_agent", {"name": "bot-one"}, "c3")]
    v = authed.post("/api/assistant/message", json={"text": "stop bot-one"}, headers=H).json()
    a2 = v["messages"][-1]["action"]
    model.replies = [text("OK, I left it running.")]
    v = authed.post(f"/api/assistant/actions/{a2['id']}", json={"approve": False}, headers=H).json()
    assert v["messages"][-2]["action"]["status"] == "declined"
    assert authed.get(f"/api/agents/{aid}").json()["status"] == "running"
    assert model.requests[-1]["json"]["messages"][-1]["content"].startswith("DECLINED")

    # A new message cancels a change still waiting.
    model.replies = [call("restart_agent", {"name": "bot-one"}, "c4")]
    authed.post("/api/assistant/message", json={"text": "restart bot-one"}, headers=H)
    model.replies = [text("Never mind then.")]
    v = authed.post("/api/assistant/message", json={"text": "actually no"}, headers=H).json()
    assert any(m["action"] and m["action"]["status"] == "declined" and "restart" in m["action"]["summary"].lower() for m in v["messages"])

    # Bad requests are refused before reaching the admin.
    model.replies = [call("create_agent", {"name": "bot-one", "copy_from": "bot-one"}, "c5"), text("That name is taken.")]
    v = authed.post("/api/assistant/message", json={"text": "another bot-one"}, headers=H).json()
    assert not any(m["action"] and m["action"]["status"] == "pending" for m in v["messages"])
    assert "already exists" in model.requests[-1]["json"]["messages"][-1]["content"]

    assert authed.post("/api/assistant/reset", headers=H).json()["messages"] == []
