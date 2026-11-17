"""Sending email (password reset links) through an SMTP account the admin sets
up in Settings, e.g. Gmail with an app password."""

import json
import logging
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr

from sqlalchemy.orm import Session

from .. import crypto
from ..models import AppSetting

log = logging.getLogger(__name__)
KEY = "email_config"


class MailError(Exception):
    pass


def get_config(db: Session) -> dict:
    row = db.get(AppSetting, KEY)
    try:
        cfg = json.loads(row.value) if row else {}
    except ValueError:
        cfg = {}
    pw = crypto.decrypt(cfg["password"]) if cfg.get("password") else ""
    return {"host": cfg.get("host", ""), "port": int(cfg.get("port") or 587), "username": cfg.get("username", ""),
            "password": pw, "from_addr": cfg.get("from_addr", ""), "from_name": cfg.get("from_name", ""),
            "security": cfg.get("security", "starttls")}  # fmt: skip


def public_config(db: Session) -> dict:
    cfg = get_config(db)
    return {**{k: v for k, v in cfg.items() if k != "password"}, "password_masked": crypto.mask(cfg["password"]) if cfg["password"] else "",
            "configured": configured(db)}  # fmt: skip


def configured(db: Session) -> bool:
    cfg = get_config(db)
    return bool(cfg["host"] and cfg["from_addr"])


def save_config(db: Session, data: dict) -> dict:
    current = get_config(db)
    cfg = {
        "host": str(data.get("host", current["host"])).strip(),
        "port": int(data.get("port") or current["port"] or 587),
        "username": str(data.get("username", current["username"])).strip(),
        "from_addr": str(data.get("from_addr", current["from_addr"])).strip(),
        "from_name": str(data.get("from_name", current["from_name"])).strip()[:80],
        "security": data.get("security") if data.get("security") in ("ssl", "starttls", "none") else current["security"],
    }
    pw = data.get("password")
    pw = current["password"] if pw is None else str(pw)  # None = keep, "" = remove
    cfg["password"] = crypto.encrypt(pw) if pw else ""
    row = db.get(AppSetting, KEY)
    if row is None:
        db.add(AppSetting(key=KEY, value=json.dumps(cfg)))
    else:
        row.value = json.dumps(cfg)
    db.commit()
    return public_config(db)


def send(db: Session, to: str, subject: str, text: str, html: str | None = None) -> None:
    cfg = get_config(db)
    if not (cfg["host"] and cfg["from_addr"]):
        raise MailError("Email isn't set up (admin: Settings → Email)")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((cfg["from_name"], cfg["from_addr"])) if cfg["from_name"] else cfg["from_addr"]
    msg["To"] = to
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    try:
        if cfg["security"] == "ssl":
            server = smtplib.SMTP_SSL(cfg["host"], cfg["port"], timeout=20, context=ssl.create_default_context())
        else:
            server = smtplib.SMTP(cfg["host"], cfg["port"], timeout=20)
            if cfg["security"] == "starttls":
                server.starttls(context=ssl.create_default_context())
        with server:
            if cfg["username"]:
                server.login(cfg["username"], cfg["password"])
            server.send_message(msg)
    except (smtplib.SMTPException, OSError) as e:
        log.warning("email to %s failed: %s", to.split("@")[-1], e)
        raise MailError(f"Couldn't send the email: {e.__class__.__name__}: {e}"[:300]) from None
