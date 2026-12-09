"""Create, find and stop the sandbox. Used by the CLI (and later by the tick)."""
import json
import time

import modal

from . import image as names

CPU = 0.5
MEMORY_MB = 1024
MAX_LIFETIME = 24 * 3600


def state() -> modal.Dict:
    return modal.Dict.from_name(names.DICT, create_if_missing=True)


DEFAULT_RESERVE = {"five_hour": 0.70, "seven_day": 0.80}  # same as runtime/limits.py


def get_task(task_id):
    return state().get(f"task:{task_id}")


def put_task(task_id, t):
    state()[f"task:{task_id}"] = t


def reserve():
    return state().get("reserve") or DEFAULT_RESERVE


def run_json(task_id):
    raw = read_file(task_id, "state/run.json")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def alive():
    """The running sandbox, or None."""
    try:
        sb = modal.Sandbox.from_name(names.APP, names.SANDBOX_NAME)
    except modal.exception.NotFoundError:
        return None
    return sb if sb.poll() is None else None


def task_volume(task_id: str, read_only: bool = False):
    return names.volume().with_mount_options(sub_path=task_id, read_only=read_only)


def launch(task_id: str, img: modal.Image, lifetime: int = MAX_LIFETIME) -> modal.Sandbox:
    """Start the sandbox for a task. Raises AlreadyExistsError if one is running."""
    app = modal.App.lookup(names.APP, create_if_missing=True)
    env = {"OPT_TASK": task_id, "OPT_LIFETIME": str(lifetime), "OPT_RESERVE": json.dumps(reserve())}
    fake = (get_task(task_id) or {}).get("fake_limit")
    if fake:
        env["OPT_FAKE_LIMIT"] = fake
    env["OPT_GRANT_NAMES"] = ",".join(state().get("grants") or [])
    sb = modal.Sandbox.create(
        "python3", "/opt/runtime/runner.py",
        app=app,
        name=names.SANDBOX_NAME,
        image=img,
        cpu=(get_task(task_id) or {}).get("cpu") or CPU,
        memory=(get_task(task_id) or {}).get("memory") or MEMORY_MB,
        timeout=lifetime,
        env=env,
        secrets=[modal.Secret.from_name(n) for n in
                 (names.CLAUDE_SECRET, names.RELAY_SECRET, *map(names.grant_secret, state().get("grants") or []))],
        volumes={"/data": task_volume(task_id)},
        tags={"task": task_id},
    )
    from . import messages  # messages you sent while it was asleep

    for attempt in range(10):
        try:
            messages.deliver_pending(task_id, sb)
            break
        except Exception as e:  # the sandbox may still be booting
            if attempt == 9:
                print("could not hand over queued messages yet:", e)
            time.sleep(3)
    return sb


def stop_gracefully(sb: modal.Sandbox, wait: int = 90) -> bool:
    """Ask the runner to finish cleanly. True if it did."""
    try:
        sb.exec("sh", "-c", "kill -TERM $(cat /run/runner.pid)").wait()
    except Exception:
        return sb.poll() is not None
    deadline = time.time() + wait
    while time.time() < deadline:
        if sb.poll() is not None:
            return True
        time.sleep(1)
    return False


def hard_kill(sb: modal.Sandbox):
    sb.terminate(wait=True)


def read_file(task_id: str, path: str) -> bytes | None:
    try:
        return b"".join(names.volume().read_file(f"{task_id}/{path}"))
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None
