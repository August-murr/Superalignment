"""One pass of the scheduler. Runs on Modal every 5 minutes; also callable locally."""
import os
import time

import modal

from . import sandbox as sbx
from .decide import ENDED, decide


def run_once(now=None):
    now = now or time.time()
    st = sbx.state()
    tasks = {k[5:]: t for k, t in st.items() if k.startswith("task:")}  # reading also keeps them from expiring
    wanted = []
    for i, t in tasks.items():
        if t.get("desired") != "running":
            continue
        status = sbx.run_json(i).get("status")
        if status in ENDED:  # finished: no longer a candidate
            t.update(desired="finished", changed_at=now)
            sbx.put_task(i, t)
        else:
            wanted.append(i)
    sb = sbx.alive()
    record = {"at": now, "task": None, "action": "nothing", "why": "no active task"}
    if wanted:
        task_id = max(wanted, key=lambda i: tasks[i].get("changed_at", 0))
        t = tasks[task_id]
        run = sbx.run_json(task_id)
        has_messages = run.get("status") in ("waiting", "resting") and bool(_pending(task_id))
        action, why = decide(t, run, now, alive=sb is not None, has_messages=has_messages)
        record.update(task=task_id, action=action, why=why)
        if action == "hold":
            t.update(desired="held", held_reason=why, changed_at=now)
            sbx.put_task(task_id, t)
            notify(task_id, f"⚠️ Not restarting it anymore: {why}. Look at ./opt logs {task_id}, "
                            f"then continue with ./opt resume {task_id}.")
        elif action == "start":
            t["auto_starts"] = [s for s in t.get("auto_starts", []) if now - s < 3600] + [now]
            sbx.put_task(task_id, t)
            try:
                new = sbx.launch(task_id, modal.Image.from_id(st["image_id"]))
                record["sandbox"] = new.object_id
                # ./opt stop may have happened while we were starting.
                if (sbx.get_task(task_id) or {}).get("desired") != "running":
                    sbx.stop_gracefully(new)
                    record["why"] += "; stopped again: no longer wanted"
            except modal.exception.AlreadyExistsError:
                record["why"] += "; another start won the race"
    try:  # lab jobs: settle finished ones, cancel overdue ones (control/lab.py)
        from . import lab
        changed = lab.settle_all(now)
        if changed:
            record["lab"] = changed
    except Exception as e:
        record["lab_error"] = str(e)[:300]
    try:  # AAR runs: settle ended ones, stop those whose optimizer task was stopped (control/aar.py)
        from . import aar
        changed = aar.settle_all(now)
        if changed:
            record["aar"] = changed
        orphans = aar.kill_orphans(now)
        if orphans:
            record["aar_stopped"] = orphans
    except Exception as e:
        record["aar_error"] = str(e)[:300]
    try:
        spawn_checkpoint_jobs(tasks, now, record)
        run_jobs(now, record)
    except Exception as e:  # jobs must never break task scheduling
        record["jobs_error"] = str(e)[:300]
    if os.environ.get("TELEGRAM_CHAT_ID"):
        send_leftovers(tasks, now, record)
    st["last_tick"] = record
    print("tick:", record, flush=True)
    return record


def spawn_checkpoint_jobs(tasks, now, record):
    """A job per new checkpoint of tasks that have an eval spec (see control/jobs.py)."""
    from . import jobs

    for task_id, t in tasks.items():
        if not t.get("eval"):
            continue
        raw = sbx.read_file(task_id, "state/checkpoints.jsonl")
        for ckpt in jobs.new_checkpoints(task_id, raw, t.get("max_checkpoints")):
            name = f"{task_id}-{ckpt}"
            jobs.put(name, jobs.checkpoint_job(task_id, ckpt, t["eval"], now))
            record[f"job:{name}"] = "created"
            notify(task_id, f"🧪 Scoring {ckpt} on the held-out set (job {name}).")


def run_jobs(now, record):
    """Batch jobs (control/jobs.py): restart after a usage reset, mark finished, hold after repeated crashes."""
    from . import jobs

    task_sb = sbx.alive()  # an optimizer task shares the plan's usage: never run both at once
    for name, job in jobs.all_jobs().items():  # reading also keeps them from expiring
        if job.get("desired") != "running":
            continue
        st = jobs.job_state(job)
        if st.get("status") in ENDED and not jobs.alive(job):
            job.update(desired="finished", changed_at=now)
            jobs.put(name, job)
            record[f"job:{name}"] = f"finished: {st.get('status')}"
            notify(name, f"✅ Finished: {jobs.summary(job)}." if st["status"] == "done"
                   else f"⚠️ Stopped and not restarting: {st.get('reason')}.")
            continue
        action, why = decide(job, st, now, alive=jobs.alive(job) is not None)
        record[f"job:{name}"] = f"{action}: {why}"
        if action == "hold":
            job.update(desired="held", held_reason=why, changed_at=now)
            jobs.put(name, job)
            notify(name, f"⚠️ Not restarting it anymore: {why}.")
        elif action == "start":
            if task_sb is not None and not job.get("concurrent"):
                record[f"job:{name}"] = "wait: an optimizer task is running"
                continue
            job["auto_starts"] = [s for s in job.get("auto_starts", []) if now - s < 3600] + [now]
            jobs.launch(name, job)
            record[f"job:{name}"] += f"; started {job['sandbox_id']}"


def notify(task_id, text):
    if os.environ.get("TELEGRAM_CHAT_ID"):
        from . import telegram
        try:
            telegram.send(f"[{task_id}] {text}")
        except Exception as e:
            print("telegram failed:", e)


def send_leftovers(tasks, now, record):
    """Messages a sandbox couldn't send before it ended; queued input for a running one."""
    from . import messages

    sb = sbx.alive()
    running = sb.get_tags().get("task") if sb else None
    for task_id, t in tasks.items():
        if now - t.get("changed_at", 0) > 2 * 86400 and t.get("desired") != "running":
            continue
        try:
            if task_id == running:
                if messages.pending(task_id):
                    record[f"delivered:{task_id}"] = messages.deliver_pending(task_id, sb)
            elif sbx.alive() is None:  # never touch an outbox a sandbox is using
                n = messages.flush_outbox(task_id)
                if n:
                    record[f"sent:{task_id}"] = n
        except Exception as e:
            print("leftover messages for", task_id, "failed:", e)


def _pending(task_id):
    from . import messages
    return messages.pending(task_id)
