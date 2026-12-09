"""Reads Claude Code's usage reports (rate_limit_event) and decides when to stop.

Standard library only: it runs in the sandbox and in local tests.
The fields were checked against Claude Code 2.1.332.
"""
import re
import time
from datetime import datetime, timedelta, timezone

# Pause when a window's usage reaches this share. Your own use counts too.
DEFAULT_RESERVE = {"five_hour": 0.70, "seven_day": 0.80}
NAMES = {"five_hour": "5-hour", "seven_day": "weekly"}
UNKNOWN_WAIT = 1800  # when no reset time is known, look again after this


def seconds(ts):
    """resetsAt is in seconds today; accept milliseconds too."""
    if ts is None:
        return None
    ts = float(ts)
    return ts / 1000 if ts > 1e12 else ts


def share(u):
    """Utilization is 0..1 today; accept 0..100 too."""
    u = float(u)
    return u / 100 if u > 1.5 else u


def check(info, reserve=None, now=None):
    """None to keep going, or {"status", "reason", "resume_at"}.

    status "limited": the plan refused requests. "paused": we chose to stop.
    """
    now = now or time.time()
    reserve = reserve or DEFAULT_RESERVE
    if info.get("status") == "rejected":
        kind = NAMES.get(info.get("rateLimitType"), info.get("rateLimitType") or "usage")
        return {"status": "limited", "reason": f"{kind} limit reached",
                "resume_at": seconds(info.get("resetsAt")) or now + UNKNOWN_WAIT}
    if info.get("isUsingOverage"):
        return {"status": "paused", "reason": "paid extra usage started; paused so it costs nothing",
                "resume_at": seconds(info.get("resetsAt")) or now + UNKNOWN_WAIT}

    windows = dict(info.get("unifiedWindows") or {})
    if not windows and info.get("rateLimitType") in reserve and info.get("utilization") is not None:
        windows[info["rateLimitType"]] = {"utilization": info["utilization"], "resetsAt": info.get("resetsAt")}
    hits = []
    for name, limit in reserve.items():
        w = windows.get(name)
        if not w or w.get("utilization") is None:
            continue
        used = share(w["utilization"])
        if used >= limit:
            hits.append((seconds(w.get("resetsAt")) or now + UNKNOWN_WAIT, name, used, limit))
    if not hits:
        return None
    resume_at, name, used, limit = max(hits)  # wait for the latest reset that matters
    return {"status": "paused",
            "reason": f"{NAMES.get(name, name)} usage at {used:.0%} (pause point {limit:.0%})",
            "resume_at": resume_at, "window": name}


_RESETS = re.compile(
    r"resets\s+(?:(mon|tue|wed|thu|fri|sat|sun)\w*\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)", re.I)
_DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


def reset_from_text(text, now=None):
    """Reset time from a message like "You've hit your session limit · resets 3:45pm".

    The sandbox clock is UTC, so the printed time is UTC. None if not found.
    """
    m = _RESETS.search(text or "")
    if not m:
        return None
    day, hour, minute, ampm = m.group(1), int(m.group(2)), int(m.group(3) or 0), m.group(4).lower()
    hour = hour % 12 + (12 if ampm == "pm" else 0)
    base = datetime.fromtimestamp(now or time.time(), timezone.utc)
    when = base.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day:
        when += timedelta(days=(_DAYS.index(day.lower()[:3]) - when.weekday()) % 7)
    while when <= base:
        when += timedelta(days=7 if day else 1)
    return when.timestamp()


def limit_from_text(text, now=None):
    """For a failed turn whose text says a limit was hit."""
    if not re.search(r"hit your .*limit|usage limit|rate limit", text or "", re.I):
        return None
    now = now or time.time()
    return {"status": "limited", "reason": "usage limit reached (" + text.strip()[:80] + ")",
            "resume_at": reset_from_text(text, now) or now + UNKNOWN_WAIT}
