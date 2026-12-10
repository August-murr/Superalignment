"""What the tick should do for the active task. Pure: no Modal calls, easy to test."""

ENDED = ("done", "stalled")   # only ./opt resume continues these
WAITING = ("paused", "limited", "resting")
RESTART_SLACK = 60            # start this long after the reset, not exactly on it
MAX_AUTO_STARTS = 3           # per hour, then hold: something is wrong
UNKNOWN_WAIT = 1800


def decide(task, run, now, alive, has_messages=False):
    """Returns (action, why). action: "nothing", "wait", "start" or "hold"."""
    if task.get("desired") != "running":
        return "nothing", f"not wanted ({task.get('desired')})"
    if alive:
        return "nothing", "running"
    status = run.get("status")
    if status in ENDED:
        return "nothing", status
    if status == "waiting" and not has_messages:
        return "wait", "waiting for your reply"
    if status in WAITING and not (status == "resting" and has_messages):
        resume_at = run.get("resume_at") or (run.get("updated_at") or now) + UNKNOWN_WAIT
        if now < resume_at + RESTART_SLACK:
            return "wait", f"{status} until {int(resume_at)}"
    recent = [s for s in task.get("auto_starts", []) if now - s < 3600]
    if len(recent) >= MAX_AUTO_STARTS:
        return "hold", f"{len(recent)} automatic starts in the last hour (last status: {status})"
    why = {
        None: "never started",
        "running": "sandbox was lost",
        "crashed": f"crashed: {run.get('reason')}",
        "yielded": "sandbox reached its lifetime",
        "paused": "usage reserve is free again",
        "limited": "usage limit has reset",
        "waiting": "you replied",
        "resting": "rest is over" if not has_messages else "you wrote to it",
    }.get(status, status)
    return "start", why
