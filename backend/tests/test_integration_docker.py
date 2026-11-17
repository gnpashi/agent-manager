"""End-to-end lifecycle against a real Docker daemon, using the fake PicoClaw
image (build it with tests/fake_picoclaw/build.sh). Skipped if unavailable."""

import json
import os
import tarfile
import io

import pytest

docker = pytest.importorskip("docker")

from app.db import session_factory  # noqa: E402
from app.services.agent_service import AgentService  # noqa: E402
from app.services.docker_service import DockerService  # noqa: E402
from app.settings import get_settings  # noqa: E402


def _docker_ready():
    try:
        c = docker.from_env()
        c.ping()
        c.images.get(get_settings().picoclaw_image)
        return True
    except Exception:  # noqa: BLE001
        return False


_ready = _docker_ready()
if not _ready and os.environ.get("REQUIRE_DOCKER_TESTS") == "1":
    raise RuntimeError("REQUIRE_DOCKER_TESTS=1 but Docker or the fake PicoClaw image is not available")
pytestmark = pytest.mark.skipif(not _ready, reason="Docker or fake PicoClaw image not available")


def test_real_docker_lifecycle(token):
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-agent",
        description="integration",
        provider="deepseek",
        model="deepseek-chat",
        api_key="sk-integration",
        api_base="",
        telegram_token=token,
        allow_from=["42"],
    )
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail

        c = d.client.containers.get(agent.container_id)
        hc = c.attrs["HostConfig"]
        assert hc["CapDrop"] == ["ALL"]
        assert "no-new-privileges" in hc["SecurityOpt"][0]
        assert hc["Memory"] == 128 * 1024 * 1024
        assert hc["PortBindings"] in (None, {})
        assert c.labels["agent-manager.id"] == agent.id

        # Config inside the volume is what we rendered; onboard workspace is kept.
        raw = d.export_volume(agent.container_id)
        with tarfile.open(fileobj=io.BytesIO(raw)) as t:
            names = t.getnames()
            cfg = json.load(t.extractfile(".picoclaw/config.json"))
        assert ".picoclaw/workspace/AGENTS.md" in names
        assert cfg["channel_list"]["telegram"]["settings"]["token"] == token
        assert "gateway starting model=deepseek/deepseek-chat" in d.logs(agent.container_id)

        svc.stop(agent.id)
        assert d.inspect(agent.container_id)["status"] == "exited"
        svc.start(agent.id)
        assert agent.status == "running"

        svc.update(agent.id, {"model": "deepseek-reasoner"})
        assert agent.status == "running"
        assert "model=deepseek/deepseek-reasoner" in d.logs(agent.container_id, tail=20)

        # Simulate a crash and let the reconciler notice.
        c.kill()
        c.update(restart_policy={"Name": "no"})
        svc.reconcile()
        db.refresh(agent)
        assert agent.status == "error"
    finally:
        cid, vol = agent.container_id, agent.volume_name
        svc.delete(agent.id)
        db.close()

    with pytest.raises(docker.errors.NotFound):
        d.client.containers.get(cid)
    with pytest.raises(docker.errors.NotFound):
        d.client.volumes.get(vol)


