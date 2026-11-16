"""Web Push (RFC 8030) with VAPID (RFC 8292) and aes128gcm payloads (RFC 8291),
using only `cryptography`. Used to tell a phone that an agent finished
answering while the chat page is closed or in the background.

The browser gives us its push service URL; we only ever send to known push
services (settings.push_hosts) so a user can't make the server call arbitrary
URLs.
"""

import base64
import fnmatch
import hashlib
import hmac
import json
import logging
import os
import struct
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting, PushSubscription
from ..settings import get_settings

log = logging.getLogger(__name__)
KEY_SETTING = "vapid_private_key"


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def b64u_decode(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def _raw_public(key: ec.EllipticCurvePublicKey) -> bytes:
    return key.public_bytes(serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)


# ------------------------------------------------------------------ VAPID key
def vapid_key(db: Session) -> ec.EllipticCurvePrivateKey:
    """The server's signing key, created on first use (both apps share it)."""
    row = db.get(AppSetting, KEY_SETTING)
    if row is None:
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        db.add(AppSetting(key=KEY_SETTING, value=crypto.encrypt(pem.decode())))
        try:
            db.commit()
        except IntegrityError:  # the other app created it at the same moment
            db.rollback()
        row = db.get(AppSetting, KEY_SETTING)
    return serialization.load_pem_private_key(crypto.decrypt(row.value).encode(), None)


def public_key(db: Session) -> str:
    """applicationServerKey for PushManager.subscribe()."""
    return b64u(_raw_public(vapid_key(db).public_key()))


def _vapid_header(key: ec.EllipticCurvePrivateKey, endpoint: str) -> str:
    u = urlsplit(endpoint)
    header = b64u(json.dumps({"typ": "JWT", "alg": "ES256"}).encode())
    claims = b64u(json.dumps({"aud": f"{u.scheme}://{u.netloc}", "exp": int(time.time()) + 12 * 3600,
                              "sub": get_settings().push_contact}).encode())  # fmt: skip
    signing_input = f"{header}.{claims}".encode()
    r, s = decode_dss_signature(key.sign(signing_input, ec.ECDSA(hashes.SHA256())))
    jwt = f"{header}.{claims}.{b64u(r.to_bytes(32, 'big') + s.to_bytes(32, 'big'))}"
    return f"vapid t={jwt}, k={b64u(_raw_public(key.public_key()))}"


# ------------------------------------------------------------------ encryption
def _hkdf(salt: bytes, ikm: bytes, info: bytes, length: int) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()[:length]


def encrypt(plaintext: bytes, p256dh: str, auth: str) -> bytes:
    """RFC 8291 message encryption, a single aes128gcm record."""
    ua_public = b64u_decode(p256dh)
    auth_secret = b64u_decode(auth)
    ua_key = ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), ua_public)
    as_private = ec.generate_private_key(ec.SECP256R1())
    as_public = _raw_public(as_private.public_key())
    shared = as_private.exchange(ec.ECDH(), ua_key)
    ikm = _hkdf(auth_secret, shared, b"WebPush: info\x00" + ua_public + as_public, 32)
    salt = os.urandom(16)
    cek = _hkdf(salt, ikm, b"Content-Encoding: aes128gcm\x00", 16)
    nonce = _hkdf(salt, ikm, b"Content-Encoding: nonce\x00", 12)
    body = AESGCM(cek).encrypt(nonce, plaintext + b"\x02", None)
    return salt + struct.pack("!IB", 4096, len(as_public)) + as_public + body


# ------------------------------------------------------------------ subscriptions
def host_allowed(endpoint: str) -> bool:
    u = urlsplit(endpoint)
    if u.scheme != "https" or not u.hostname:
        return False
    patterns = [p.strip().lower() for p in get_settings().push_hosts.split(",") if p.strip()]
    return any(fnmatch.fnmatch(u.hostname.lower(), p) for p in patterns)


class PushError(Exception):
    pass


def subscribe(db: Session, owner: str, sub: dict) -> None:
    endpoint = str(sub.get("endpoint") or "")
    keys = sub.get("keys") or {}
    p256dh, auth = str(keys.get("p256dh") or ""), str(keys.get("auth") or "")
    if not host_allowed(endpoint):
        raise PushError("This browser's push service isn't supported")
    try:
        if len(b64u_decode(p256dh)) != 65 or len(b64u_decode(auth)) != 16:
            raise ValueError
    except ValueError:
        raise PushError("Invalid subscription keys") from None
    row = db.scalars(select(PushSubscription).where(PushSubscription.endpoint == endpoint)).first()
    if row is None:
        db.add(PushSubscription(owner=owner, endpoint=endpoint, p256dh=p256dh, auth=auth))
    else:  # same device, maybe a different login now
        row.owner, row.p256dh, row.auth = owner, p256dh, auth
    db.commit()


def unsubscribe(db: Session, owner: str, endpoint: str) -> None:
    for row in db.scalars(select(PushSubscription).where(PushSubscription.owner == owner, PushSubscription.endpoint == endpoint)):
        db.delete(row)
    db.commit()


def has_subscription(db: Session, owner: str, endpoint: str) -> bool:
    return db.scalars(
        select(PushSubscription).where(PushSubscription.owner == owner, PushSubscription.endpoint == endpoint)
    ).first() is not None


def delete_owner(db: Session, owner: str) -> None:
    for row in db.scalars(select(PushSubscription).where(PushSubscription.owner == owner)):
        db.delete(row)
    db.commit()


def send(db: Session, owner: str, message: dict) -> int:
    """Send to every device of `owner`; returns how many accepted it. Devices
    the push service says are gone are forgotten."""
    subs = db.scalars(select(PushSubscription).where(PushSubscription.owner == owner)).all()
    if not subs:
        return 0
    key = vapid_key(db)
    data = json.dumps(message, ensure_ascii=False).encode()[:3000]
    sent = 0
    with httpx.Client(timeout=15) as client:
        for sub in subs:
            if not host_allowed(sub.endpoint):
                continue
            try:
                r = client.post(
                    sub.endpoint,
                    content=encrypt(data, sub.p256dh, sub.auth),
                    headers={
                        "Authorization": _vapid_header(key, sub.endpoint),
                        "Content-Encoding": "aes128gcm",
                        "Content-Type": "application/octet-stream",
                        "TTL": "86400",
                        "Urgency": "high",
                    },
                )
            except httpx.HTTPError as e:
                log.warning("push to %s failed: %s", urlsplit(sub.endpoint).hostname, e)
                continue
            if r.status_code in (404, 410):
                db.delete(sub)
            elif r.status_code >= 400:
                log.warning("push to %s rejected: %s %s", urlsplit(sub.endpoint).hostname, r.status_code, r.text[:200])
            else:
                sent += 1
    db.commit()
    return sent
