"""OpenRouter balance: fetched by the manager with the agent's key and given to
the agent as a PicoClaw skill (workspace/skills/openrouter-balance/SKILL.md).

The agent can't fetch it itself: PicoClaw's web_fetch can't send an
Authorization header and the official image has no curl.

Endpoints (Bearer auth):
  GET /key      key info: limit, limit_remaining (null = no limit), usage,
                usage_daily, usage_monthly, limit_reset. Works with a normal key.
  GET /credits  account: data.total_credits, data.total_usage. Documented as
                needing a management key; we also try the agent's own key.
Amounts are OpenRouter credits (1 credit = 1 USD).
"""

import logging
import threading
from datetime import datetime, timezone

import httpx

from ..settings import get_settings

log = logging.getLogger(__name__)

SKILL_DIR = "workspace/skills/openrouter-balance"
SKILL_PATH = f"{SKILL_DIR}/SKILL.md"

# agent_id -> last result (for the UI); process-local cache.
_cache: dict[str, dict] = {}
_lock = threading.Lock()


def is_openrouter(provider: str, api_base: str) -> bool:
    return provider == "openrouter" or "openrouter.ai" in (api_base or "")


def _num(v) -> float | None:
    try:
        return None if v is None else float(v)
    except (TypeError, ValueError):
        return None


def fetch_balance(api_key: str, management_key: str = "") -> dict:
    """Return a normalized balance dict. Never raises; errors go in 'error'."""
    base = get_settings().openrouter_api_base.rstrip("/")
    now = datetime.now(timezone.utc).isoformat()
    out: dict = {"fetched_at": now, "key": None, "account": None, "remaining": None, "source": "", "error": ""}

    def get(path: str, key: str) -> tuple[int, dict]:
        r = httpx.get(f"{base}{path}", headers={"Authorization": f"Bearer {key}"}, timeout=10)
        try:
            body = r.json()
        except ValueError:
            body = {}
        return r.status_code, body.get("data", body) if isinstance(body, dict) else {}

    try:
        code, d = get("/key", api_key)
        if code == 200:
            out["key"] = {
                "label": d.get("label"),
                "limit": _num(d.get("limit")),
                "limit_remaining": _num(d.get("limit_remaining")),
                "limit_reset": d.get("limit_reset"),
                "usage": _num(d.get("usage")),
                "usage_daily": _num(d.get("usage_daily")),
                "usage_monthly": _num(d.get("usage_monthly")),
                "is_free_tier": d.get("is_free_tier"),
            }
        elif code in (401, 403):
            out["error"] = "OpenRouter rejected the API key"
            return out
        else:
            out["error"] = f"OpenRouter /key returned HTTP {code}"

        for key in [k for k in (management_key, api_key) if k]:
            code, d = get("/credits", key)
            if code == 200 and _num(d.get("total_credits")) is not None:
                total, used = _num(d.get("total_credits")), _num(d.get("total_usage")) or 0.0
                out["account"] = {"total_credits": total, "total_usage": used, "remaining": round(total - used, 4)}
                break
    except httpx.HTTPError as e:
        out["error"] = f"Could not reach OpenRouter ({e.__class__.__name__})"
        return out

    # The tighter of the account balance and the key's own limit is what's spendable.
    candidates = []
    if out["account"]:
        candidates.append((out["account"]["remaining"], "account credits"))
    if out["key"] and out["key"]["limit_remaining"] is not None:
        candidates.append((out["key"]["limit_remaining"], "this key's spending limit"))
    if candidates:
        out["remaining"], out["source"] = min(candidates)
    elif out["key"] and not out["error"]:
        out["error"] = (
            "This key has no spending limit and the account balance needs an OpenRouter "
            "management key (add one in the agent's Settings)."
        )
    return out


def _money(v: float | None) -> str:
    return "unknown" if v is None else f"${v:,.2f}"


def render_skill(b: dict) -> bytes:
    """SKILL.md for the agent. Only figures (not timestamps) change its content,
    so it is rewritten (and the agent's prompt cache invalidated) only when the
    balance actually moves."""
    rem = b.get("remaining")
    if rem is not None:
        desc = f"OpenRouter credit remaining: {_money(rem)} ({b['source']}). Auto-updated; read for usage details."
    else:
        desc = "OpenRouter balance: currently unavailable. Read for details."
    lines = [
        "---",
        "name: openrouter-balance",
        f'description: "{desc}"',
        "---",
        "",
        "# OpenRouter balance",
        "",
        "Maintained automatically by Agent Manager, which checks OpenRouter every few minutes",
        "and rewrites this file whenever the figures change. Do not edit it.",
        "Amounts are OpenRouter credits (1 credit = 1 USD).",
        "",
    ]
    if rem is not None:
        lines.append(f"**Remaining: {_money(rem)}** (limited by {b['source']})")
        lines.append("")
    acct, key = b.get("account"), b.get("key")
    if acct:
        lines += [
            "## Account",
            f"- Purchased: {_money(acct['total_credits'])}",
            f"- Used: {_money(acct['total_usage'])}",
            f"- Left: {_money(acct['remaining'])}",
            "",
        ]
    if key:
        lines.append("## This agent's API key")
        if key.get("limit") is not None:
            reset = f", resets {key['limit_reset']}" if key.get("limit_reset") else ""
            lines.append(f"- Spending limit: {_money(key['limit'])}{reset}")
            lines.append(f"- Left under the limit: {_money(key.get('limit_remaining'))}")
        else:
            lines.append("- No spending limit on this key")
        if key.get("usage_daily") is not None:
            lines.append(f"- Used today (UTC): {_money(key['usage_daily'])}")
        if key.get("usage_monthly") is not None:
            lines.append(f"- Used this month (UTC): {_money(key['usage_monthly'])}")
        if key.get("usage") is not None:
            lines.append(f"- Used in total: {_money(key['usage'])}")
        lines.append("")
    if b.get("error"):
        lines += [f"Note: {b['error']}", ""]
    lines += [
        "## How to answer",
        "- When asked about the balance or credits, give the remaining amount above.",
        "- Mention it is OpenRouter credit, and that the figure is refreshed automatically every few minutes.",
        "- If the balance is under $1, warn that the agent may stop working soon and suggest topping up at https://openrouter.ai/credits.",
        "",
    ]
    return "\n".join(lines).encode()


def remember(agent_id: str, result: dict) -> None:
    with _lock:
        _cache[agent_id] = result


def cached(agent_id: str) -> dict | None:
    with _lock:
        return _cache.get(agent_id)


def forget(agent_id: str) -> None:
    with _lock:
        _cache.pop(agent_id, None)