def test_real_docker_persona_and_upgrade(token):
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-upgrade",
        description="",
        provider="deepseek",
        model="deepseek-chat",
        api_key="sk-x",
        api_base="",
        telegram_token=token,
        allow_from=["42"],
    )
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        files = {f["name"]: f for f in svc.read_persona(agent.id)}
        assert files["AGENT.md"]["exists"] is False

        svc.write_persona(agent.id, "AGENT.md", "You are a test agent.")
        svc.write_persona(agent.id, "memory/MEMORY.md", "remember this")
        files = {f["name"]: f for f in svc.read_persona(agent.id)}
        assert files["AGENT.md"]["content"] == "You are a test agent."
        assert files["memory/MEMORY.md"]["content"] == "remember this"

        old_cid = agent.container_id
        svc.upgrade(agent.id, "agent-manager/fake-picoclaw:v2")
        assert agent.status == "running" and agent.image == "agent-manager/fake-picoclaw:v2"
        assert agent.container_id != old_cid
        with pytest.raises(docker.errors.NotFound):
            d.client.containers.get(old_cid)
        assert d.client.containers.get(agent.container_id).image.tags  # new image in use
        files = {f["name"]: f for f in svc.read_persona(agent.id)}
        assert files["AGENT.md"]["content"] == "You are a test agent."  # volume kept

        svc.upgrade(agent.id, "agent-manager/fake-picoclaw:broken")
        assert agent.status == "running", agent.status_detail
        assert agent.image == "agent-manager/fake-picoclaw:v2"  # rolled back
        assert "rolled back" in agent.status_detail
        assert d.client.containers.get(agent.container_id).attrs["Config"]["Image"] == "agent-manager/fake-picoclaw:v2"
        assert len(d.client.containers.list(all=True, filters={"label": f"agent-manager.id={agent.id}"})) == 1
        files = {f["name"]: f for f in svc.read_persona(agent.id)}
        assert files["memory/MEMORY.md"]["content"] == "remember this"
    finally:
        vol = agent.volume_name
        svc.delete(agent.id)
        db.close()
    with pytest.raises(docker.errors.NotFound):
        d.client.volumes.get(vol)


def test_real_docker_backup_restore(token):
    from app.services import backup

    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-backup", description="", provider="deepseek", model="deepseek-chat",
        api_key="sk-x", api_base="", telegram_token=token, allow_from=["42"],
    )  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        svc.write_persona(agent.id, "memory/MEMORY.md", "the user likes tea")
        meta = backup.create_backup(db, d)
        assert meta["agents"] == [{"name": "it-backup", "has_data": True, "image": agent.image, "messages": 0}]

        svc.delete(agent.id)
        res = backup.restore(db, svc, meta["name"])
        assert res == {"restored": ["it-backup"], "errors": {}}
        agent = svc.all()[0]
        assert agent.name == "it-backup" and agent.status == "running", agent.status_detail
        files = {f["name"]: f for f in svc.read_persona(agent.id)}
        assert files["memory/MEMORY.md"]["content"] == "the user likes tea"
        assert files["memory/MEMORY.md"]["content"]
        assert "workspace/AGENTS.md" in json.dumps(
            [m for m in tarfile.open(fileobj=io.BytesIO(d.export_volume(agent.container_id))).getnames()]
        )  # onboard workspace came back too
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()


def test_real_docker_duplicate_with_persona(token):
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    src = svc.create(
        name="it-src", description="", provider="deepseek", model="deepseek-chat",
        api_key="sk-x", api_base="", telegram_token=token, allow_from=["42"],
    )  # fmt: skip
    try:
        svc.provision(src.id)
        db.refresh(src)
        assert src.status == "running", src.status_detail
        svc.write_persona(src.id, "SOUL.md", "pirate")
        svc.write_persona(src.id, "memory/MEMORY.md", "likes rum")
        plan = svc.plan_batch(
            template_agent_id=src.id,
            copy_persona=True,
            copy_memory=True,
            items=[{"name": "it-copy", "telegram_token": "987654321:AAAnotherFakeTokenForTests_abcdefghijk"}],
        )
        assert plan["ok"], plan
        copy = svc.create_batch(plan)[0]
        svc.provision(copy.id, plan["seed_files"])
        db.refresh(copy)
        assert copy.status == "running", copy.status_detail
        files = {f["name"]: f for f in svc.read_persona(copy.id)}
        assert files["SOUL.md"]["content"] == "pirate"
        assert files["memory/MEMORY.md"]["content"] == "likes rum"
        # The onboarded workspace is still intact next to the seeded files.
        names = tarfile.open(fileobj=io.BytesIO(d.export_volume(copy.container_id))).getnames()
        assert ".picoclaw/workspace/AGENTS.md" in names
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()


