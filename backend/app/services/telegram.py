import re

import httpx

from ..settings import get_settings

TOKEN_RE = re.compile(r"^\d{5,}:[A-Za-z0-9_-]{30,}$")


class TelegramError(ValueError):
    pass


def check_token_format(token: str) -> None:
    if not TOKEN_RE.match(token.strip()):
        raise TelegramError("That does not look like a Telegram bot token (expected 123456:ABC...)")


def get_bot_username(token: str) -> str:
    """Validate the token with getMe and return the bot's @username (without @).

    Returns "" when validation is disabled in settings.
    """
    check_token_format(token)
    s = get_settings()
    if not s.validate_telegram:
        return ""
    try:
        r = httpx.get(f"{s.telegram_api_base}/bot{token.strip()}/getMe", timeout=10)
    except httpx.HTTPError as e:
        raise TelegramError(f"Could not reach Telegram: {e.__class__.__name__}") from None
    if r.status_code == 401:
        raise TelegramError("Telegram rejected the bot token (401 Unauthorized)")
    try:
        data = r.json()
    except ValueError:
        raise TelegramError(f"Unexpected response from Telegram (HTTP {r.status_code})") from None
    if not data.get("ok"):
        raise TelegramError(f"Telegram error: {data.get('description', 'unknown')}")
    return data["result"].get("username", "")
