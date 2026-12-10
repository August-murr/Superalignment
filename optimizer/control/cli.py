"""The ./opt command."""
import argparse
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env():
    """Read .env into the environment. Must run before modal is imported."""
    path = ROOT / ".env"
    if not path.exists():
        sys.exit("No .env file. It needs CLAUDE_CODE_OAUTH_TOKEN, MODAL_TOKEN_ID and MODAL_TOKEN_SECRET.")
    for line in path.read_text().splitlines():
        m = re.match(r"^([A-Z][A-Z0-9_]*)=(.*)$", line.strip())
        if m and m.group(2).strip():
            os.environ[m.group(1)] = m.group(2).strip()
    missing = [k for k in ("CLAUDE_CODE_OAUTH_TOKEN", "MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET") if not os.environ.get(k)]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)}")


load_env()

import modal  # noqa: E402

from . import image as names  # noqa: E402
from . import sandbox as sbx  # noqa: E402

from .decide import ENDED  # noqa: E402  (nothing restarts these except ./opt resume)
TASK_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,40}$")


def ago(ts):
    if not ts:
        return "-"
    s = int(time.time() - ts)
    sign, s = ("in ", -s) if s < 0 else ("", s)
    txt = f"{s}s" if s < 120 else f"{s // 60}m" if s < 7200 else f"{s / 3600:.1f}h"
    return f"{sign}{txt}" + ("" if sign else " ago")


def utc(ts):
    return datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if ts else "-"


def get_task(task_id, required=True):
    t = sbx.state().get(f"task:{task_id}")
    if not t and required:
        sys.exit(f"No task called '{task_id}'. See ./opt status")
    return t


def put_task(task_id, t):
    sbx.state()[f"task:{task_id}"] = t


def active_task(sb):
    return sb.get_tags().get("task") if sb else None


run_json = sbx.run_json


def build_image():
    """The optimizer's image and the AAR runs' image (both cached when nothing changed)."""
    app = modal.App.lookup(names.APP, create_if_missing=True)
    img = names.sandbox_image().build(app)
    sbx.state()["image_id"] = img.object_id
    sbx.state()["aar_image_id"] = names.aar_image().build(app).object_id
    return img


def put_secret(name, values):
    """Create or replace a Modal Secret. Values never appear on a command line."""
    with tempfile.NamedTemporaryFile("w", suffix=".json", dir="/dev/shm") as f:
        os.chmod(f.name, 0o600)
        json.dump(values, f)
        f.flush()
        p = subprocess.run([sys.executable, "-m", "modal", "secret", "create", "--force", name, "--from-json", f.name],
                           capture_output=True, text=True)
    if p.returncode:
        sys.exit(f"Could not store {name} in Modal: " + p.stderr.strip()[-300:])


def secret_exists(name):
    try:
        modal.Secret.from_name(name).hydrate()
        return True
    except modal.exception.NotFoundError:
        return False


def sync_secret():
    put_secret(names.CLAUDE_SECRET, {"CLAUDE_CODE_OAUTH_TOKEN": os.environ["CLAUDE_CODE_OAUTH_TOKEN"]})


def deploy():
    p = subprocess.run([sys.executable, "-m", "modal", "deploy", "-m", "control.cloud"], cwd=ROOT,
                       capture_output=True, text=True)
    if p.returncode:
        sys.exit("Deploying to Modal failed:\n" + (p.stdout + p.stderr)[-1500:])


# ------------------------------------------------------------------- commands

def cmd_setup(a):
    sync_secret()
    names.volume().hydrate()
    names.aar_volume().hydrate()
    sbx.state().hydrate()
    # Placeholders until ./opt telegram fills them in, so everything can refer to them.
    for name in (names.TELEGRAM_SECRET, names.RELAY_SECRET):
        if not secret_exists(name):
            put_secret(name, {"TELEGRAM_NOT_SET_UP": "1"})
    if not a.keep_image:
        with modal.enable_output():
            build_image()
    deploy()
    print("Ready: image, storage, Claude token and the 5-minute scheduler are in place on Modal.")