def test_real_docker_openrouter_skill(token, monkeypatch):
    from app.services import openrouter

    monkeypatch.setattr(
        openrouter,
        "fetch_balance",
        lambda k, m="": {"fetched_at": "t", "key": None, "account": None, "remaining": 3.5,
                         "source": "this key's spending limit", "error": ""},  # fmt: skip
    )
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-or", description="", provider="openrouter", model="openai/gpt-5.4",
        api_key="sk-or-x", api_base="", telegram_token=token, allow_from=["42"],
    )  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        path = "/root/.picoclaw/workspace/skills/openrouter-balance/SKILL.md"
        skill = d.read_file(agent.container_id, path)
        assert skill is not None and b"$3.50" in skill  # new nested folder created in the volume
        svc.update(agent.id, {"provider": "deepseek", "model": "deepseek-chat"})
        assert d.read_file(agent.container_id, path) is None  # removed when no longer on OpenRouter
        assert d.read_file(agent.container_id, "/root/.picoclaw/workspace/AGENTS.md") is not None
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()


def test_real_docker_web_chat_without_telegram(tmp_path, monkeypatch):
    import asyncio
    import base64
    import os

    from app.services import chat as chat_mod
    from app.settings import get_settings

    monkeypatch.setattr(get_settings(), "chat_files_dir", str(tmp_path / "chat-files"))
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-chat", description="", provider="deepseek", model="deepseek-chat",
        api_key="sk-x", api_base="", telegram_token="", allow_from=[],
    )  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        cfg = json.loads(d.read_file(agent.container_id, "/root/.picoclaw/config.json"))
        assert list(cfg["channel_list"]) == ["pico"]  # no Telegram at all

        up_txt = svc.upload_file(agent.id, "notes.txt", b"first line of notes\nsecond")
        png = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
        up_png = svc.upload_file(agent.id, "pic.png", png)
        assert up_txt["path"] == "uploads/notes.txt" and up_png["content_type"] == "image/png"
        assert svc.upload_file(agent.id, "notes.txt", b"again")["path"] == "uploads/notes-2.txt"

        def resolve(aid):
            s2 = session_factory()()
            try:
                return AgentService(s2, DockerService()).chat_endpoint(aid)
            finally:
                s2.close()

        class Browser:
            def __init__(self):
                self.got = []

            async def send_text(self, text):
                self.got.append(json.loads(text))

        answered = []

        async def run():
            hub = chat_mod.ChatHub(resolve, DockerService, on_answer=lambda *a: answered.append(a))
            b = Browser()
            s = await hub.join(agent.id, "s1", b)
            assert b.got[0] == {"type": "status", "payload": {"connected": True, "typing": False, "working": False}}
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u1", "payload": {
                "content": "hello", "files": [up_txt, up_png, {"path": "../config.json"}]}}))  # fmt: skip
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u2", "payload": {"content": "please send me a file"}}))
            for _ in range(50):
                if any(m["type"] == "message.create" and m["payload"].get("attachments") for m in b.got):
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(0.3)
            # The agent restarts mid-conversation (e.g. settings saved): the hub reconnects by itself.
            n = len(b.got)
            await asyncio.to_thread(svc.restart, agent.id)
            for _ in range(100):
                if any(m["type"] == "status" and m["payload"].get("connected") for m in b.got[n:]):
                    break
                await asyncio.sleep(0.2)
            else:
                raise AssertionError(f"did not reconnect: {b.got[n:]}")
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u3", "payload": {"content": "after restart"}}))
            for _ in range(50):
                if any(m["type"] == "message.update" and m["payload"]["content"] == "echo: after restart" for m in b.got):
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("no reply after reconnect")
            # A voice message: the agent gets the transcription, the transcript keeps the recording.
            stored = "abcdef123456-voice-1.webm"
            with open(os.path.join(chat_mod.chat_files_dir(agent.id), stored), "wb") as f:
                f.write(b"audio")
            voice_att = {"url": f"api/agents/{agent.id}/chat/files/{stored}", "content_type": "audio/webm"}
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u5", "payload": {"content": "hello by voice", "voice": voice_att}}))
            for _ in range(50):
                if any(m["type"] == "message.update" and "Voice message" in m["payload"].get("content", "") for m in b.got):
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("no reply to the voice message")
            # A reminder: scheduled in "rem", then every page is closed and the
            # connection dropped. The manager reconnects to conversations with
            # scheduled jobs; the reminder is saved and notified.
            rb = Browser()
            rs = await hub.join(agent.id, "rem", rb)
            await hub.from_browser(rs, json.dumps({"type": "message.send", "id": "r1", "payload": {"content": "remind me to drink"}}), rb)
            for _ in range(30):
                if any(m["type"] == "message.create" and "remind you" in m["payload"].get("content", "") for m in rb.got):
                    break
                await asyncio.sleep(0.1)
            await asyncio.sleep(3.5)  # the answer's own notification (nobody hidden: none)
            hub.leave(rs, rb)
            await hub.drop_session(agent.id, "rem")  # as if the idle connection was closed
            wanted = await asyncio.to_thread(svc.scheduled_chat_sessions)
            assert wanted == {agent.id: {"rem"}}, wanted
            await hub.keep_listening(wanted)
            for _ in range(100):
                if (agent.id, "rem", "⏰ Reminder: drink water") in answered:
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError(f"reminder not delivered: {answered}")
            assert any(h["content"] == "⏰ Reminder: drink water" for h in chat_mod.history(agent.id, "rem"))
            answered.clear()
            await asyncio.sleep(1)
            await hub.keep_listening(await asyncio.to_thread(svc.scheduled_chat_sessions))  # job done: unpinned
            assert not hub._sessions[(agent.id, "rem")].pinned

            # A page reloaded while the agent works still knows it's working.
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u6", "payload": {"content": "think again"}}))
            await asyncio.sleep(0.5)
            reloaded = Browser()
            await hub.join(agent.id, "s1", reloaded)
            assert reloaded.got[0]["payload"]["working"] is True, reloaded.got
            for _ in range(80):
                if any(m["type"] == "turn" and m["payload"] == {"working": False} for m in reloaded.got):
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError(f"turn never finished: {reloaded.got}")
            hub.leave(s, reloaded)
            # The phone is locked while it thinks: notified once the answer is in.
            await hub.from_browser(s, json.dumps({"type": "visibility", "payload": {"visible": False}}), b)
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "u4", "payload": {"content": "think hard"}}))
            for _ in range(60):
                if any(m["type"] == "message.update" and m["payload"].get("content") == "Done thinking: **all good**." for m in b.got):
                    break
                await asyncio.sleep(0.1)
            else:
                raise AssertionError("no answer to the thinking turn")
            for _ in range(60):
                if answered:
                    break
                await asyncio.sleep(0.1)
            assert answered == [(agent.id, "s1", "Done thinking: **all good**.")], answered
            await hub.drop_agent(agent.id)
            return b.got

        got = asyncio.run(run())
        updates = [m["payload"]["content"] for m in got if m["type"] == "message.update"]
        assert any(u.startswith("echo: hello") for u in updates), got
        first = next(u for u in updates if u.startswith("echo: hello"))
        assert "got 1 image(s)" in first  # the PNG went inline to the model
        assert 'read uploads/notes.txt: "first line of notes"' in first  # the file is in the workspace
        assert "config.json" not in first  # the ../ path was dropped
        assert {"typing.start", "typing.stop", "user.message"} <= {m["type"] for m in got}

        att = next(m for m in got if m["type"] == "message.create" and m["payload"].get("attachments"))["payload"]["attachments"][0]
        assert att["url"].startswith(f"api/agents/{agent.id}/chat/files/") and att["filename"] == "report.txt"
        stored = att["url"].rsplit("/", 1)[1]
        with open(os.path.join(chat_mod.chat_files_dir(agent.id), stored)) as f:
            assert f.read() == "hello from the agent\n"  # kept by the manager

        hist = chat_mod.history(agent.id, "s1")
        assert (hist[0]["role"], hist[0]["content"]) == ("user", "hello")  # stored as typed, without the file note
        assert any(h["role"] == "agent" and h["content"].startswith("echo: hello") for h in hist)  # final streamed text
        assert any(h["role"] == "agent" and h["attachments"] for h in hist)
        assert hist[0]["attachments"][0]["filename"] == "notes.txt"
        assert chat_mod.sessions(agent.id)[0]["title"] == "hello"
        # The thinking turn: the tool call is readable, steps keep their kind, the placeholder becomes the answer.
        tc = next(m for m in got if m["payload"] and m["payload"].get("kind") == "tool_calls")
        assert tc["payload"]["content"] == '🔧 read_file(path="site/index.html")'
        kinds = {h["content"]: h["kind"] for h in chat_mod.history(agent.id, "s1") if h["role"] == "agent"}
        assert kinds['🔧 read_file(path="site/index.html")'] == "tool_calls"
        assert kinds["The user wants me to look at the site first."] == "thought"
        assert kinds["Done thinking: **all good**."] == ""
        assert "Thinking... 💭" not in kinds
        voice_row = next(h for h in chat_mod.history(agent.id, "s1") if h["message_id"] == "u5")
        assert voice_row["content"] == "hello by voice"  # stored without the note to the agent
        assert voice_row["attachments"][0]["type"] == "audio" and voice_row["attachments"][0]["filename"] == "voice-1.webm"


        files = {f["path"] for f in svc.list_files(agent.id)}
        assert {"uploads/notes.txt", "uploads/notes-2.txt", "uploads/pic.png", "AGENTS.md"} <= files
        assert svc.read_workspace_file(agent.id, "uploads/notes.txt")[1].startswith(b"first line")
        svc.delete_file(agent.id, "uploads/notes-2.txt")
        assert "uploads/notes-2.txt" not in {f["path"] for f in svc.list_files(agent.id)}
        with pytest.raises(Exception):
            svc.read_workspace_file(agent.id, "../config.json")
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()
    assert chat_mod.history(agent.id, "s1") == []  # transcript removed with the agent


