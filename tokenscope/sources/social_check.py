"""Twitter/social authenticity — ToS-clean, no X API.

Tells (all free): (1) a token's "twitter" that's a /status/<id> TWEET permalink
instead of a profile is a classic copy/rug signal; (2) Jupiter vs pump.fun listing
different handles for the same token = mismatch flag; (3) unavatar.io avatar byte
size distinguishes a real handle from a dead/fake one.
"""
from __future__ import annotations

import re

from ..http import Http

_http = Http(3.0)
_AVATAR_MIN = 2000  # bytes; real avatars ~10-40KB, dead/placeholder ~1.5KB


def parse_twitter_kind(url: str | None) -> str:
    if not url:
        return "none"
    u = url.lower()
    if "x.com" not in u and "twitter.com" not in u:
        return "invalid"
    if "/status/" in u:
        return "status"          # tweet permalink, not a profile — rug tell
    if "/communities/" in u or "/i/communities" in u:
        return "community"
    return "profile"


def extract_handle(url: str | None) -> str | None:
    if not url:
        return None
    m = re.search(r"(?:x|twitter)\.com/(?:#!/)?@?([A-Za-z0-9_]{1,15})(?:[/?]|$)", url)
    h = m.group(1) if m else None
    if h and h.lower() in ("status", "i", "intent", "share", "home", "communities"):
        return None
    return h


def avatar_ok(handle: str | None) -> bool | None:
    """None = couldn't check. True/False from unavatar avatar size."""
    if not handle:
        return None
    try:
        r = _http.client.get(f"https://unavatar.io/twitter/{handle}", timeout=8)
        if r.status_code != 200:
            return None
        return len(r.content) >= _AVATAR_MIN
    except Exception:
        return None


def check_socials(jup_twitter: str | None, website: str | None, telegram: str | None,
                  pump_twitter: str | None = None) -> dict:
    kind = parse_twitter_kind(jup_twitter or pump_twitter)
    handle = extract_handle(jup_twitter) or extract_handle(pump_twitter)
    h_jup, h_pump = extract_handle(jup_twitter), extract_handle(pump_twitter)
    mismatch = bool(h_jup and h_pump and h_jup.lower() != h_pump.lower())
    flags = []
    if kind == "status":
        flags.append("twitter is a tweet link, not a profile")
    if kind == "community":
        flags.append("twitter is a community, not a profile")
    if mismatch:
        flags.append(f"twitter mismatch (jup:@{h_jup} vs pump:@{h_pump})")
    return {
        "twitter_kind": kind, "handle": handle, "mismatch": mismatch,
        "avatar_ok": avatar_ok(handle),
        "has_website": bool(website), "has_telegram": bool(telegram),
        "flags": flags,
    }