def refuse_if_busy(task_id, sleeping_ok=False):
    sb = sbx.alive()
    if sb:
        sys.exit(f"'{active_task(sb)}' is running. Only one task can be active. Stop it first: ./opt stop {active_task(sb)}")
    if sleeping_ok:  # testing only: another task may be asleep, as long as no sandbox runs
        return
    for key, j in sbx.state().items():  # batch jobs (control/jobs.py) share the plan's usage too
        if key.startswith("job:") and j.get("desired") == "running" and not j.get("concurrent"):
            sys.exit(f"Job '{key[4:]}' is running (evaluator/modal_run.py status). Stop it first or let it finish.")
    for key, t in sbx.state().items():
        if (key.startswith("task:") and key != f"task:{task_id}" and t.get("desired") == "running"
                and run_json(key[5:]).get("status") not in ENDED):
            sys.exit(f"'{key[5:]}' is active. Stop it first: ./opt stop {key[5:]}")


def go(task_id, t, lifetime, fake_limit=None):
    img = build_image()
    t.update(desired="running", changed_at=time.time(), auto_starts=[], fake_limit=fake_limit)
    t.pop("held_reason", None)
    put_task(task_id, t)
    try:
        sb = sbx.launch(task_id, img, lifetime)
    except modal.exception.AlreadyExistsError:
        sys.exit("A sandbox is already running.")
    print(f"Started '{task_id}' in {sb.object_id}. You can close this terminal. Follow it with: ./opt logs {task_id} -f")


def cmd_start(a):
    if not TASK_RE.match(a.task):
        sys.exit("Task names use a-z, 0-9 and '-'.")
    if get_task(a.task, required=False):
        sys.exit(f"'{a.task}' already exists. Continue it with: ./opt resume {a.task}")
    prompt = Path(a.prompt_file).read_text() if a.prompt_file else a.prompt
    if not prompt:
        sys.exit("Give the task with --prompt-file FILE or --prompt TEXT.")
    refuse_if_busy(a.task, a.while_others_sleep)
    deadline = None
    if a.deadline:
        deadline = datetime.fromisoformat(a.deadline.replace("Z", "+00:00")).timestamp()
        if deadline < time.time():
            sys.exit("--deadline is in the past.")
    spec = {"id": a.task, "model": a.model, "disallow": a.disallow or [], "deadline": deadline,
            "block_hosts": a.block_hosts or [], "max_checkpoints": a.max_checkpoints,
            "checkpoint_path": a.checkpoint_path, "rate_cmd": a.rate_cmd, "final_week": a.final_week,
            "open_ended": a.open_ended}
    with names.volume().batch_upload(force=True) as up:
        up.put_file(io.BytesIO(prompt.encode()), f"/{a.task}/state/task.md")
        up.put_file(io.BytesIO(json.dumps(spec).encode()), f"/{a.task}/state/task.json")
        if a.seed:  # the task's starting files; the runner makes them the first commit
            seed, modes = Path(a.seed), {}
            for f in sorted(seed.rglob("*")):
                if f.is_file() and ".git" not in f.relative_to(seed).parts:
                    up.put_file(str(f), f"/{a.task}/work/{f.relative_to(seed)}")
                    if f.stat().st_mode & 0o111:
                        modes[str(f.relative_to(seed))] = 0o755
            # uploads don't keep the executable bit; the runner restores it before the first commit
            up.put_file(io.BytesIO(json.dumps(modes).encode()), f"/{a.task}/state/seed_modes.json")
    t = {"created_at": time.time(), "model": a.model, "cpu": a.cpu, "memory": a.memory,
         "max_checkpoints": a.max_checkpoints}
    if a.eval_image:  # checkpoints get scored on a held-out set by this image (see control/jobs.py)
        t["eval"] = json.loads(Path(a.eval_image).read_text())
    go(a.task, t, a.lifetime, a.fake_limit)