def test_real_docker_enable_chat_on_older_agent(token):
    import asyncio

    from app.services import chat as chat_mod
    from app.services.agent_service import _config_files

    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-old", description="", provider="deepseek", model="deepseek-chat",
        api_key="sk-x", api_base="", telegram_token=token, allow_from=["42"],
    )  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        # Make it look like an agent from before web chat: no pico token, not on the chat network.
        agent.secrets = [s for s in agent.secrets if s.kind != "pico_token"]
        db.commit()
        d.write_files(agent.container_id, _config_files(agent))
        d.client.networks.get(get_settings().chat_network).disconnect(agent.container_id)
        svc.restart(agent.id)
        assert agent.status == "running"
        with pytest.raises(chat_mod.ChatUnavailable, match="not enabled"):
            svc.chat_endpoint(agent.id)

        svc.enable_chat(agent.id)
        assert agent.status == "running", agent.status_detail
        cfg = json.loads(d.read_file(agent.container_id, "/root/.picoclaw/config.json"))
        assert set(cfg["channel_list"]) == {"telegram", "pico"}  # Telegram kept

        async def talk():
            got = []

            class B:
                async def send_text(self, t):
                    got.append(json.loads(t))

            def resolve(aid):
                s2 = session_factory()()
                try:
                    return AgentService(s2, DockerService()).chat_endpoint(aid)
                finally:
                    s2.close()

            hub = chat_mod.ChatHub(resolve, DockerService)
            s = await hub.join(agent.id, "x", B())
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "1", "payload": {"content": "hi"}}))
            for _ in range(40):
                if any(m["type"] == "message.update" for m in got):
                    break
                await asyncio.sleep(0.1)
            await hub.drop_agent(agent.id)
            return got

        got = asyncio.run(talk())
        assert any(m["type"] == "message.update" and m["payload"]["content"] == "echo: hi" for m in got), got
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()


