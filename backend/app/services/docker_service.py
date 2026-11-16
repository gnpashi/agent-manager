"""Thin wrapper over the Docker SDK. Everything agent-specific is labelled so the
manager never touches containers or volumes it did not create."""

import io
import tarfile
import time

import docker
from docker.errors import APIError, ImageNotFound, NotFound

from ..settings import get_settings

LABEL = "agent-manager"
LABEL_ID = "agent-manager.id"
PICOCLAW_HOME = "/root/.picoclaw"
HEALTH_URL = "http://127.0.0.1:18790/health"
MANAGER_ALIAS = "agent-manager"


class DockerService:
    def __init__(self, client: docker.DockerClient | None = None):
        self.client = client or docker.from_env()
        self.s = get_settings()

    # ---------- setup ----------
    def ensure_chat_network(self) -> None:
        """Internal bridge (no route out) shared by the agents and the manager, so
        the manager can reach each agent's pico chat endpoint. The agents' egress
        network stays separate."""
        try:
            net = self.client.networks.get(self.s.chat_network)
        except NotFound:
            net = self.client.networks.create(
                self.s.chat_network, driver="bridge", internal=True, labels={LABEL: "true"}
            )
        me = self._own_container()
        if me is not None:
            # Agents reach the manager (MCP tools) as http://agent-manager:8000.
            me.reload()
            attached = me.attrs["NetworkSettings"]["Networks"].get(self.s.chat_network)
            if attached is not None and MANAGER_ALIAS not in (attached.get("Aliases") or []):
                net.disconnect(me)  # attached by an older version without the alias
                attached = None
            if attached is None:
                net.connect(me, aliases=[MANAGER_ALIAS])

    def _own_container(self):
        """The manager's own container when it runs in Docker, else None."""
        import socket

        try:
            return self.client.containers.get(socket.gethostname())
        except (NotFound, APIError):
            return None

    def connect_chat(self, container_id: str) -> None:
        self.ensure_chat_network()
        net = self.client.networks.get(self.s.chat_network)
        c = self.client.containers.get(container_id)
        if self.s.chat_network not in c.attrs["NetworkSettings"]["Networks"]:
            net.connect(c)

    def chat_address(self, container_id: str) -> str | None:
        """IP of the agent on the chat network (None if not attached/running)."""
        try:
            c = self.client.containers.get(container_id)
        except NotFound:
            return None
        n = c.attrs["NetworkSettings"]["Networks"].get(self.s.chat_network) or {}
        return n.get("IPAddress") or None

    def ensure_network(self) -> None:
        try:
            self.client.networks.get(self.s.agent_network)
        except NotFound:
            # Bridge network with egress only. No published ports, no other services attached.
            self.client.networks.create(
                self.s.agent_network,
                driver="bridge",
                labels={LABEL: "true"},
                options={"com.docker.network.bridge.enable_icc": "false"},
            )

    def ensure_image(self, image: str) -> None:
        try:
            self.client.images.get(image)
        except ImageNotFound:
            self.client.images.pull(image)

    # ---------- volumes ----------
    def create_volume(self, name: str, agent_id: str) -> None:
        self.client.volumes.create(name, labels={LABEL: "true", LABEL_ID: agent_id})

    def remove_volume(self, name: str) -> None:
        try:
            self.client.volumes.get(name).remove(force=True)
        except NotFound:
            pass

    def export_volume(self, container_id: str) -> bytes:
        """Return a tar stream of the agent's PicoClaw home directory."""
        c = self.client.containers.get(container_id)
        stream, _ = c.get_archive(PICOCLAW_HOME)
        return b"".join(stream)

    # ---------- containers ----------
    def run_onboard(self, image: str, volume: str, agent_id: str) -> str:
        """Run `picoclaw onboard` once so the volume gets the default workspace
        (AGENTS.md, skills, memory dirs). Returns its output."""
        out = self.client.containers.run(
            image,
            entrypoint=["picoclaw", "onboard"],
            volumes={volume: {"bind": PICOCLAW_HOME, "mode": "rw"}},
            labels={LABEL: "true", LABEL_ID: agent_id, "agent-manager.role": "onboard"},
            network_disabled=True,
            remove=True,
            stdout=True,
            stderr=True,
            mem_limit=self.s.agent_mem_limit,
        )
        return out.decode(errors="replace") if isinstance(out, bytes) else str(out)

    def create_agent_container(
        self, *, agent_id: str, name: str, image: str, volume: str, mem_limit: str, cpus: float
    ) -> str:
        c = self.client.containers.create(
            image,
            name=f"picoclaw-{name}",
            # Official image entrypoint runs `picoclaw gateway` once config.json exists.
            environment={"PICOCLAW_GATEWAY_HOST": "0.0.0.0", "TZ": self.s.agent_timezone},
            volumes={volume: {"bind": PICOCLAW_HOME, "mode": "rw"}},
            labels={LABEL: "true", LABEL_ID: agent_id, "agent-manager.role": "agent"},
            network=self.s.agent_network,
            mem_limit=mem_limit,
            memswap_limit=mem_limit,
            nano_cpus=int(cpus * 1e9),
            pids_limit=self.s.agent_pids_limit,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            restart_policy={"Name": "unless-stopped"},
            healthcheck={
                "test": ["CMD", "wget", "-q", "-O", "/dev/null", HEALTH_URL],
                "interval": 15 * 10**9,
                "timeout": 3 * 10**9,
                "retries": 3,
                "start_period": 10 * 10**9,
            },
            log_config={"type": "json-file", "config": {"max-size": "5m", "max-file": "2"}},
        )
        self.connect_chat(c.id)
        return c.id

    def write_files(self, container_id: str, files: dict[str, bytes], dest: str = PICOCLAW_HOME) -> None:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tar:
            # Explicit parent directory entries, so nested paths (e.g. a new
            # skills/<name>/SKILL.md) extract even when the folder is new.
            dirs = sorted({"/".join(p.split("/")[:i]) for p in files for i in range(1, p.count("/") + 1)})
            for d in dirs:
                info = tarfile.TarInfo(d)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                info.mtime = int(time.time())
                tar.addfile(info)
            for path, data in files.items():
                info = tarfile.TarInfo(path)
                info.size = len(data)
                info.mode = 0o600
                info.mtime = int(time.time())
                tar.addfile(info, io.BytesIO(data))
        buf.seek(0)
        self.client.containers.get(container_id).put_archive(dest, buf.getvalue())

    def get_archive(self, container_id: str, path: str) -> bytes:
        stream, _ = self.client.containers.get(container_id).get_archive(path)
        return b"".join(stream)

    def put_archive(self, container_id: str, path: str, data: bytes) -> None:
        self.client.containers.get(container_id).put_archive(path, data)

    def read_file(self, container_id: str, path: str) -> bytes | None:
        """Read one file from a container (running or stopped). None if missing."""
        c = self.client.containers.get(container_id)
        try:
            stream, _ = c.get_archive(path)
        except NotFound:
            return None
        with tarfile.open(fileobj=io.BytesIO(b"".join(stream))) as tar:
            member = tar.next()
            if member is None or not member.isfile():
                return None
            f = tar.extractfile(member)
            return f.read() if f else None

    def write_file(self, container_id: str, path: str, data: bytes) -> None:
        directory, _, name = path.rpartition("/")
        self.write_files(container_id, {name: data}, dest=directory or "/")

    def remove_path(self, container_id: str, path: str) -> bool:
        """Delete a path inside a running container. False if not possible."""
        try:
            c = self.client.containers.get(container_id)
            if c.status != "running":
                return False
            return c.exec_run(["rm", "-rf", path]).exit_code == 0
        except (NotFound, APIError):
            return False

    def start(self, container_id: str) -> None:
        self.client.containers.get(container_id).start()

    def stop(self, container_id: str, timeout: int = 10) -> None:
        try:
            self.client.containers.get(container_id).stop(timeout=timeout)
        except NotFound:
            pass

    def restart(self, container_id: str) -> None:
        self.client.containers.get(container_id).restart(timeout=10)

    def remove_container(self, container_id: str) -> None:
        try:
            self.client.containers.get(container_id).remove(force=True)
        except NotFound:
            pass

    def container_env(self, container_id: str) -> dict[str, str]:
        env = self.client.containers.get(container_id).attrs.get("Config", {}).get("Env") or []
        return dict(e.split("=", 1) for e in env if "=" in e)

    def inspect(self, container_id: str) -> dict | None:
        try:
            c = self.client.containers.get(container_id)
        except NotFound:
            return None
        state = c.attrs.get("State", {})
        return {
            "status": state.get("Status"),  # created|running|exited|restarting|...
            "health": (state.get("Health") or {}).get("Status"),  # starting|healthy|unhealthy
            "started_at": state.get("StartedAt"),
            "exit_code": state.get("ExitCode"),
            "restart_count": c.attrs.get("RestartCount", 0),
            "oom_killed": state.get("OOMKilled", False),
        }

    def wait_healthy(self, container_id: str, timeout: int) -> tuple[bool, str]:
        deadline = time.monotonic() + timeout
        last = ""
        while time.monotonic() < deadline:
            info = self.inspect(container_id)
            if info is None:
                return False, "container disappeared"
            last = f"{info['status']}/{info['health']}"
            if info["status"] == "running" and info["health"] == "healthy":
                return True, last
            if info["status"] in ("exited", "dead") or info["health"] == "unhealthy":
                return False, last
            time.sleep(1)
        return False, f"timed out ({last})"

    def logs(self, container_id: str, tail: int = 200) -> str:
        try:
            c = self.client.containers.get(container_id)
        except NotFound:
            return ""
        return c.logs(tail=tail, timestamps=True).decode(errors="replace")

    def stream_logs(self, container_id: str, tail: int | str = 100, since: float | int | None = None):
        c = self.client.containers.get(container_id)
        return c.logs(stream=True, follow=True, tail=tail, since=since, timestamps=True)

    def stats(self, container_id: str) -> dict | None:
        try:
            c = self.client.containers.get(container_id)
            if c.status != "running":
                return None
            st = c.stats(stream=False)
        except (NotFound, APIError):
            return None
        mem = st.get("memory_stats", {})
        usage = mem.get("usage", 0) - (mem.get("stats", {}) or {}).get("inactive_file", 0)
        cpu, pre = st.get("cpu_stats", {}), st.get("precpu_stats", {})
        cpu_delta = cpu.get("cpu_usage", {}).get("total_usage", 0) - pre.get("cpu_usage", {}).get("total_usage", 0)
        sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
        ncpu = cpu.get("online_cpus") or 1
        cpu_pct = (cpu_delta / sys_delta) * ncpu * 100 if sys_delta > 0 else 0.0
        return {
            "memory_bytes": max(usage, 0),
            "memory_limit_bytes": mem.get("limit", 0),
            "cpu_percent": round(cpu_pct, 2),
        }

    def managed_containers(self) -> list:
        return self.client.containers.list(all=True, filters={"label": f"{LABEL}=true"})

    def managed_volumes(self) -> list:
        return self.client.volumes.list(filters={"label": f"{LABEL}=true"})