def cmd_resume(a):
    t = get_task(a.task)
    prompt = Path(a.prompt_file).read_text() if a.prompt_file else a.prompt
    refuse_if_busy(a.task)
    if a.model:  # the runner reads the model from task.json; the conversation carries over
        spec = json.loads(sbx.read_file(a.task, "state/task.json") or b"{}")
        spec["model"] = a.model
        with names.volume().batch_upload(force=True) as up:
            up.put_file(io.BytesIO(json.dumps(spec).encode()), f"/{a.task}/state/task.json")
        t["model"] = a.model
        print(f"Model for '{a.task}' is now {a.model}.")
    if prompt:
        # task.md keeps every instruction, in case the conversation is ever lost.
        old = (sbx.read_file(a.task, "state/task.md") or b"").decode()
        with names.volume().batch_upload(force=True) as up:
            up.put_file(io.BytesIO(prompt.encode()), f"/{a.task}/state/next.md")
            up.put_file(io.BytesIO(f"{old}\n\n---\nLater instruction:\n\n{prompt}".encode()), f"/{a.task}/state/task.md")
    go(a.task, t, a.lifetime)


def cmd_stop(a):
    t = get_task(a.task)
    t["desired"] = "stopped"
    t["changed_at"] = time.time()
    put_task(a.task, t)
    from . import aar
    aar.stop_all(a.task, "the operator stopped the optimizer")
    sb = sbx.alive()
    if not sb or active_task(sb) != a.task:
        print(f"'{a.task}' is stopped (no sandbox was running).")
        return
    if sbx.stop_gracefully(sb):
        print(f"'{a.task}' stopped and saved.")
    else:
        sbx.hard_kill(sb)
        print(f"'{a.task}' did not stop in time and was killed. Files and conversation are still on the volume.")


def cmd_kill(a):
    """For testing: no warning. Does not change whether the task should run."""
    get_task(a.task)
    sb = sbx.alive()
    if not sb or active_task(sb) != a.task:
        sys.exit("No sandbox is running for this task.")
    sbx.hard_kill(sb)
    print(f"Killed {sb.object_id} without warning.")


def cmd_status(a):
    sb = sbx.alive()
    running = active_task(sb)
    rows = [(k[5:], t) for k, t in sbx.state().items() if k.startswith("task:")]
    if a.task:
        rows = [r for r in rows if r[0] == a.task] or sys.exit(f"No task called '{a.task}'.")
    if not rows:
        print("No tasks yet.")
    for task_id, t in sorted(rows, key=lambda r: -r[1].get("created_at", 0)):
        r = run_json(task_id)
        st = r.get("status", "starting")
        if running == task_id:
            st = "running"
        elif st == "running":
            st = "interrupted (sandbox is gone)"
        if t.get("desired") == "held":
            st = f"held, not restarting: {t.get('held_reason')}. Continue with ./opt resume {task_id}"
        print(f"{task_id}: {st}" + (f" | {r['reason']}" if r.get("reason") and st == r.get("status") else ""))
        print(f"  wanted: {'-' if st in ENDED or t.get('desired') == 'finished' else t.get('desired')} | sandboxes used: {r.get('runs', 0)} | session {r.get('session_id', '-')}")
        print(f"  updated {ago(r.get('updated_at'))} | conversation lost {r.get('lost_context', 0)}x")
        if st == "waiting":
            print("  waiting for your reply on Telegram; your reply starts it again")
        if r.get("resume_at") and st in ("paused", "limited", "resting"):
            note = "starts again automatically" if t.get("desired") == "running" else "will not restart (stopped)"
            print(f"  sleeping until {utc(r['resume_at'])} ({ago(r['resume_at'])}), then {note}")
        for n, w in ((r.get("rate_limit") or {}).get("unifiedWindows") or {}).items():
            print(f"  usage {n}: {w['utilization']:.0%}, resets {utc(w['resetsAt'])}")
    res = sbx.reserve()
    tick = sbx.state().get("last_tick")
    print(f"\nPause points: 5-hour {res['five_hour']:.0%}, weekly {res['seven_day']:.0%} (change with ./opt budget)")
    if tick:
        print(f"Scheduler last checked {ago(tick['at'])}: {tick['action']} ({tick['why']})")