def test_real_docker_publish_site(token, monkeypatch):
    import sys

    sys.path.insert(0, "tests")
    from fake_netlify import GOOD_TOKEN, FakeNetlify

    from app.services import netlify

    fake = FakeNetlify()
    monkeypatch.setattr(get_settings(), "netlify_api_base", fake.url)
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(
        name="it-site", description="", provider="deepseek", model="deepseek-chat",
        api_key="sk-x", api_base="", telegram_token="", allow_from=[],
    )  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        skill = d.read_file(agent.container_id, "/root/.picoclaw/workspace/skills/website/SKILL.md")
        assert skill and b"name: website" in skill  # every new agent knows the convention

        # What the agent would write with write_file.
        d.write_files(agent.container_id, {
            "workspace/site/index.html": b"<h1>Agent site</h1>",
            "workspace/site/img/logo.svg": b"<svg/>",
        })  # fmt: skip
        netlify.save_config(db, token=GOOD_TOKEN, prefix="t")
        out = svc.publish_site(agent.id)
        assert out["published"]["url"] == "https://t-it-site.netlify.app"
        (site,) = fake.sites.values()
        assert site["files"] == {"index.html": b"<h1>Agent site</h1>", "img/logo.svg": b"<svg/>"}
        skill = d.read_file(agent.container_id, "/root/.picoclaw/workspace/skills/website/SKILL.md")
        assert b"https://t-it-site.netlify.app" in skill
        svc.unpublish_site(agent.id)
        assert fake.sites == {}
    finally:
        for a in svc.all():
            svc.delete(a.id)
        db.close()
        fake.close()


