"""Latest PicoClaw release from GitHub, cached. Best effort: returns None on failure."""

import time

import httpx

REPO = "sipeed/picoclaw"
IMAGE = "ghcr.io/sipeed/picoclaw"
_cache: dict = {"at": 0.0, "value": None}
TTL = 3600


def latest_release() -> dict | None:
    now = time.time()
    if now - _cache["at"] < TTL:
        return _cache["value"]
    value = None
    try:
        r = httpx.get(
            f"https://api.github.com/repos/{REPO}/releases/latest",
            headers={"Accept": "application/vnd.github+json"},
            timeout=8,
        )
        if r.status_code == 200:
            d = r.json()
            tag = d.get("tag_name", "")
            if tag:
                value = {
                    "tag": tag,
                    "image": f"{IMAGE}:{tag}",
                    "published_at": d.get("published_at"),
                    "url": d.get("html_url"),
                }
    except (httpx.HTTPError, ValueError):
        value = None
    # Cache failures briefly so a GitHub outage doesn't slow every page load.
    _cache.update(at=now if value else now - TTL + 300, value=value)
    return value