def cmd_telegram(a):
    """Connect the bot: find your chat, store the secrets, point Telegram at the web endpoint."""
    from . import telegram

    token = os.environ.get("TELEGRAM_BOT_TOKEN") or sys.exit("Put TELEGRAM_BOT_TOKEN in .env first.")
    me = telegram.call("getMe", token)
    chat = a.chat_id
    if not chat:
        telegram.call("deleteWebhook", token)  # getUpdates only works without one
        ups = telegram.call("getUpdates", token, timeout=10)
        chats = {u["message"]["chat"]["id"]: u["message"]["chat"] for u in ups
                 if (u.get("message") or {}).get("chat", {}).get("type") == "private"}
        if len(chats) != 1:
            sys.exit(f"Found {len(chats)} private chats with @{me['username']}. Send it a message from your "
                     "own account (and only yours), then run this again.")
        chat = next(iter(chats))
    import secrets as rnd
    # keep the relay token if there is one: a running sandbox holds it (the lab needs it)
    hook_secret, relay_token = rnd.token_urlsafe(32), sbx.state().get("relay_token") or rnd.token_urlsafe(32)
    sbx.state()["relay_token"] = relay_token
    put_secret(names.TELEGRAM_SECRET, {"TELEGRAM_BOT_TOKEN": token, "TELEGRAM_CHAT_ID": str(chat),
                                       "TELEGRAM_WEBHOOK_SECRET": hook_secret, "RELAY_TOKEN": relay_token})
    deploy()  # picks up the new secret
    url = modal.Function.from_name(names.APP, "web").get_web_url().rstrip("/")
    put_secret(names.RELAY_SECRET, {"RELAY_URL": f"{url}/out", "RELAY_TOKEN": relay_token})
    telegram.call("setWebhook", token, url=f"{url}/telegram", secret_token=hook_secret,
                  allowed_updates=["message"])
    telegram.send("Connected. You'll hear from your tasks here, and messages you write here go to the "
                  "active task. Starting and stopping tasks stays in the Codespace.", chat_id=chat, token=token)
    print(f"Connected @{me['username']} to your chat. Sandboxes started from now on can message you.")


def cmd_relay(a):
    """The sandbox's relay (used by the lab) without Telegram. ./opt telegram later replaces it."""
    import secrets as rnd
    relay_token = sbx.state().get("relay_token") or rnd.token_urlsafe(32)
    sbx.state()["relay_token"] = relay_token
    put_secret(names.TELEGRAM_SECRET, {"RELAY_TOKEN": relay_token, "TELEGRAM_NOT_SET_UP": "1"})
    deploy()
    url = modal.Function.from_name(names.APP, "web").get_web_url().rstrip("/")
    put_secret(names.RELAY_SECRET, {"RELAY_URL": f"{url}/out", "RELAY_TOKEN": relay_token})
    print("Relay ready (lab works; no Telegram messages). Sandboxes started from now on use it.")