def test_real_docker_time_zone(token, monkeypatch):
    """Agents run on Israel time; changing AGENT_TIMEZONE recreates existing
    containers on the same volume (stopped agents stay stopped)."""
    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(name="it-tz", description="", provider="deepseek", model="deepseek-chat", api_key="sk-x",
                       api_base="", telegram_token=token, allow_from=["42"])  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        assert d.container_env(agent.container_id)["TZ"] == "Asia/Jerusalem"
        skill = d.read_file(agent.container_id, "/root/.picoclaw/workspace/skills/local-time/SKILL.md").decode()
        assert "Asia/Jerusalem" in skill and "Israel" in skill
        assert svc.apply_timezone() == []  # nothing to do

        d.write_files(agent.container_id, {"workspace/marker.txt": b"keep me"})
        monkeypatch.setattr(get_settings(), "agent_timezone", "Europe/London")
        old = agent.container_id
        assert svc.apply_timezone() == ["it-tz"]
        assert agent.container_id != old and agent.status == "running"
        assert d.container_env(agent.container_id)["TZ"] == "Europe/London"
        assert d.read_file(agent.container_id, "/root/.picoclaw/workspace/marker.txt") == b"keep me"
        assert "Europe/London" in d.read_file(agent.container_id, "/root/.picoclaw/workspace/skills/local-time/SKILL.md").decode()

        # An agent set up by an older manager (no config_rev): new config + restart, once.
        from app.models import AppSetting

        cfg = json.loads(d.read_file(agent.container_id, "/root/.picoclaw/config.json"))
        assert cfg["agents"]["defaults"]["max_tool_iterations"] == 200
        assert cfg["agents"]["defaults"]["max_parallel_turns"] == 3
        db.delete(db.get(AppSetting, f"config_rev:{agent.id}"))
        db.commit()
        monkeypatch.setattr(get_settings(), "agent_max_tool_iterations", 150)
        assert svc.bring_up_to_date() == ["it-tz"]
        assert agent.status == "running"
        cfg = json.loads(d.read_file(agent.container_id, "/root/.picoclaw/config.json"))
        assert cfg["agents"]["defaults"]["max_tool_iterations"] == 150
        assert svc.bring_up_to_date() == []  # done once
        monkeypatch.setattr(get_settings(), "agent_max_tool_iterations", 200)

        svc.stop(agent.id)
        monkeypatch.setattr(get_settings(), "agent_timezone", "Asia/Jerusalem")
        assert svc.apply_timezone() == ["it-tz"]
        assert agent.status == "stopped" and d.inspect(agent.container_id)["status"] == "exited"
        assert d.container_env(agent.container_id)["TZ"] == "Asia/Jerusalem"
    finally:
        svc.delete(agent.id)
        db.close()


