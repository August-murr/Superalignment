"""Moving messages between Telegram, Modal storage and the sandbox.

Incoming messages are stored in the Dict first (inbox:<task>:<update_id>) and handed
to the sandbox when one is running for that task. Outgoing ones are files in the
task's outbox; the runner sends them, and the tick sends leftovers when no sandbox
is running.
"""
import json
import time

import modal

from . import image as names
from . import sandbox as sbx
from . import telegram


def queue_inbox(task_id, msg_id, text, sent_at):
    sbx.state()[f"inbox:{task_id}:{msg_id}"] = {"id": msg_id, "text": text, "at": sent_at}


def pending(task_id):
    prefix = f"inbox:{task_id}:"
    return {k: v for k, v in sbx.state().items() if k.startswith(prefix)}


def deliver_pending(task_id, sb):
    """Write queued messages into the running sandbox. Returns how many."""
    n = 0
    st = sbx.state()
    for key, m in sorted(pending(task_id).items(), key=lambda kv: kv[1]["at"]):
        sb.filesystem.write_text(json.dumps(m), f"/data/inbox/{m['id']}.json")
        del st[key]
        n += 1
    return n


def flush_outbox(task_id):
    """Send messages left in a stopped task's outbox. Only when no sandbox runs for it."""
    vol = names.volume()
    try:
        entries = [e.path for e in vol.listdir(f"{task_id}/outbox") if e.path.endswith(".json")
                   and not e.path.split("/")[-1].startswith(".")]
    except (FileNotFoundError, modal.exception.NotFoundError):
        return 0
    sent = 0
    for path in sorted(entries):
        m = json.loads(b"".join(vol.read_file(path)))
        if m.get("kind") not in ("done", "wait", "rest"):  # the runner reports these itself
            send_once(task_id, m)
            sent += 1
        vol.remove_file(path)
    return sent


def send_once(task_id, m):
    """Send an outgoing message unless it was already sent (retries are safe)."""
    key = f"sent:{m['id']}"
    st = sbx.state()
    if st.get(key):
        return False
    telegram.send(telegram.format_out(task_id, m["kind"], m["text"]))
    st[key] = time.time()
    return True