def cmd_grant(a):
    """Give Claude a key. Stored as its own Modal Secret; the running task gets it at once."""
    import getpass

    var = a.name
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{1,60}", var):
        sys.exit("Use an environment variable name like OPENROUTER_API_KEY.")
    grants = [g for g in (sbx.state().get("grants") or []) if g != var]
    sb = sbx.alive()
    aar_grants = [g for g in (sbx.state().get("aar_grants") or []) if g != var]
    if a.remove:
        sbx.state()["grants"] = grants
        sbx.state()["aar_grants"] = aar_grants
        subprocess.run([sys.executable, "-m", "modal", "secret", "delete", "-y", names.grant_secret(var)],
                       capture_output=True)
        note = (f"The user removed {var}. Running sandboxes keep it until they restart; don't rely on it.")
        print(f"Removed {var}. A running task keeps it until its sandbox restarts.")
    else:
        value = sys.stdin.readline().strip() if a.stdin else getpass.getpass(f"Value for {var} (hidden): ").strip()
        if not value:
            sys.exit("Empty value, nothing changed.")
        put_secret(names.grant_secret(var), {var: value})
        sbx.state()["grants"] = grants + [var]
        sbx.state()["aar_grants"] = aar_grants + ([var] if a.aar else [])
        note = (f"The user granted {var}. It is in ~/.grants.env: in each command that needs it, start with "
                f"`source ~/.grants.env && ...` and use ${var}. Don't print it or write it into files or commits.")
        if a.aar:
            note += f" Your AAR runs may have it too: agentctl aar start --grant {var}."
        if a.note_file:
            note += "\n\n" + Path(a.note_file).read_text()
        if sb:  # hand it to the running sandbox now, through stdin, not a command line
            p = sb.exec("python3", "-c", (
                "import sys,shlex,os,pwd;k,v=sys.argv[1],sys.stdin.read();f='/home/agent/.grants.env';"
                "old=[l for l in (open(f).read().splitlines() if os.path.exists(f) else []) if not l.startswith('export '+k+'=')];"
                "open(f,'w').write(''.join(x+'\\n' for x in old+['export '+k+'='+shlex.quote(v)]));"
                "a=pwd.getpwnam('agent');os.chown(f,a.pw_uid,a.pw_gid);os.chmod(f,0o600)"), var)
            p.stdin.write(value.encode())
            p.stdin.write_eof()
            p.stdin.drain()
            if p.wait():
                print("Could not hand it to the running sandbox; it gets it at its next start.")
        print(f"Granted {var}.")
    task_id = sb.get_tags().get("task") if sb else None
    if sb and task_id:
        msg_id = f"grant-{time.time_ns()}"
        sb.filesystem.write_text(json.dumps({"id": msg_id, "text": note, "at": time.time()}), f"/data/inbox/{msg_id}.json")
        print(f"Told '{task_id}'.")
    elif not sb:  # asleep: the note waits in its inbox and is handed over at its next start
        from . import messages
        for key, t in sbx.state().items():
            if key.startswith("task:") and t.get("desired") == "running":
                messages.queue_inbox(key[5:], f"grant-{time.time_ns()}", note, time.time())
                print(f"Queued for '{key[5:]}' (asleep).")


def cmd_budget(a):
    res = dict(sbx.reserve())
    for key, val in (("five_hour", a.five_hour), ("seven_day", a.week)):
        if val is not None:
            if not 1 <= val <= 100:
                sys.exit("Use a percentage from 1 to 100.")
            res[key] = val / 100
    sbx.state()["reserve"] = res
    sb = sbx.alive()
    if sb:  # the running sandbox picks it up at its next usage report
        sb.filesystem.write_text(json.dumps(res), "/run/reserve.json")
    from . import aar
    for run_id, r in aar.runs().items():  # AAR runs stop at the same points
        asb = aar._sandbox(r) if r.get("status") not in aar.ENDED else None
        if asb:
            asb.filesystem.write_text(json.dumps(res), "/run/reserve.json")
    print(f"Pause points: 5-hour {res['five_hour']:.0%}, weekly {res['seven_day']:.0%}")


def cmd_lab(a):
    from . import lab

    if any(v is not None for v in (a.cap, a.max_job, a.max_timeout, a.max_concurrent, a.protect_until, a.sandbox_rate, a.account_guard)):
        until = (datetime.fromisoformat(a.protect_until.replace("Z", "+00:00")).timestamp()
                 if a.protect_until else None)
        lab.set_policy(cap_usd=a.cap, max_job_usd=a.max_job, max_concurrent=a.max_concurrent,
                       max_timeout_s=a.max_timeout * 60 if a.max_timeout else None, protect_until=until,
                       sandbox_usd_per_h=a.sandbox_rate, account_guard_usd=a.account_guard)
    lab.settle_all()
    all_jobs = lab.jobs()
    if a.log:
        j = all_jobs.get(a.log) or sys.exit(f"No job {a.log}.")
        print(lab.log_tail(j["task"], a.log, 8000)[1])
        return
    for i in sorted(all_jobs, key=lambda i: all_jobs[i]["submitted"]):
        print(f"[{all_jobs[i]['task']}] {utc(all_jobs[i]['submitted'])}  " + lab.describe(i, all_jobs[i]))
    print(("\n" if all_jobs else "No lab jobs yet.\n") + lab.budget_text())


