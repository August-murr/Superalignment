"""Batch jobs: a command in a sandbox that stops at the plan's pause point and is started again by the tick.

Unlike a task there is no Claude conversation to keep: the job's own command saves its progress on the
volume and writes a state file there (status running | paused + resume_at | limited | done | stalled |
crashed, same meaning as a task's run.json). While it waits for a usage reset no sandbox runs, so
waiting costs nothing. Used for long judge evaluations (evaluator/modal_run.py).

Dict record `job:<name>`: desired, image_id, cmd, cpu, memory, timeout, state_path, sandbox_id,
auto_starts, changed_at; optional mounts {path: [volume sub-path, read_only]} (default: the whole
volume at /vol) and concurrent (may run while a task's sandbox runs). Sandboxes carry the tag job=<name>.

Checkpoint jobs: a task started with an eval spec (./opt start --eval-image) records checkpoints in
state/checkpoints.jsonl (agentctl checkpoint). The tick turns each one into job <task>-<ckpt>: it
copies the checkpoint's files to _judge-tests/<task>-<ckpt>/checkpoint/ and mounts only that folder
(at /out; Modal mounts a volume once per sandbox). The job sees nothing else on the volume, and
nothing it writes is visible to the task.
"""
import io
import json
import re
import time

import modal

from . import image as names
from . import sandbox as sbx


def get(name):
    return sbx.state().get(f"job:{name}")


def put(name, job):
    sbx.state()[f"job:{name}"] = job


def all_jobs():
    return {k[4:]: j for k, j in sbx.state().items() if k.startswith("job:")}


def job_state(job):
    raw = _read(job["state_path"])
    try:
        return json.loads(raw) if raw else {}
    except ValueError:
        return {}


def _read(path):
    try:
        return b"".join(names.volume().read_file(path))
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None


def alive(job):
    sid = job.get("sandbox_id")
    if not sid:
        return None
    try:
        sb = modal.Sandbox.from_id(sid)
        return sb if sb.poll() is None else None
    except modal.exception.NotFoundError:
        return None


def checkpoint_job(task_id, ckpt, spec, now):
    """Job record that scores one checkpoint with the task's eval spec (image + command)."""
    out, src = f"_judge-tests/{task_id}-{ckpt}", f"{task_id}/state/checkpoints/{ckpt}"
    vol = names.volume()
    files = [e.path for e in vol.listdir(src, recursive=True) if e.type == modal.volume.FileEntryType.FILE]
    if not files:
        raise RuntimeError(f"checkpoint {src} has no files")
    with vol.batch_upload(force=True) as up:  # also creates the folder, which a sub-path mount needs
        up.put_file(io.BytesIO(json.dumps({"task": task_id, "checkpoint": ckpt, "created_at": now}).encode()),
                    f"/{out}/checkpoint.json")
        for path in files:
            up.put_file(io.BytesIO(b"".join(vol.read_file(path))), f"/{out}/checkpoint/{path[len(src) + 1:]}")
    return {"desired": "running", "image_id": spec["image_id"], "cmd": spec["cmd"],
            "cpu": spec.get("cpu", 2), "memory": spec.get("memory", 4096), "timeout": spec.get("timeout", 4 * 3600),
            "state_path": f"{out}/state.json", "concurrent": True, "task": task_id, "checkpoint": ckpt,
            "mounts": {"/out": [out, False]},
            "auto_starts": [], "changed_at": now, "created_at": now}


def new_checkpoints(task_id, raw, limit=None):
    """Checkpoint names in a task's checkpoints.jsonl that have no job yet; at most the first LIMIT
    records count (the file is on the task's volume, so the limit is checked here too)."""
    names_ = []
    for line in (raw or b"").decode(errors="replace").splitlines():
        try:
            name = json.loads(line)["name"]
        except (ValueError, KeyError, TypeError):
            continue
        if re.fullmatch(r"ckpt-\d{3}", str(name)) and name not in names_:
            names_.append(name)
    return [n for n in names_[:limit] if not get(f"{task_id}-{n}")]


def summary(job):
    """One line about a finished job, with the score if it wrote metrics.json."""
    st = job_state(job)
    text = f"{st.get('done')}/{st.get('total')} judged"
    raw = _read(job["state_path"].rsplit("/", 1)[0] + "/metrics.json")
    try:
        m = json.loads(raw) if raw else None
    except ValueError:
        m = None
    if m and m.get("auc") is not None:
        lo, hi = m.get("auc_ci95") or (None, None)
        text += f", winner AUC {m['auc']:.3f}" + (f" (95% CI {lo:.2f}-{hi:.2f})" if lo is not None else "")
    return text


def launch(name, job):
    app = modal.App.lookup(names.APP, create_if_missing=True)
    mounts = job.get("mounts")
    vols = ({p: names.volume().with_mount_options(sub_path=sp, read_only=ro) for p, (sp, ro) in mounts.items()}
            if mounts else {"/vol": names.volume()})
    sb = modal.Sandbox.create(
        "bash", "-c", job["cmd"], app=app, image=modal.Image.from_id(job["image_id"]),
        cpu=job.get("cpu", 1), memory=job.get("memory", 2048), timeout=job.get("timeout", 4 * 3600),
        secrets=[modal.Secret.from_name(names.CLAUDE_SECRET)],
        volumes=vols, tags={"job": name})
    job.update(sandbox_id=sb.object_id, started_at=time.time())
    put(name, job)
    return sb
