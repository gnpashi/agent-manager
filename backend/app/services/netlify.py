"""Publishing agent-built static sites to Netlify: one Netlify site per agent.

The agent builds files in workspace/site/. On "Publish" the manager uploads that
folder (file-digest deploy) and deploys it with the admin's Netlify token (stored encrypted in the
app settings). Agents never see the token: PicoClaw can't send auth headers
anyway, and a token in an agent's hands could be talked out of it.

API (https://api.netlify.com/api/v1, Bearer token):
  GET    /user                       check the token
  POST   /sites {"name": ...}        create a site (422 if the name is taken)
  POST   /sites/{id}/deploys         {"files": {"/path": sha1}} -> "required" sha1s
  PUT    /deploys/{deploy_id}/files/{path}   upload each required file
  GET    /deploys/{deploy_id}        poll until state == "ready" (or "error")
  DELETE /sites/{id}
"""

import io
import logging
import re
import time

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


def _wait_ready(token: str, deploy: dict, timeout: float) -> dict:
    """The upload responses don't mean it's live: wait for state "ready"."""
    deadline = time.monotonic() + timeout
    delay = 1.0
    while deploy.get("state") not in ("ready", "error"):
        if time.monotonic() > deadline:
            raise NetlifyError(
                f"Netlify is still processing the deploy (state: {deploy.get('state')}). Check again in a minute.", 504
            )
        time.sleep(delay)
        delay = min(delay * 1.5, 5)
        rr = _api(token, "GET", f"/deploys/{deploy['id']}")
        if rr.status_code == 200:
            deploy = rr.json()
    if deploy.get("state") == "error":
        raise NetlifyError(f"Netlify deploy failed: {deploy.get('error_message') or 'unknown error'}")
    return deploy


def deploy_files(token: str, site_id: str, files: dict[str, bytes], timeout: float = 180) -> dict:
    """Deploy with file digests (what Netlify recommends over zip uploads; zip
    deploys have been seen serving index.html as plain text).

    1. POST /sites/{id}/deploys {"files": {"/path": sha1}} -> deploy with "required" sha1s
    2. PUT  /deploys/{deploy_id}/files/{path} for each file Netlify doesn't have yet
    3. wait for state "ready"
    Unchanged files are not uploaded again.
    """
    import hashlib
    from urllib.parse import quote

    digests = {f"/{path}": hashlib.sha1(data).hexdigest() for path, data in files.items()}
    r = _api(token, "POST", f"/sites/{site_id}/deploys", json={"files": digests}, timeout=60)
    if r.status_code == 404:
        raise NetlifyError("Netlify site not found", 404)
    if r.status_code not in (200, 201):
        raise NetlifyError(f"Netlify deploy failed: {_error_text(r)}")
    deploy = r.json()
    required = set(deploy.get("required") or [])
    uploaded = 0
    for path, data in files.items():
        if digests[f"/{path}"] not in required:
            continue
        rr = _api(
            token,
            "PUT",
            f"/deploys/{deploy['id']}/files/{quote(path, safe='/')}",
            content=data,
            headers={"Content-Type": "application/octet-stream"},
            timeout=120,
        )
        if rr.status_code not in (200, 201):
            raise NetlifyError(f"Upload of {path} failed: {_error_text(rr)}")
        required.discard(digests[f"/{path}"])  # identical files share one upload
        uploaded += 1
    deploy = _wait_ready(token, deploy, timeout)
    deploy["_uploaded"] = uploaded
    return deploy


def check_served_as_html(url: str) -> str:
    """After publishing: does the home page come back as HTML? Returns a warning or ""."""
    if not get_settings().site_verify:
        return ""
    try:
        r = httpx.get(url, timeout=10, follow_redirects=True)
    except httpx.HTTPError:
        return ""  # can't tell from here; not an error
    ctype = r.headers.get("content-type", "")
    try:
        landed = str(r.url)  # after redirects
    except RuntimeError:
        landed = url
    if r.status_code in (401, 403) or ("netlify.com" in landed and "netlify.app" not in landed):
        # Since July 2026, Netlify creates projects as private by default on new
        # teams (also through the API), and there is no API to change it.
        return (
            "The site is private on Netlify, so visitors get a login page. Make it public once in Netlify: "
            "Project configuration > General > Visitor access > Project visibility > Public. To make future "
            "sites public automatically: Team settings > General > Visitor access > Default project visibility > Public."
        )
    if r.status_code == 200 and "text/html" not in ctype:
        return f"Netlify serves the home page as '{ctype or 'unknown type'}' instead of HTML, so browsers show it as text."
    return ""


def html_problem(data: bytes) -> str:
    """index.html that is not really HTML: escaped markup, or wrapped in a
    markdown code fence. Browsers then show the source instead of the page."""
    text = data.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    head = text[:2000].lower()
    if text.startswith("```"):
        return "site/index.html starts with a markdown code fence (```). Remove the ``` lines so the file is plain HTML."
    if "&lt;html" in head or "&lt;!doctype" in head or ("&lt;" in head and "<" not in head):
        return "site/index.html contains escaped HTML (&lt; instead of <). Write the real HTML characters."
    if not any(tag in head for tag in ("<html", "<!doctype", "<body", "<head", "<div", "<h1", "<p", "<main", "<section")):
        return "site/index.html does not look like HTML (no <html>, <body> or similar tags)."
    return ""


# ----------------------------------------------------------------- packaging
def collect_files(site_tar: bytes, *, max_files: int, max_bytes: int) -> tuple[dict[str, bytes], dict]:
    """Regular files from a docker get_archive of workspace/site, by path
    relative to site/. Links, special files and unsafe paths are skipped and reported."""
    import tarfile

    files: dict[str, bytes] = {}
    info = {"files": 0, "bytes": 0, "skipped": [], "has_index": False}
    with tarfile.open(fileobj=io.BytesIO(site_tar)) as tar:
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
            files[rel] = f.read() if f else b""
            info["files"] += 1
            if rel == "index.html":
                info["has_index"] = True
    return files, info


def site_name_for(prefix: str, agent_name: str, attempt: int = 0) -> str:
    base = f"{prefix}-{agent_name}" if prefix else agent_name
    base = base[:58].strip("-")
    return base if attempt == 0 else f"{base}-{attempt + 1}"