def cmd_usage(a):
    """Live plan usage, the way AAR runs read it (runtime/usage.py), and which source answered."""
    import shutil
    sys.path.insert(0, str(names.RUNTIME))
    import usage
    w, src = usage.current(os.environ["CLAUDE_CODE_OAUTH_TOKEN"], allow_probe=bool(shutil.which("claude")))
    if not w:
        sys.exit(f"Could not read usage: {src}")
    print(f"Claude plan usage (source: {src}):")
    print(usage.describe(w, sbx.reserve()))


def cmd_aar(a):
    """AAR runs (control/aar.py): list them, show one's files, fetch one, or change the limits."""
    from . import aar

    if any(v is not None for v in (a.max_concurrent, a.max_minutes)):
        aar.set_policy(max_concurrent=a.max_concurrent, max_minutes=a.max_minutes)
    aar.settle_all()
    runs = aar.runs()
    if a.log:
        r = runs.get(a.log) or sys.exit(f"No run {a.log}.")
        rel = {"log": "logs/launcher.log", "runner": "logs/runner.log", "messages": "messages/outbox.jsonl",
               "result": "result.json", "task": "task.md", "resources": "resources.md"}[a.what]
        print(aar.tail(r["task"], a.log, rel, 20000)[1])
        return
    if a.fetch:
        r = runs.get(a.fetch) or sys.exit(f"No run {a.fetch}.")
        data, note = aar.fetch(r["task"], a.fetch)
        if data is None:
            sys.exit(note)
        import tarfile
        dest = ROOT / "pulled" / "aar" / a.fetch
        dest.mkdir(parents=True, exist_ok=True)
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            t.extractall(dest, filter="data")
        print(f"Fetched into {dest.relative_to(ROOT)} ({note})")
        return
    for i in sorted(runs, key=lambda i: runs[i]["created"]):
        print(f"[{runs[i]['task']}] {utc(runs[i]['created'])}  " + aar.describe(i, runs[i]))
    p = aar.policy()
    print(("\n" if runs else "No AAR runs yet.\n") +
          f"Limits: {p['max_concurrent']} runs at once, at most {p['max_minutes']} min each.")
    from . import lab
    print(lab.budget_text())


def pretty(line):
    try:
        e = json.loads(line)
    except ValueError:
        return None
    t = e.get("type")
    if t == "runner_sent":
        return f">>> {e['text'][:300]}"
    if t == "assistant":
        out = []
        for c in e["message"].get("content", []):
            if c.get("type") == "text" and c["text"].strip():
                out.append(f"claude: {c['text'].strip()}")
            elif c.get("type") == "tool_use":
                i = c.get("input", {})
                out.append(f"  [{c['name']}] {str(i.get('command') or i.get('file_path') or i)[:200]}")
        return "\n".join(out) or None
    if t == "result":
        return f"--- turn ended ({e.get('subtype')}{', error' if e.get('is_error') else ''})"
    if t == "rate_limit_event":
        w = (e.get("rate_limit_info") or {}).get("unifiedWindows") or {}
        return "  usage: " + ", ".join(f"{k} {v['utilization']:.0%}" for k, v in w.items()) if w else None
    return None


def log_files(task_id):
    try:
        entries = names.volume().listdir(f"{task_id}/logs")
    except (FileNotFoundError, modal.exception.NotFoundError):
        return []
    return sorted(e.path.split("/")[-1] for e in entries if "/run-" in e.path)


