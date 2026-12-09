"""Current Claude plan usage, without waiting for a session to report it. Standard library only.

Returns windows in the same shape as rate_limit_event's unifiedWindows:
    {"five_hour": {"utilization": 0..1, "resetsAt": epoch}, "seven_day": {...}}

Two sources, tried in order:
1. Claude Code's own usage endpoint (what /usage shows), with the plan's OAuth token. Free.
2. A one-turn Haiku call, read for its rate_limit_event. Costs a tiny amount of plan usage, so callers
   should not use it more than every few minutes.
"""
import json
import os
import subprocess
import time
import urllib.request
from datetime import datetime

URL = "https://api.anthropic.com/api/oauth/usage"
NAMES = ("five_hour", "seven_day")


def _epoch(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return v / 1000 if v > 1e12 else float(v)
    try:
        return datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _share(u):
    u = float(u)
    return u / 100 if u > 1.5 else u


def parse_endpoint(data):
    """The endpoint's JSON -> windows, or None if it doesn't look right."""
    out = {}
    for name in NAMES:
        w = data.get(name)
        if isinstance(w, dict) and w.get("utilization") is not None:
            # the endpoint reports percent (0..100); a value of 1.0 there means 1%, not 100%
            u = float(w["utilization"])
            out[name] = {"utilization": u / 100, "resetsAt": _epoch(w.get("resets_at") or w.get("resetsAt"))}
    return out or None


def from_endpoint(token, timeout=15):
    req = urllib.request.Request(URL, headers={
        "Authorization": f"Bearer {token}", "anthropic-beta": "oauth-2025-04-20",
        "Content-Type": "application/json", "User-Agent": "claude-code/2.1.332"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return parse_endpoint(json.load(r))


def parse_stream(lines):
    """The last rate_limit_event in stream-json output -> windows, or None."""
    found = None
    for line in lines:
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        if ev.get("type") == "rate_limit_event":
            info = ev.get("rate_limit_info") or {}
            wins = {}
            for name, w in (info.get("unifiedWindows") or {}).items():
                if name in NAMES and w.get("utilization") is not None:
                    wins[name] = {"utilization": _share(w["utilization"]), "resetsAt": _epoch(w.get("resetsAt"))}
            if not wins and info.get("rateLimitType") in NAMES and info.get("utilization") is not None:
                wins[info["rateLimitType"]] = {"utilization": _share(info["utilization"]),
                                               "resetsAt": _epoch(info.get("resetsAt"))}
            if wins:
                found = wins
    return found


def from_probe(token, env=None, timeout=120):
    # its own config dir, so the probe's session never lands among the transcripts of the run it checks
    env = {**(env or os.environ), "CLAUDE_CODE_OAUTH_TOKEN": token, "CLAUDE_CONFIG_DIR": "/tmp/usage-probe-config"}
    env.pop("ANTHROPIC_API_KEY", None)
    base = ["claude", "-p", "--model", "haiku", "--output-format", "stream-json", "--verbose", "--max-turns", "1"]
    # As small a request as possible: no Claude Code system prompt, no tools. Plain call if those flags fail.
    for extra in (["--system-prompt", "Reply with OK.", "--tools", ""], []):
        # the prompt goes on stdin: --tools takes several values and would swallow a prompt argument
        p = subprocess.run(base + extra, input="OK?", env=env, capture_output=True, text=True, timeout=timeout,
                           cwd="/tmp")
        w = parse_stream(p.stdout.splitlines())
        if w:
            return w
    return None


def current(token, env=None, allow_probe=True):
    """(windows, source) or (None, error text)."""
    errors = []
    try:
        w = from_endpoint(token)
        if w:
            return w, "endpoint"
        errors.append("endpoint: unexpected answer")
    except Exception as e:
        errors.append(f"endpoint: {type(e).__name__}: {str(e)[:120]}")
    if allow_probe:
        try:
            w = from_probe(token, env)
            if w:
                return w, "probe"
            errors.append("probe: no usage report")
        except Exception as e:
            errors.append(f"probe: {type(e).__name__}: {str(e)[:120]}")
    return None, "; ".join(errors)


def describe(windows, reserve=None, now=None):
    now = now or time.time()
    label = {"five_hour": "5-hour window", "seven_day": "weekly"}
    rows = []
    for name in NAMES:
        w = (windows or {}).get(name)
        if not w:
            continue
        reset = w.get("resetsAt")
        when = time.strftime("%a %H:%M UTC", time.gmtime(reset)) if reset else "?"
        stop = (reserve or {}).get(name)
        rows.append(f"  {label[name]}: {w['utilization']:.0%} used, resets {when}"
                    + (f"; pause point {stop:.0%}" if stop else ""))
    return "\n".join(rows)
