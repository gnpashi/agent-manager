"""Resilient `docker logs -f` follower.

A follow stream can be cut by anything between us and the Docker daemon
(docker-socket-proxy/HAProxy idle timeouts, daemon restarts, container
restarts). This follower reconnects on its own and resumes from the last
timestamp it delivered, dropping lines it already sent, so the browser sees one
continuous log.
"""

import logging
import threading
from collections.abc import Callable

log = logging.getLogger(__name__)


def parse_ts(token: str) -> tuple[int, int] | None:
    """Parse Docker's RFC3339Nano timestamp prefix into (unix_seconds, nanos).

    Docker trims trailing zeros from the fraction, so string comparison is not
    safe; compare the parsed tuples instead.
    """
    from datetime import datetime, timezone

    if len(token) < 20 or token[4] != "-" or "T" not in token:
        return None
    try:
        main, _, rest = token.partition(".")
        frac = ""
        if rest:
            frac = rest.rstrip("Z")
            for sep in ("+", "-"):
                frac = frac.split(sep)[0]
        dt = datetime.strptime(main.rstrip("Z"), "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
        return int(dt.timestamp()), int((frac + "000000000")[:9]) if frac else 0
    except ValueError:
        return None


class LogFollower:
    def __init__(
        self,
        open_stream: Callable[..., object],
        emit: Callable[[str], None],
        *,
        tail: int = 100,
        retry_delay: float = 2.0,
    ):
        """open_stream(tail=..., since=...) must return an iterable of byte
        chunks with a .close() method (docker-py's CancellableStream)."""
        self.open_stream = open_stream
        self.emit = emit
        self.tail = tail
        self.retry_delay = retry_delay
        self.reconnects = 0
        self._stop = threading.Event()
        self._stream = None
        self._lock = threading.Lock()
        self._last: tuple[int, int] | None = None

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            s = self._stream
        if s is not None:
            try:
                s.close()  # unblocks a read waiting for the next log line
            except Exception:  # noqa: BLE001
                pass

    def run(self) -> None:
        first = True
        while not self._stop.is_set():
            try:
                if self._last is None:
                    stream = self.open_stream(tail=self.tail, since=None)
                else:
                    sec, _ = self._last
                    stream = self.open_stream(tail="all", since=max(sec, 1))
                with self._lock:
                    self._stream = stream
                if self._stop.is_set():
                    break
                if not first:
                    self.reconnects += 1
                first = False
                self._consume(stream)
            except Exception as e:  # noqa: BLE001
                if self._stop.is_set():
                    break
                log.info("log stream interrupted (%s); reconnecting", e.__class__.__name__)
            finally:
                with self._lock:
                    s, self._stream = self._stream, None
                if s is not None:
                    try:
                        s.close()
                    except Exception:  # noqa: BLE001
                        pass
            self._stop.wait(self.retry_delay)

    def _consume(self, stream) -> None:
        buf = ""
        for chunk in stream:
            if self._stop.is_set():
                return
            buf += chunk.decode(errors="replace") if isinstance(chunk, bytes) else str(chunk)
            *lines, buf = buf.split("\n")
            out = []
            for line in lines:
                ts = parse_ts(line.split(" ", 1)[0])
                if ts is not None:
                    if self._last is not None and ts <= self._last:
                        continue  # already delivered before a reconnect
                    self._last = ts
                out.append(line + "\n")
            if out:
                self.emit("".join(out))


def follow_until_stopped(follower: LogFollower) -> threading.Thread:
    t = threading.Thread(target=follower.run, daemon=True, name="log-follower")
    t.start()
    return t