def cmd_logs(a):
    get_task(a.task)
    seen = {}
    files = log_files(a.task)
    if not a.all:
        files = files[-1:]
    while True:
        for name in files:
            raw = sbx.read_file(a.task, f"logs/{name}") or b""
            start = seen.get(name, 0)
            if name not in seen:
                print(f"===== {name}")
            end = raw.rfind(b"\n") + 1
            for line in raw[start:end].decode(errors="replace").splitlines():
                p = pretty(line)
                if p:
                    print(p, flush=True)
            seen[name] = max(end, start)
        if not a.follow:
            return
        time.sleep(3)
        files = sorted(set(files) | set(log_files(a.task)[-1:]))


def cmd_pull(a):
    """Copy the task's git repo into pulled/<task>."""
    get_task(a.task)
    sb = sbx.alive()
    helper = None
    if not sb or active_task(sb) != a.task:
        app = modal.App.lookup(names.APP, create_if_missing=True)
        helper = sb = modal.Sandbox.create(app=app, image=names.base_image(), timeout=300, cpu=0.5, memory=512,
                                           volumes={"/data": sbx.task_volume(a.task, read_only=True)})
    dest = ROOT / "pulled" / a.task
    with tempfile.TemporaryDirectory() as tmp:
        local = f"{tmp}/repo.bundle"
        try:
            p = sb.exec("bash", "-c", "git config --global --add safe.directory '*' && cd /data/work && "
                                      "git bundle create -q /tmp/pull.bundle --all")
            if p.wait():
                sys.exit("Could not read the repo: " + p.stderr.read()[-300:])
            sb.filesystem.copy_to_local("/tmp/pull.bundle", local)
        finally:
            if helper:
                helper.terminate()
        if (dest / ".git").is_dir():
            cmd = ["git", "-C", str(dest), "pull", "-q", "--ff-only", local, "main"]
        else:
            dest.parent.mkdir(exist_ok=True)
            cmd = ["git", "clone", "-q", "-b", "main", local, str(dest)]
        if subprocess.run(cmd).returncode:
            sys.exit(f"git could not update {dest}. If you edited files there, move them away first.")
    print(f"Copied to {dest.relative_to(ROOT)}")
    subprocess.run(["git", "-C", str(dest), "log", "--oneline", "-5"])


