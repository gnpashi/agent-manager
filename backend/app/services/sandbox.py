"""Python for agents, in a throw-away sandbox.

The agent calls the run_python tool (served by the manager's MCP server). Each
run is a new container from the sandbox image that sees only the agent's
workspace (mounted at /workspace with a volume *subpath*), never the agent's
config.json with its API keys, which sits next to the workspace in the same
volume. The container has no capabilities, a read-only root, limits on memory,
CPU, processes and time, and is removed afterwards.

The image (Python + common libraries) is built by the manager the first time
an agent gets Python, and again only when its recipe changes.
"""

import hashlib
import io
import json
import logging
import os
import tarfile
import threading
import time

import docker
from docker.types import Mount

from ..settings import get_settings
from .docker_service import LABEL, LABEL_ID

log = logging.getLogger(__name__)

PACKAGES = [
    "numpy", "pandas", "matplotlib", "openpyxl", "xlsxwriter", "pypdf", "python-docx", "python-pptx",
    "pillow", "requests", "beautifulsoup4", "reportlab", "python-bidi",
]  # fmt: skip

# Runs the agent's code (from an environment variable: the root filesystem is
# read-only), then lists the workspace files it created or changed.
RUNNER = r"""
import json, os, sys, time, traceback
start = time.time() - 1
code = os.environ.pop("AM_CODE", "")
os.chdir("/workspace")
rc = 0
try:
    exec(compile(code, "<code>", "exec"), {"__name__": "__main__"})
except SystemExit as e:
    rc = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
except BaseException:
    traceback.print_exc()
    rc = 1
changed = []
for root, dirs, files in os.walk("/workspace"):
    dirs[:] = [d for d in dirs if d != "skills" and not d.startswith(".")]
    for f in files:
        p = os.path.join(root, f)
        try:
            if os.path.getmtime(p) >= start:
                changed.append(os.path.relpath(p, "/workspace"))
        except OSError:
            pass
    if len(changed) > 100:
        break
sys.stdout.flush()
sys.stderr.flush()
print("\n__AM_FILES__" + json.dumps(sorted(changed)[:100]))
sys.exit(rc)
"""

MAX_CODE = 100_000  # characters (passed in an environment variable)
MAX_OUT = 12_000
MAX_ERR = 6_000


class SandboxError(Exception):
    pass


class SandboxNotReady(SandboxError):
    pass


def dockerfile() -> str:
    s = get_settings()
    ca = "COPY ca.crt /usr/local/share/ca-certificates/extra.crt\nENV PIP_CERT=/usr/local/share/ca-certificates/extra.crt\n" if s.sandbox_ca_file else ""
    return (
        f"FROM {s.sandbox_base_image}\n{ca}"
        "ARG HTTP_PROXY\nARG HTTPS_PROXY\n"
        f"RUN pip install --no-cache-dir {' '.join(PACKAGES)}\n"
        "ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MPLBACKEND=Agg HOME=/tmp MPLCONFIGDIR=/tmp\n"
        "WORKDIR /workspace\n"
    )


def image_tag() -> str:
    s = get_settings()
    if s.sandbox_image:
        return s.sandbox_image  # a prebuilt image chosen in .env
    return "agent-manager/python-sandbox:" + hashlib.sha256(dockerfile().encode()).hexdigest()[:12]


# ------------------------------------------------------------------ image
_build_lock = threading.Lock()
_build_state = {"building": False, "error": ""}


def _client() -> docker.DockerClient:
    # A volume *subpath* mount needs API 1.45+, newer than docker-py's default.
    return docker.from_env(version="auto")


def image_ready(client=None) -> bool:
    try:
        (client or _client()).images.get(image_tag())
        return True
    except docker.errors.ImageNotFound:
        return False


def status() -> dict:
    return {"ready": image_ready(), "building": _build_state["building"], "error": _build_state["error"], "image": image_tag()}


