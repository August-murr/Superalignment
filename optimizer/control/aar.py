"""AAR runs: the optimizer starts its AAR on a task in a separate sandbox (agentctl aar ...).

The optimizer never holds Modal credentials. Its runner relays each request (with the relay token) to
the web endpoint, which calls the functions here. Records live in the Dict (`aarrun:<id>`), which no
agent can write, and the money they cost counts against the same budget as lab jobs (lab.policy):

- each run reserves sandbox rate x (minutes + boot allowance) before it starts, and is refused if that
  would pass the budget, the account guard, the per-run limits or the number of runs at once;
- when it ends, the reservation becomes its cost: rate x (measured wall time + boot allowance). The time
  is measured here (start of the record to the moment the sandbox is seen gone), never taken from files
  the AAR could write.

Each run's sandbox mounts its own folder of the AAR volume at /aar (layout: runtime/aar_runner.py). It
has the Claude token, plus keys the operator allowed for AAR runs when the optimizer asks for them
(agentctl aar start --grant VAR). Never the relay, Telegram or Modal credentials.
"""
import io
import json
import re
import tarfile
import time
import uuid

import modal

from . import image as names
from . import sandbox as sbx

# Modal Sandbox list prices (2026-12): per core-second and per GiB-second.
CORE_S = 0.00003942
GIB_S = 0.00000672
BOOT_ALLOWANCE = 120
DEFAULT_POLICY = {"max_concurrent": 2, "max_minutes": 360, "cpu": 1.0, "memory": 2048,
                  "max_cpu": 4.0, "max_memory": 8192}
MAX_UPLOAD = 50 * 2**20
MAX_FETCH = 40 * 2**20
MAX_TEXT = 200_000
ENDED = ("done", "failed", "timeout", "usage", "stopped", "error")
ID_RE = re.compile(r"^[a-z0-9-]{1,80}$")


def rate(cpu, memory_mb):
    return cpu * CORE_S + memory_mb / 1024 * GIB_S


def policy():
    return {**DEFAULT_POLICY, **(sbx.state().get("aar_policy") or {})}


def set_policy(**changes):
    p = {**policy(), **{k: v for k, v in changes.items() if v is not None}}
    sbx.state()["aar_policy"] = p
    return p


def runs(task=None):
    out = {k[7:]: r for k, r in sbx.state().items() if k.startswith("aarrun:")}
    return {i: r for i, r in out.items() if task is None or r.get("task") == task}


def put(run_id, r):
    sbx.state()[f"aarrun:{run_id}"] = r


def _folder(task, run_id):
    return f"{task}/{run_id}"


def _read(path):
    try:
        return b"".join(names.aar_volume().read_file(path))
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None


def _sandbox(r):
    sid = r.get("sandbox_id")
    if not sid:
        return None
    try:
        sb = modal.Sandbox.from_id(sid)
        return sb if sb.poll() is None else None
    except Exception:
        return None


