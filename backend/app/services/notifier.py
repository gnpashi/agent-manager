"""Admin alerts via a dedicated Telegram bot (configured in the UI)."""

import logging
import threading

import httpx
from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting
from ..settings import get_settings

log = logging.getLogger(__name__)

KEY_TOKEN = "alert_telegram_token"
KEY_CHAT = "alert_chat_id"
KEY_ENABLED = "alerts_enabled"


def _get(db: Session, key: str) -> str:
    row = db.get(AppSetting, key)
    return row.value if row else ""


def _set(db: Session, key: str, value: str) -> None:
    row = db.get(AppSetting, key)
    if row:
        row.value = value
    else:
        db.add(AppSetting(key=key, value=value))


def get_alert_config(db: Session) -> dict:
    enc = _get(db, KEY_TOKEN)
    token = crypto.decrypt(enc) if enc else ""
    return {"token": token, "chat_id": _get(db, KEY_CHAT), "enabled": _get(db, KEY_ENABLED) == "1"}


def save_alert_config(db: Session, *, token: str | None, chat_id: str | None, enabled: bool | None) -> None:
    if token is not None:
        _set(db, KEY_TOKEN, crypto.encrypt(token.strip()) if token.strip() else "")
    if chat_id is not None:
        _set(db, KEY_CHAT, chat_id.strip())
    if enabled is not None:
        _set(db, KEY_ENABLED, "1" if enabled else "0")
    db.commit()


class AlertError(ValueError):
    pass


def _api(token: str, method: str, **params) -> dict:
    s = get_settings()
    try:
        r = httpx.post(f"{s.telegram_api_base}/bot{token}/{method}", json=params, timeout=10)
        data = r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise AlertError(f"Could not reach Telegram: {e.__class__.__name__}") from None
    if not data.get("ok"):
        raise AlertError(f"Telegram error: {data.get('description', r.status_code)}")
    return data["result"]


def send_message(token: str, chat_id: str, text: str) -> None:
    _api(token, "sendMessage", chat_id=chat_id, text=text, disable_web_page_preview=True)


def detect_chat_id(token: str) -> dict:
    """Find the chat of the most recent private message sent to the alert bot."""
    updates = _api(token, "getUpdates", limit=100, timeout=0)
    for u in reversed(updates):
        msg = u.get("message") or u.get("edited_message") or {}
        chat = msg.get("chat") or {}
        if chat.get("type") == "private":
            return {"chat_id": str(chat["id"]), "name": chat.get("username") or chat.get("first_name", "")}
    raise AlertError("No message found. Open your alert bot in Telegram, press Start (or send any message), then try again.")


def notify(db: Session, text: str) -> None:
    """Send an alert if configured. Never raises; runs the HTTP call in the background."""
    try:
        cfg = get_alert_config(db)
    except Exception:  # noqa: BLE001
        log.exception("could not read alert config")
        return
    if not (cfg["enabled"] and cfg["token"] and cfg["chat_id"]):
        return

    def run():
        try:
            send_message(cfg["token"], cfg["chat_id"], text)
        except Exception as e:  # noqa: BLE001
            log.warning("alert not sent: %s", e)

    threading.Thread(target=run, daemon=True, name="alert").start()
