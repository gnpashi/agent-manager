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
        assert meta["agents"] == [{"name": "it-backup", "has_data": True, "image": agent.image}]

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