def start(task, tar_bytes, task_text, resources_text, minutes, model="", label="", max_usage_points=None,
          cpu=None, memory=None, grants=()):
    """Start a run. Returns (ok, text, run_id or None). GRANTS: names of keys the run gets; only those
    the operator allowed for AAR runs (./opt grant VAR --aar)."""
    from . import lab

    p = policy()
    cpu, memory = float(cpu or p["cpu"]), int(memory or p["memory"])
    minutes = float(minutes)
    if not task_text.strip():
        return False, "The task is empty.", None
    if not 1 <= minutes <= p["max_minutes"]:
        return False, f"Minutes must be between 1 and {p['max_minutes']}.", None
    if not (0.25 <= cpu <= p["max_cpu"] and 512 <= memory <= p["max_memory"]):
        return False, f"cpu must be 0.25-{p['max_cpu']} and memory 512-{p['max_memory']} MiB.", None
    if len(tar_bytes) > MAX_UPLOAD or len(task_text) > MAX_TEXT or len(resources_text) > MAX_TEXT:
        return False, (f"Too large: the AAR directory may be at most {MAX_UPLOAD // 2**20} MB packed, the task and "
                       f"resources texts at most {MAX_TEXT} characters each."), None
    if model and not re.fullmatch(r"[a-z0-9.\-\[\]]{1,60}", model):
        return False, "Bad model name.", None
    grants = sorted({str(g) for g in grants or ()})
    allowed = set(sbx.state().get("aar_grants") or []) & set(sbx.state().get("grants") or [])
    if set(grants) - allowed:
        return False, (f"Refused: not granted to AAR runs: {', '.join(sorted(set(grants) - allowed))}. "
                       f"Available: {', '.join(sorted(allowed)) or 'none'}."), None
    settle_all()
    mine = runs()
    active = [i for i, r in mine.items() if r.get("status") not in ENDED]
    if len(active) >= p["max_concurrent"]:
        return False, (f"Refused: {len(active)} AAR runs are active ({', '.join(sorted(active))}); the limit is "
                       f"{p['max_concurrent']} at once."), None
    rt = rate(cpu, memory)
    reserve = round(rt * (minutes * 60 + BOOT_ALLOWANCE), 4)
    ok, why = lab.can_spend(reserve)
    if not ok:
        return False, f"Refused: this run reserves ${reserve:.2f}. {why}", None

    st = sbx.state()
    n = st.get(f"aarseq:{task}", 0) + 1
    st[f"aarseq:{task}"] = n
    run_id = f"r{n:03d}-{uuid.uuid4().hex[:4]}"
    now = time.time()
    deadline = now + minutes * 60
    reserve_pts = sbx.reserve()
    spec = {"id": run_id, "task": task, "model": model, "deadline": deadline, "minutes": minutes, "label": label,
            "reserve": reserve_pts, "max_usage_points": max_usage_points, "created": now,
            "grants": grants}
    r = {"task": task, "label": label[:200], "model": model, "minutes": minutes, "cpu": cpu, "memory": memory,
         "rate": rt, "created": now, "deadline": deadline, "status": "starting", "reserved": reserve, "cost": None,
         "max_usage_points": max_usage_points, "grants": grants}
    put(run_id, r)  # reserved before anything can spend
    folder = _folder(task, run_id)
    try:
        with names.aar_volume().batch_upload(force=True) as up:
            up.put_file(io.BytesIO(tar_bytes), f"/{folder}/in.tar.gz")
            up.put_file(io.BytesIO(task_text.encode()), f"/{folder}/task.md")
            up.put_file(io.BytesIO(resources_text.encode()), f"/{folder}/resources.md")
            up.put_file(io.BytesIO(json.dumps(spec).encode()), f"/{folder}/spec.json")
        image_id = st.get("aar_image_id")
        if not image_id:
            raise RuntimeError("no AAR image yet (run ./opt setup)")
        app = modal.App.lookup(names.APP, create_if_missing=True)
        sb = modal.Sandbox.create(
            "python3", "/opt/runtime/aar_runner.py", app=app, image=modal.Image.from_id(image_id),
            cpu=cpu, memory=memory, timeout=int(minutes * 60 + 600),
            secrets=[modal.Secret.from_name(n) for n in (names.CLAUDE_SECRET, *map(names.grant_secret, grants))],
            volumes={"/aar": names.aar_volume().with_mount_options(sub_path=folder)},
            tags={"aar": run_id, "task": task})
    except Exception as e:
        r.update(status="error", cost=0.0, error=f"could not start: {e}"[:500], ended=time.time())
        put(run_id, r)
        return False, f"Could not start the run: {e}", None
    r.update(status="running", sandbox_id=sb.object_id)
    put(run_id, r)
    return True, (f"Started AAR run {run_id} ({minutes:g} min, {cpu:g} CPU, {memory} MiB, ${reserve:.2f} reserved; "
                  f"deadline {time.strftime('%H:%M UTC', time.gmtime(deadline))}).\n"
                  f"Follow it with: agentctl aar status {run_id}   (or: agentctl aar wait {run_id})"), run_id


def result(r, run_id):
    raw = _read(f"{_folder(r['task'], run_id)}/result.json")
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def settle(run_id, r, now=None):
    """Bring one active run's record up to date. Returns the (possibly changed) record."""
    if r.get("status") in ENDED:
        return r
    now = now or time.time()
    if _sandbox(r) is not None:
        return r
    res = result(r, run_id)
    status = res.get("status")
    if status not in ENDED:
        status, res["reason"] = "error", res.get("reason") or "the sandbox ended without a result"
    used = max(0.0, now - r["created"])
    r.update(status=status, reason=str(res.get("reason") or "")[:500], ended=now, elapsed=round(used),
             cost=round(min(r["reserved"], r["rate"] * (used + BOOT_ALLOWANCE)), 4),
             usage_start=res.get("usage_start"), usage_end=res.get("usage_end"))
    put(run_id, r)
    return r


def settle_all(now=None):
    changed = {}
    for run_id, r in runs().items():
        if r.get("status") not in ENDED:
            new = settle(run_id, dict(r), now)
            if new.get("status") != r.get("status"):
                changed[run_id] = new.get("status")
    return changed


def stop(task, run_id, why="no reason given", hard=False):
    r = runs(task).get(run_id)
    if not r:
        return False, f"No AAR run {run_id} in this task."
    r = settle(run_id, r)
    if r.get("status") in ENDED:
        return False, f"Run {run_id} has already ended ({r['status']})."
    sb = _sandbox(r)
    if sb is None:
        return False, "Its sandbox is already gone; it will be settled shortly."
    if hard:
        sb.terminate()
        return True, f"Terminated {run_id}."
    sb.filesystem.write_text(why[:300], "/run/aar-stop")
    return True, f"Asked {run_id} to stop; it ends within about a minute and commits its work."


