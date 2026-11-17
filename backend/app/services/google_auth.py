"""Sign in with Google for the user portal (OpenID Connect, authorization code
flow). The admin creates an OAuth client in Google Cloud and enters its ID and
secret in Settings; the redirect URI is the portal's address +
/api/portal/google/callback."""

import base64
import json
from urllib.parse import urlencode

import httpx
from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting

KEY = "google_oauth"
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")


class GoogleError(Exception):
    pass


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, KEY)
    try:
        cfg = json.loads(row.value) if row else {}
    except ValueError:
        cfg = {}
    return {"client_id": cfg.get("client_id", ""), "client_secret": crypto.decrypt(cfg["client_secret"]) if cfg.get("client_secret") else ""}


def configured(db: Session) -> bool:
    cfg = get_config(db)
    return bool(cfg["client_id"] and cfg["client_secret"])


def save_config(db: Session, client_id: str, client_secret: str | None) -> None:
    current = get_config(db)
    secret = current["client_secret"] if client_secret is None else client_secret.strip()
    value = json.dumps({"client_id": client_id.strip(), "client_secret": crypto.encrypt(secret) if secret else ""})
    row = db.get(AppSetting, KEY)
    if row is None:
        db.add(AppSetting(key=KEY, value=value))
    else:
        row.value = value
    db.commit()


def auth_url(db: Session, redirect_uri: str, state: str) -> str:
    cfg = get_config(db)
    return AUTH_URL + "?" + urlencode({
        "client_id": cfg["client_id"], "redirect_uri": redirect_uri, "response_type": "code",
        "scope": "openid email profile", "state": state, "prompt": "select_account",
    })  # fmt: skip


def _claims(id_token: str) -> dict:
    try:
        payload = id_token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
    except (IndexError, ValueError) as e:
        raise GoogleError("Unreadable answer from Google") from e


def exchange(db: Session, code: str, redirect_uri: str) -> dict:
    """The signed-in Google account: {email, name}. The ID token comes straight
    from Google's token endpoint over TLS, in exchange for our client secret,
    so its signature needn't be checked again (OpenID Connect Core 3.1.3.7);
    the audience, issuer and verified email are."""
    cfg = get_config(db)
    try:
        r = httpx.post(TOKEN_URL, timeout=20, data={
            "code": code, "client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
            "redirect_uri": redirect_uri, "grant_type": "authorization_code",
        })  # fmt: skip
    except httpx.HTTPError as e:
        raise GoogleError(f"Couldn't reach Google ({e.__class__.__name__})") from None
    if r.status_code != 200:
        raise GoogleError("Google didn't accept the sign-in")
    c = _claims(r.json().get("id_token", ""))
    if c.get("aud") != cfg["client_id"] or c.get("iss") not in ISSUERS:
        raise GoogleError("The sign-in wasn't meant for this site")
    if not c.get("email") or not c.get("email_verified"):
        raise GoogleError("This Google account has no verified email")
    return {"email": str(c["email"]).lower(), "name": str(c.get("name") or "")[:100]}