def main():
    ap = argparse.ArgumentParser(prog="./opt")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, fn, help, task=True):
        p = sub.add_parser(name, help=help)
        if task:
            p.add_argument("task")
        p.set_defaults(fn=fn)
        return p

    p = add("setup", cmd_setup, "prepare Modal: token, storage, image, scheduler", task=False)
    p.add_argument("--keep-image", action="store_true", help=argparse.SUPPRESS)
    p = add("telegram", cmd_telegram, "connect the Telegram bot from .env", task=False)
    p.add_argument("--chat-id", help="skip looking it up")
    add("relay", cmd_relay, "set up only the sandbox relay (lab), without Telegram", task=False)
    p = add("grant", cmd_grant, "give Claude a key, e.g. ./opt grant OPENROUTER_API_KEY", task=False)
    p.add_argument("name")
    p.add_argument("--remove", action="store_true")
    p.add_argument("--aar", action="store_true", help="AAR runs may have it too, when the optimizer asks")
    p.add_argument("--note-file", help="text added to the message Claude gets about the key")
    p.add_argument("--stdin", action="store_true", help="read the value from stdin instead of asking")
    p = add("start", cmd_start, "start a new task")
    p.add_argument("--prompt-file")
    p.add_argument("--prompt")
    p.add_argument("--model", help="e.g. haiku, sonnet, opus (default: your plan's default)")
    p.add_argument("--seed", help="directory whose files become the task's first commit")
    p.add_argument("--cpu", type=float, default=sbx.CPU, help=f"sandbox CPU cores (default {sbx.CPU})")
    p.add_argument("--memory", type=int, default=sbx.MEMORY_MB, help=f"sandbox memory in MiB (default {sbx.MEMORY_MB})")
    p.add_argument("--disallow", nargs="+", help="Claude Code tools to turn off, e.g. WebSearch WebFetch")
    p.add_argument("--deadline", help="ISO time (UTC); then Claude is told to wrap up and finish")
    p.add_argument("--block-hosts", nargs="+", help="host names the sandbox can't resolve (via /etc/hosts)")
    p.add_argument("--max-checkpoints", type=int, help="limit for agentctl checkpoint (default: no limit)")
    p.add_argument("--checkpoint-path", default=".", help="what a checkpoint copies from the repo (default: all)")
    p.add_argument("--eval-image", help="JSON from evaluator/modal_run.py eval-image: scores each checkpoint")
    p.add_argument("--rate-cmd", help="run as root on each checkpoint inside the sandbox; its output goes back to "
                   "Claude. Placeholders {ckpt} {state} {ledger}. See evaluator/rate.py")
    p.add_argument("--open-ended", action="store_true",
                   help="agentctl done is always refused: the task runs until stopped or out of budget")
    p.add_argument("--final-week", action="store_true",
                   help="end the task (done) at the weekly pause point instead of sleeping until the weekly reset")
    p.add_argument("--lifetime", type=int, default=sbx.MAX_LIFETIME, help=argparse.SUPPRESS)
    p.add_argument("--fake-limit", help=argparse.SUPPRESS)  # testing, e.g. after=3,reset=180
    p.add_argument("--while-others-sleep", action="store_true", help=argparse.SUPPRESS)  # testing
    p = add("resume", cmd_resume, "continue a stopped or finished task, optionally with a new instruction")
    p.add_argument("--model", help="switch the task to this model (same conversation)")
    p.add_argument("--prompt-file")
    p.add_argument("--prompt")
    p.add_argument("--lifetime", type=int, default=sbx.MAX_LIFETIME, help=argparse.SUPPRESS)
    add("stop", cmd_stop, "stop cleanly")
    p = add("budget", cmd_budget, "show or change when to pause for your reserve", task=False)
    p.add_argument("--5h", dest="five_hour", type=float, help="pause at this %% of the 5-hour window")
    p.add_argument("--week", type=float, help="pause at this %% of the weekly limit")
    add("kill", cmd_kill, "testing: terminate the sandbox with no warning")
    p = add("status", cmd_status, "show tasks", task=False)
    p.add_argument("task", nargs="?")
    p = add("logs", cmd_logs, "show what Claude is doing")
    p.add_argument("-f", "--follow", action="store_true")
    p.add_argument("--all", action="store_true", help="all runs, not just the last")
    add("pull", cmd_pull, "copy the task's git repo into pulled/")
    p = add("lab", cmd_lab, "lab jobs and the Modal budget: show, or change the limits", task=False)
    p.add_argument("--cap", type=float, help="Modal budget in USD for lab jobs and AAR runs together")
    p.add_argument("--max-job", type=float, help="most a single job may reserve, USD")
    p.add_argument("--max-timeout", type=int, help="longest job, minutes")
    p.add_argument("--max-concurrent", type=int, help="jobs at once")
    p.add_argument("--log", metavar="JOB", help="show the end of a job's log")
    p.add_argument("--protect-until", metavar="ISO", help="keep credit for the sandbox until this time (UTC)")
    p.add_argument("--account-guard", type=float, metavar="USD",
                   help="refuse new jobs when the account's monthly cost would pass this (a past --protect-until makes it the only limit)")
    p.add_argument("--sandbox-rate", type=float, metavar="USD", help="USD per hour kept back for the sandbox until then")
    add("usage", cmd_usage, "live Claude plan usage and where it was read from", task=False)
    p = add("aar", cmd_aar, "AAR runs the optimizer started: list, show, fetch, or change the limits", task=False)
    p.add_argument("--log", metavar="RUN", help="show a file of a run (see --what)")
    p.add_argument("--what", default="log", choices=["log", "runner", "messages", "result", "task", "resources"])
    p.add_argument("--fetch", metavar="RUN", help="copy a run's folder into pulled/aar/RUN")
    p.add_argument("--max-concurrent", type=int, help="AAR runs at once")
    p.add_argument("--max-minutes", type=int, help="longest AAR run, minutes")
    a = ap.parse_args()
    try:
        a.fn(a)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