def test_real_docker_reminders_and_stop():
    """Reminders list and cancel (only your own), and Stop cancels the task in progress."""
    import asyncio

    from app.services import chat as chat_mod
    from app.services.agent_service import AgentError

    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(name="it-remind", description="", provider="deepseek", model="deepseek-chat", api_key="sk-x",
                       api_base="", telegram_token="", allow_from=[])  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail

        def resolve(aid):
            s2 = session_factory()()
            try:
                return AgentService(s2, DockerService()).chat_endpoint(aid)
            finally:
                s2.close()

        class Browser:
            def __init__(self):
                self.got = []

            async def send_text(self, text):
                self.got.append(json.loads(text))

        async def wait_for(b, pred, what):
            for _ in range(80):
                if any(pred(m) for m in b.got):
                    return
                await asyncio.sleep(0.1)
            raise AssertionError(f"{what}: {b.got}")

        async def run():
            hub = chat_mod.ChatHub(resolve, DockerService)
            b = Browser()
            s = await hub.join(agent.id, "web-r", b)
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "m1", "payload": {"content": "remind me later"}}), b)
            await wait_for(b, lambda m: "call mom" in (m.get("payload") or {}).get("content", ""), "no reminder reply")

            # A reply: the agent gets a quote of the message (looked up by the server).
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "m1a", "payload": {"content": "buy coffee"}}), b)
            await wait_for(b, lambda m: (m.get("payload") or {}).get("content", "") == "echo: buy coffee", "no echo")
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "m1b", "payload": {
                "content": "and also tea", "reply": {"message_id": "m1a"}}}), b)  # fmt: skip
            await wait_for(b, lambda m: "Replying to my own earlier message" in (m.get("payload") or {}).get("content", ""), "no quote")
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "m1c", "payload": {
                "content": "x", "reply": {"message_id": "not-in-this-conversation"}}}), b)  # fmt: skip
            await wait_for(b, lambda m: (m.get("payload") or {}).get("content", "") == "echo: x", "unknown reply refs are ignored")

            # Stop: a long task is cancelled; "/stop" isn't shown as the user's message.
            await hub.from_browser(s, json.dumps({"type": "message.send", "id": "m2", "payload": {"content": "think slowly"}}), b)
            await wait_for(b, lambda m: (m.get("payload") or {}).get("kind") == "thought", "task did not start")
            await hub.from_browser(s, json.dumps({"type": "stop"}), b)
            await wait_for(b, lambda m: (m.get("payload") or {}).get("content", "").startswith("Task stopped."), "not stopped")
            await hub.drop_agent(agent.id)

        asyncio.run(run())
        hist = chat_mod.history(agent.id, "web-r")
        assert not any(h["role"] == "user" and h["content"] == "/stop" for h in hist)
        quoted = next(h for h in hist if h["message_id"] == "m1b")
        assert quoted["content"] == "and also tea"
        assert quoted["attachments"][0] == {"type": "reply", "message_id": "m1a", "role": "user", "excerpt": "buy coffee"}

        everything = svc.list_reminders(agent.id)
        assert [j["id"] for j in everything] == ["later1", "other1"]  # soonest first
        later = everything[0]
        assert later["session_id"] == "web-r" and later["message"] == "Remind the user to call mom"
        assert later["schedule"] == {"kind": "cron", "expr": "0 9 * * *"}

        mine = lambda job: str((job.get("payload") or {}).get("to") or "").startswith("pico:web-r")  # noqa: E731
        assert [j["id"] for j in svc.list_reminders(agent.id, mine)] == ["later1"]
        with pytest.raises(AgentError):
            svc.cancel_reminder(agent.id, "other1", mine)  # not yours
        svc.cancel_reminder(agent.id, "later1", mine)
        assert agent.status == "running"
        assert [j["id"] for j in svc.list_reminders(agent.id)] == ["other1"]
    finally:
        svc.delete(agent.id)
        db.close()


