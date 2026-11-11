import os
import socket
import threading
import time

import pytest

from app.services.log_stream import LogFollower, parse_ts


def test_parse_ts_handles_trimmed_fractions():
    a = parse_ts("2026-11-11T15:13:41.7157Z")
    b = parse_ts("2026-11-11T15:13:41.715756193Z")
    assert a == (a[0], 715700000) and b[1] == 715756193 and a < b
    assert parse_ts("not-a-timestamp") is None


class FakeStream:
    def __init__(self, chunks, fail=False):
        self.chunks, self.fail, self.closed = chunks, fail, False

    def __iter__(self):
        yield from self.chunks
        if self.fail:
            raise ConnectionResetError("proxy closed idle connection")

    def close(self):
        self.closed = True


def test_follower_reconnects_without_duplicates():
    l1 = b"2026-11-11T10:00:00.1Z one\n2026-11-11T10:00:00.2Z two\n"
    streams = [
        FakeStream([l1[:20], l1[20:]], fail=True),  # split mid-line, then the proxy cuts it
        # Resume from `since` (whole seconds) replays lines we already sent.
        FakeStream([b"2026-11-11T10:00:00.1Z one\n2026-11-11T10:00:00.2Z two\n2026-11-11T10:00:05Z three\n"]),
    ]
    calls, out = [], []
    f = LogFollower(None, out.append, retry_delay=0.01)

    def open_stream(tail, since):
        calls.append((tail, since))
        if not streams:
            f.stop()
            raise RuntimeError("done")
        return streams.pop(0)

    f.open_stream = open_stream
    f.run()
    text = "".join(out)
    assert text.count("one") == 1 and text.count("two") == 1 and text.count("three") == 1
    assert calls[0] == (100, None) and calls[1][0] == "all" and calls[1][1] > 0
    assert f.reconnects >= 1


# ---- real Docker behind a proxy that kills idle connections (like HAProxy timeouts) ----
docker = pytest.importorskip("docker")


def _docker_ok():
    try:
        c = docker.from_env()
        c.ping()
        c.images.get("agent-manager/fake-picoclaw:test")
        return True
    except Exception:  # noqa: BLE001
        return False


class IdleKillingProxy:
    """TCP -> /var/run/docker.sock forwarder that drops connections idle for `idle` seconds."""

    def __init__(self, idle: float):
        self.idle = idle
        self.srv = socket.socket()
        self.srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.srv.bind(("127.0.0.1", 0))
        self.srv.listen(16)
        self.port = self.srv.getsockname()[1]
        self.kills = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                c, _ = self.srv.accept()
            except OSError:
                return
            u = socket.socket(socket.AF_UNIX)
            u.connect("/var/run/docker.sock")
            threading.Thread(target=self._pipe, args=(c, u), daemon=True).start()

    def _pipe(self, a, b):
        import select

        last = time.monotonic()
        try:
            while True:
                r, _, _ = select.select([a, b], [], [], 0.2)
                if not r:
                    if time.monotonic() - last > self.idle:
                        self.kills += 1
                        break
                    continue
                last = time.monotonic()
                for s in r:
                    data = s.recv(65536)
                    if not data:
                        return
                    (b if s is a else a).sendall(data)
        finally:
            a.close()
            b.close()

    def close(self):
        self.srv.close()


_ok = _docker_ok()
if not _ok and os.environ.get("REQUIRE_DOCKER_TESTS") == "1":
    raise RuntimeError("REQUIRE_DOCKER_TESTS=1 but Docker or the fake PicoClaw image is not available")


@pytest.mark.skipif(not _ok, reason="Docker or fake PicoClaw image not available")
def test_follower_survives_proxy_idle_timeout():
    local = docker.from_env()
    ctr = local.containers.run(
        "agent-manager/fake-picoclaw:test", entrypoint=["/usr/local/bin/picoclaw", "quiet"], detach=True
    )
    proxy = IdleKillingProxy(idle=1.5)
    try:
        client = docker.DockerClient(base_url=f"tcp://127.0.0.1:{proxy.port}")
        out = []
        f = LogFollower(
            lambda tail, since: client.containers.get(ctr.id).logs(
                stream=True, follow=True, tail=tail, since=since, timestamps=True
            ),
            out.append,
            retry_delay=0.2,
        )
        t = threading.Thread(target=f.run, daemon=True)
        t.start()
        time.sleep(2.5)  # stay idle long enough for the proxy to cut the stream
        # New output after the cut: a restart logs a second "quiet: started".
        ctr.restart(timeout=1)
        deadline = time.time() + 10
        while time.time() < deadline and "".join(out).count("quiet: started") < 2:
            time.sleep(0.2)
        f.stop()
        t.join(5)
        text = "".join(out)
        assert proxy.kills >= 1, "proxy never cut the idle stream; test is not exercising the bug"
        assert text.count("quiet: started") == 2, text
        assert f.reconnects >= 1
        assert not t.is_alive()
    finally:
        proxy.close()
        ctr.remove(force=True)
