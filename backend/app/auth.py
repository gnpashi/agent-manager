import hmac
import time
from collections import defaultdict, deque

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import HTTPException, Request, WebSocket

from .settings import get_settings

_ph = PasswordHasher()
_attempts: dict[str, deque] = defaultdict(deque)
MAX_ATTEMPTS = 5
WINDOW = 15 * 60


def _rate_limited(ip: str) -> bool:
    q = _attempts[ip]
    now = time.monotonic()
    while q and now - q[0] > WINDOW:
        q.popleft()
    return len(q) >= MAX_ATTEMPTS


def verify_login(request: Request, username: str, password: str) -> bool:
    ip = request.client.host if request.client else "unknown"
    if _rate_limited(ip):
        raise HTTPException(429, "Too many login attempts. Try again later.")
    s = get_settings()
    ok_user = hmac.compare_digest(username.encode(), s.admin_username.encode())
    try:
        ok_pw = _ph.verify(s.admin_password_hash, password)
    except (VerifyMismatchError, InvalidHashError):
        ok_pw = False
    if ok_user and ok_pw:
        _attempts.pop(ip, None)
        return True
    _attempts[ip].append(time.monotonic())
    return False


def require_admin(request: Request) -> str:
    user = request.session.get("user")
    if not user:
        raise HTTPException(401, "Not logged in")
    # CSRF defence in addition to SameSite=Strict: state-changing requests must
    # carry a custom header, which a cross-site form cannot set.
    if request.method not in ("GET", "HEAD", "OPTIONS") and request.headers.get("x-requested-with") != "agent-manager":
        raise HTTPException(403, "Missing X-Requested-With header")
    return user


def ws_admin(ws: WebSocket) -> str | None:
    return ws.session.get("user")