def ensure_image() -> None:
    """Build (or pull) the sandbox image if it isn't here. Blocking; run it in a
    thread. Concurrent calls wait for the one build."""
    with _build_lock:
        client = _client()
        if image_ready(client):
            return
        s = get_settings()
        _build_state.update(building=True, error="")
        try:
            if s.sandbox_image:
                log.info("pulling the sandbox image %s", s.sandbox_image)
                client.images.pull(s.sandbox_image)
                return
            log.info("building the Python sandbox image %s (a few minutes)", image_tag())
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w") as tar:
                for name, data in [("Dockerfile", dockerfile().encode())] + (
                    [("ca.crt", open(s.sandbox_ca_file, "rb").read())] if s.sandbox_ca_file else []
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(data)
                    tar.addfile(info, io.BytesIO(data))
            buf.seek(0)
            args = {k: os.environ[k] for k in ("HTTP_PROXY", "HTTPS_PROXY") if os.environ.get(k)}
            # Behind a proxy on this machine (e.g. 127.0.0.1), the build must share its network to reach it.
            net = {"network_mode": "host"} if args else {}
            client.images.build(fileobj=buf, custom_context=True, tag=image_tag(), rm=True, forcerm=True, buildargs=args, pull=True, **net)
            log.info("sandbox image %s ready", image_tag())
        except Exception as e:  # noqa: BLE001
            _build_state["error"] = str(e)[:500]
            log.exception("could not prepare the sandbox image")
            raise SandboxError(f"Could not prepare Python: {e}") from None
        finally:
            _build_state["building"] = False


def ensure_image_in_background() -> None:
    def run():
        try:
            ensure_image()
        except SandboxError:
            pass

    threading.Thread(target=run, name="sandbox-image", daemon=True).start()


# ------------------------------------------------------------------ running
_global = threading.BoundedSemaphore(4)
_per_agent: dict[str, threading.BoundedSemaphore] = {}
_per_agent_lock = threading.Lock()


def _agent_slot(agent_id: str) -> threading.BoundedSemaphore:
    with _per_agent_lock:
        return _per_agent.setdefault(agent_id, threading.BoundedSemaphore(2))


def run(agent_id: str, volume: str, code: str, timeout: int) -> dict:
    """Run `code` with the agent's workspace at /workspace. Returns exit_code,
    stdout, stderr, files (created or changed) and timed_out."""
    s = get_settings()
    if len(code) > MAX_CODE:
        raise SandboxError(f"The code is too long (max {MAX_CODE} characters). Put it in a file and run that.")
    timeout = max(1, min(int(timeout or s.sandbox_timeout), s.sandbox_max_timeout))
    client = _client()
    if not image_ready(client):
        ensure_image_in_background()
        raise SandboxNotReady("Python is being installed on the server (only the first time, a few minutes). Try again shortly.")
    slot = _agent_slot(agent_id)
    if not slot.acquire(timeout=30):
        raise SandboxError("Two runs are already going for you; wait for them to finish.")
    try:
        if not _global.acquire(timeout=60):
            raise SandboxError("The server is busy running code; try again in a minute.")
        try:
            return _run(client, agent_id, volume, code, timeout)
        finally:
            _global.release()
    finally:
        slot.release()


SANDBOX_NETWORK = "picoclaw-sandbox"


def _ensure_network(client) -> str:
    """Internet, but the sandboxes can't reach each other or the agents (no
    inter-container traffic on this bridge)."""
    try:
        client.networks.get(SANDBOX_NETWORK)
    except docker.errors.NotFound:
        try:
            client.networks.create(SANDBOX_NETWORK, driver="bridge", labels={LABEL: "true"},
                                   options={"com.docker.network.bridge.enable_icc": "false"})  # fmt: skip
        except docker.errors.APIError as e:
            if "already exists" not in str(e):
                raise
    return SANDBOX_NETWORK


def _run(client, agent_id: str, volume: str, code: str, timeout: int) -> dict:
    s = get_settings()
    mount = Mount(target="/workspace", source=volume, type="volume")
    mount["VolumeOptions"] = {"Subpath": "workspace", "NoCopy": True}  # never the keys next to it
    net = {"network": _ensure_network(client)} if s.sandbox_network else {"network_mode": "none"}
    try:
        c = client.containers.create(
            image_tag(),
            command=["python", "-c", RUNNER],
            environment={"AM_CODE": code},
            mounts=[mount],
            working_dir="/workspace",
            labels={LABEL: "true", LABEL_ID: agent_id, "agent-manager.role": "sandbox"},
            mem_limit=s.sandbox_memory,
            memswap_limit=s.sandbox_memory,
            nano_cpus=int(s.sandbox_cpus * 1e9),
            pids_limit=128,
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            read_only=True,
            tmpfs={"/tmp": "size=256m"},
            **net,
        )
    except docker.errors.APIError as e:
        if "Subpath" in str(e) or "subpath" in str(e):
            raise SandboxError("Python needs Docker 26 or newer on the server.") from None
        raise
    started = time.monotonic()
    timed_out = False
    try:
        c.start()
        try:
            res = c.wait(timeout=timeout)
            exit_code = res.get("StatusCode", 1)
        except Exception:  # noqa: BLE001 - requests' ReadTimeout: still running
            timed_out = True
            exit_code = 124
            try:
                c.kill()
            except Exception:  # noqa: BLE001
                pass
        out = c.logs(stdout=True, stderr=False).decode(errors="replace")
        err = c.logs(stdout=False, stderr=True).decode(errors="replace")
        try:
            c.reload()
            if c.attrs.get("State", {}).get("OOMKilled"):
                err += "\n(The code ran out of memory.)"
        except Exception:  # noqa: BLE001
            pass
    finally:
        try:
            c.remove(force=True)
        except Exception:  # noqa: BLE001
            pass
    files: list[str] = []
    marker = out.rfind("\n__AM_FILES__")
    if marker >= 0:
        try:
            files = json.loads(out[marker + len("\n__AM_FILES__") :].strip() or "[]")
        except ValueError:
            pass
        out = out[:marker]
    return {
        "exit_code": exit_code,
        "stdout": out[-MAX_OUT:] if len(out) > MAX_OUT else out,
        "stdout_truncated": len(out) > MAX_OUT,
        "stderr": err[-MAX_ERR:] if len(err) > MAX_ERR else err,
        "files": files,
        "timed_out": timed_out,
        "seconds": round(time.monotonic() - started, 1),
    }


def describe(result: dict, timeout: int) -> str:
    """The tool's answer to the agent."""
    parts = []
    if result["timed_out"]:
        parts.append(f"Stopped after {timeout} seconds (time limit). Make it faster or pass a larger timeout_seconds.")
    parts.append(f"Exit code: {result['exit_code']} ({result['seconds']}s)")
    if result["stdout"].strip():
        parts.append(("Output (last part):\n" if result["stdout_truncated"] else "Output:\n") + result["stdout"].rstrip())
    if result["stderr"].strip():
        parts.append("Errors:\n" + result["stderr"].rstrip())
    if result["files"]:
        parts.append(
            "Files created or changed in your workspace: " + ", ".join(result["files"])
            + ". To give one to the user, send it with your send_file tool."
        )
    return "\n\n".join(parts)