def test_real_docker_python_sandbox(token, monkeypatch):
    """run_python: sees the workspace (reads and writes the user's files),
    never the agent's keys; time limits; nothing left behind. Needs the sandbox
    image (built by the manager on first use)."""
    import asyncio

    from app.api import mcp
    from app.services import sandbox
    from app.services.agent_service import has_tool

    s = get_settings()
    if os.environ.get("SANDBOX_TEST_BASE_IMAGE"):
        monkeypatch.setattr(s, "sandbox_base_image", os.environ["SANDBOX_TEST_BASE_IMAGE"])
        monkeypatch.setattr(s, "sandbox_ca_file", os.environ.get("SANDBOX_TEST_CA_FILE", ""))
    if not sandbox.image_ready():
        pytest.skip("no sandbox image here (set SANDBOX_TEST_BASE_IMAGE to build it)")

    d = DockerService()
    db = session_factory()()
    svc = AgentService(db, d)
    agent = svc.create(name="it-python", description="", provider="deepseek", model="deepseek-chat", api_key="sk-secret-llm-key",
                       api_base="", telegram_token="", allow_from=[])  # fmt: skip
    try:
        svc.provision(agent.id)
        db.refresh(agent)
        assert agent.status == "running", agent.status_detail
        assert not has_tool(agent, "python")
        svc.set_tools(agent.id, python=True)
        assert has_tool(agent, "python") and has_tool(agent, "publish")
        d.write_files(agent.container_id, {"workspace/uploads/sales.csv": b"month,amount\njan,10\nfeb,32\n"})

        async def call(method, **params):
            return await mcp._handle(agent.id, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params})

        tools = asyncio.run(call("tools/list"))["result"]["tools"]
        assert {t["name"] for t in tools} == {"publish_website", "website_status", "run_python"}

        code = """
import os, pandas as pd, matplotlib.pyplot as plt
df = pd.read_csv("uploads/sales.csv")
print("total", df.amount.sum())
df.plot(x="month", y="amount").get_figure().savefig("chart.png")
for p in ["../config.json", "/root/.picoclaw/config.json", "/workspace/../config.json"]:
    print(p, os.path.exists(p))
print("env has key:", any("sk-secret" in v for v in os.environ.values()))
import socket
try:
    socket.create_connection(("%s", 18790), timeout=3)
    print("agent reachable: True")
except OSError:
    print("agent reachable: False")
""" % d.client.containers.get(agent.container_id).attrs["NetworkSettings"]["Networks"][get_settings().agent_network]["IPAddress"]
        r = asyncio.run(call("tools/call", name="run_python", arguments={"code": code}))["result"]
        text = r["content"][0]["text"]
        assert not r["isError"], text
        assert "total 42" in text and "chart.png" in text
        assert "../config.json False" in text and "/root/.picoclaw/config.json False" in text and "/workspace/../config.json False" in text
        assert "env has key: False" in text and "sk-secret" not in text
        assert "agent reachable: False" in text  # its own network: no way to the agents
        png = d.read_file(agent.container_id, "/root/.picoclaw/workspace/chart.png")
        assert png and png.startswith(b"\x89PNG")  # the agent has the file the code made

        r = sandbox.run(agent.id, agent.volume_name, "import time\nprint('start', flush=True)\ntime.sleep(30)", 2)
        assert r["timed_out"] and "start" in r["stdout"]
        r = sandbox.run(agent.id, agent.volume_name, "raise ValueError('boom')", 10)
        assert r["exit_code"] == 1 and "ValueError: boom" in r["stderr"]
        assert d.client.containers.list(all=True, filters={"label": "agent-manager.role=sandbox"}) == []

        svc.set_tools(agent.id, python=False)
        assert {t["name"] for t in asyncio.run(call("tools/list"))["result"]["tools"]} == {"publish_website", "website_status"}
        r = asyncio.run(call("tools/call", name="run_python", arguments={"code": "print(1)"}))
        assert r["error"]["code"] == -32602  # not this agent's tool
    finally:
        svc.delete(agent.id)
        db.close()