def stop_all(task, why):
    for run_id, r in runs(task).items():
        if r.get("status") not in ENDED:
            try:
                stop(task, run_id, why)
            except Exception as e:
                print("could not stop", run_id, e)


def send(task, run_id, text):
    r = runs(task).get(run_id)
    if not r:
        return False, f"No AAR run {run_id} in this task."
    sb = _sandbox(r)
    if sb is None:
        return False, f"Run {run_id} is not running."
    mid = f"{time.time_ns()}"
    sb.filesystem.write_text(json.dumps({"id": mid, "at": time.time(), "text": text[:8000]}),
                             f"/aar/messages/inbox/{mid}.json")
    return True, f"Delivered to {run_id}'s inbox (it reads it with aarctl inbox)."


def describe(run_id, r):
    took = r.get("elapsed") if r.get("elapsed") is not None else time.time() - r["created"]
    cost = f"${r['cost']:.2f}" if r.get("cost") is not None else f"≤${r['reserved']:.2f} reserved"
    label = f" [{r['label']}]" if r.get("label") else ""
    why = f" ({r['reason']})" if r.get("reason") else (f" ({r['error']})" if r.get("error") else "")
    use = ""
    a, b = r.get("usage_start") or {}, r.get("usage_end") or {}
    for k, name in (("five_hour", "5h"), ("seven_day", "week")):
        if (a.get(k) or {}).get("utilization") is not None and (b.get(k) or {}).get("utilization") is not None:
            use += f" {name} {a[k]['utilization']:.0%}→{b[k]['utilization']:.0%}"
    return (f"{run_id}{label}: {r['status']}{why} | {took / 60:.0f} of {r['minutes']:g} min | {cost}"
            + (f" | plan usage{use}" if use else "") + (f" | model {r['model']}" if r.get("model") else ""))


def status(task, run_id=None):
    mine = runs(task)
    if run_id:
        if run_id not in mine:
            return False, f"No AAR run {run_id} in this task.", None
        r = settle(run_id, mine[run_id])
        text = describe(run_id, r)
        msgs = _read(f"{_folder(task, run_id)}/messages/outbox.jsonl")
        if msgs:
            n = len(msgs.splitlines())
            text += f"\nIt has sent {n} message(s): agentctl aar messages {run_id}"
        return True, text, r.get("status")
    if not mine:
        return True, "No AAR runs yet.", None
    rows = [describe(i, settle(i, mine[i])) for i in sorted(mine)]
    return True, "\n".join(rows[-40:]), None


def tail(task, run_id, rel, nbytes):
    if run_id not in runs(task):
        return False, f"No AAR run {run_id} in this task."
    raw = _read(f"{_folder(task, run_id)}/{rel}")
    if raw is None:
        return True, "(nothing yet: files reach storage about once a minute)"
    return True, raw[-nbytes:].decode(errors="replace")


def fetch(task, run_id):
    """A tar.gz of the run's folder (without the uploaded archive and the git internals; work.bundle has
    the history once the run ends), as much as fits in MAX_FETCH, smallest files first."""
    if run_id not in runs(task):
        return None, f"No AAR run {run_id} in this task."
    vol, base = names.aar_volume(), _folder(task, run_id)
    try:
        entries = [e for e in vol.listdir(base, recursive=True) if e.type == modal.volume.FileEntryType.FILE]
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None, "The run has written nothing yet."
    name = lambda e: e.path.lstrip("/")[len(base):].lstrip("/")
    keep = [e for e in entries if name(e) != "in.tar.gz" and not name(e).startswith("work/.git/")]
    keep.sort(key=lambda e: e.size)
    buf, total, left_out = io.BytesIO(), 0, []
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for e in keep:
            if total + e.size > MAX_FETCH:
                left_out.append(f"{name(e)} ({e.size / 2**20:.1f} MB)")
                continue
            data = b"".join(vol.read_file(e.path))
            info = tarfile.TarInfo(name(e))
            info.size, info.mtime = len(data), int(time.time())
            tar.addfile(info, io.BytesIO(data))
            total += e.size
        if left_out:
            note = ("Not fetched (over the limit per fetch):\n" + "\n".join(left_out) + "\n").encode()
            info = tarfile.TarInfo("NOT_FETCHED.txt")
            info.size = len(note)
            tar.addfile(info, io.BytesIO(note))
    return buf.getvalue(), f"{len(keep) - len(left_out)} files, {total / 2**20:.1f} MB"


def kill_orphans(now=None):
    """Stop active runs whose optimizer task is no longer wanted (stopped, held or finished)."""
    out = {}
    for run_id, r in runs().items():
        if r.get("status") in ENDED:
            continue
        t = sbx.get_task(r["task"]) or {}
        if t.get("desired") != "running":
            ok, text = stop(r["task"], run_id, "the optimizer's task was stopped")
            out[run_id] = text
    return out
