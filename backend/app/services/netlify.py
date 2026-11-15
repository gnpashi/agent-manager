"""Publishing agent-built static sites to Netlify: one Netlify site per agent.

The agent builds files in workspace/site/. On "Publish" the manager zips that
folder and deploys it with the admin's Netlify token (stored encrypted in the
app settings). Agents never see the token: PicoClaw can't send auth headers
anyway, and a token in an agent's hands could be talked out of it.

API (https://api.netlify.com/api/v1, Bearer token):
  GET    /user                       check the token
  POST   /sites {"name": ...}        create a site (422 if the name is taken)
  POST   /sites/{id}/deploys         body = zip, Content-Type: application/zip
  GET    /deploys/{deploy_id}        poll until state == "ready" (or "error")
  DELETE /sites/{id}
"""

import io
import logging
import re
import time
import zipfile

import httpx
from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting
from ..settings import get_settings

log = logging.getLogger(__name__)

KEY_TOKEN = "netlify_token"
KEY_PREFIX = "netlify_prefix"
SITE_NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
USER_AGENT = "agent-manager (self-hosted PicoClaw manager)"


class NetlifyError(Exception):
    def __init__(self, message: str, status_code: int = 400):
        super().__init__(message)
        self.status_code = status_code


class NameTaken(NetlifyError):
    pass


# ----------------------------------------------------------------- settings
def get_config(db: Session) -> dict:
    tok = db.get(AppSetting, KEY_TOKEN)
    pre = db.get(AppSetting, KEY_PREFIX)
    token = crypto.decrypt(tok.value) if tok and tok.value else ""
    return {"token": token, "prefix": pre.value if pre else ""}


def save_config(db: Session, *, token: str | None, prefix: str | None) -> None:
    def put(key: str, value: str) -> None:
        row = db.get(AppSetting, key)
        if row:
            row.value = value
        else:
            db.add(AppSetting(key=key, value=value))

    if token is not None:
        put(KEY_TOKEN, crypto.encrypt(token.strip()) if token.strip() else "")
    if prefix is not None:
        p = prefix.strip().lower()
        if p and not SITE_NAME_RE.match(p) or len(p) > 30:
            raise NetlifyError("Prefix: lowercase letters, digits and dashes, up to 30 characters")
        put(KEY_PREFIX, p)
    db.commit()


# ----------------------------------------------------------------- API
def _api(token: str, method: str, path: str, **kw) -> httpx.Response:
    base = get_settings().netlify_api_base.rstrip("/")
    headers = {"Authorization": f"Bearer {token}", "User-Agent": USER_AGENT, **kw.pop("headers", {})}
    try:
        r = httpx.request(method, f"{base}{path}", headers=headers, timeout=kw.pop("timeout", 30), **kw)
    except httpx.HTTPError as e:
        raise NetlifyError(f"Could not reach Netlify ({e.__class__.__name__})", 502) from None
    if r.status_code == 401:
        raise NetlifyError("Netlify rejected the token (401). Check it in Settings.", 400)
    return r


def _error_text(r: httpx.Response) -> str:
    try:
        body = r.json()
    except ValueError:
        return f"HTTP {r.status_code}"
    if isinstance(body, dict):
        if body.get("errors"):
            return "; ".join(f"{k}: {', '.join(v) if isinstance(v, list) else v}" for k, v in body["errors"].items())
        return str(body.get("message") or body.get("error") or f"HTTP {r.status_code}")
    return f"HTTP {r.status_code}"


def check_token(token: str) -> dict:
    r = _api(token, "GET", "/user")
    if r.status_code != 200:
        raise NetlifyError(f"Netlify: {_error_text(r)}")
    u = r.json()
    return {"name": u.get("full_name") or u.get("slug") or ""}


def create_site(token: str, name: str) -> dict:
    r = _api(token, "POST", "/sites", json={"name": name})
    if r.status_code == 422:
        raise NameTaken(f"The name '{name}' is taken on Netlify ({_error_text(r)})")
    if r.status_code not in (200, 201):
        raise NetlifyError(f"Could not create the Netlify site: {_error_text(r)}")
    return r.json()


def get_site(token: str, site_id: str) -> dict | None:
    r = _api(token, "GET", f"/sites/{site_id}")
    if r.status_code == 404:
        return None
    if r.status_code != 200:
        raise NetlifyError(f"Netlify: {_error_text(r)}")
    return r.json()


def delete_site(token: str, site_id: str) -> None:
    r = _api(token, "DELETE", f"/sites/{site_id}")
    if r.status_code not in (200, 204, 404):
        raise NetlifyError(f"Could not delete the Netlify site: {_error_text(r)}")


def deploy_zip(token: str, site_id: str, zip_bytes: bytes, timeout: float = 180) -> dict:
    r = _api(
        token,
        "POST",
        f"/sites/{site_id}/deploys",
        content=zip_bytes,
        headers={"Content-Type": "application/zip"},
        timeout=120,
    )
    if r.status_code == 404:
        raise NetlifyError("Netlify site not found", 404)
    if r.status_code not in (200, 201):
        raise NetlifyError(f"Netlify deploy failed: {_error_text(r)}")
    deploy = r.json()
    # The upload response doesn't mean it's live: wait for "ready".
    deadline = time.monotonic() + timeout
    delay = 1.0
    while deploy.get("state") not in ("ready", "error"):
        if time.monotonic() > deadline:
            raise NetlifyError(f"Netlify is still processing the deploy (state: {deploy.get('state')}). Check again in a minute.", 504)
        time.sleep(delay)
        delay = min(delay * 1.5, 5)
        rr = _api(token, "GET", f"/deploys/{deploy['id']}")
        if rr.status_code == 200:
            deploy = rr.json()
    if deploy.get("state") == "error":
        raise NetlifyError(f"Netlify deploy failed: {deploy.get('error_message') or 'unknown error'}")
    return deploy


# ----------------------------------------------------------------- packaging
def build_zip(site_tar: bytes, *, max_files: int, max_bytes: int) -> tuple[bytes, dict]:
    """Turn a docker get_archive of workspace/site into a zip of its contents.
    Only regular files; links and special files are skipped and reported."""
    import tarfile

    out = io.BytesIO()
    info = {"files": 0, "bytes": 0, "skipped": [], "has_index": False}
    with tarfile.open(fileobj=io.BytesIO(site_tar)) as tar, zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for m in tar:
            rel = m.name.split("/", 1)[1] if "/" in m.name else ""  # strip the leading "site/"
            if not rel or m.isdir():
                continue
            parts = rel.split("/")
            if any(p in ("", ".", "..") for p in parts) or rel.startswith("/"):
                info["skipped"].append(f"{rel} (unsafe path)")
                continue
            if not m.isfile():
                info["skipped"].append(f"{rel} (link or special file)")
                continue
            if info["files"] >= max_files:
                raise NetlifyError(f"Too many files (max {max_files})")
            info["bytes"] += m.size
            if info["bytes"] > max_bytes:
                raise NetlifyError(f"Site is too large (max {max_bytes // (1024 * 1024)} MB)")
            f = tar.extractfile(m)
            z.writestr(rel, f.read() if f else b"")
            info["files"] += 1
            if rel == "index.html":
                info["has_index"] = True
    return out.getvalue(), info


def site_name_for(prefix: str, agent_name: str, attempt: int = 0) -> str:
    base = f"{prefix}-{agent_name}" if prefix else agent_name
    base = base[:58].strip("-")
    return base if attempt == 0 else f"{base}-{attempt + 1}"
