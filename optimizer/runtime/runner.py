"""Main process of the sandbox. Starts or resumes Claude, watches it, records
what happened in /data/state/run.json, and exits. When it exits the sandbox ends.

Standard library only. Runs as root; Claude runs as the `agent` user.
"""
import glob
import json
import os
import pwd
import queue
import shlex
import urllib.error
import urllib.parse
import urllib.request
import re
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import uuid

import ledger
import limits

DATA = "/data"
WORK = f"{DATA}/work"
CLAUDE_DIR = f"{DATA}/claude"
STATE = f"{DATA}/state"
OUTBOX = f"{DATA}/outbox"
INBOX = f"{DATA}/inbox"
LOGS = f"{DATA}/logs"
BACKUPS = f"{DATA}/backups"
RUN_JSON = f"{STATE}/run.json"
USAGE_JSON = f"{STATE}/usage.json"  # the last usage report, for agentctl budget
NEXT = f"{STATE}/next.md"  # new instruction from ./opt resume --prompt
PIDFILE = "/run/runner.pid"
INSTALL_SOCK = "/run/install.sock"
CHECKPOINT_SOCK = "/run/checkpoint.sock"
CHECKPOINTS = f"{STATE}/checkpoints"          # root-owned copies of checkpointed files
CHECKPOINT_LOG = f"{STATE}/checkpoints.jsonl"  # one record per checkpoint, with the spend so far
JUDGE_LEDGER = f"{DATA}/ledger/judge-sessions.jsonl"  # written by the evaluator (APART_LEDGER)
RATING_LEDGER = f"{STATE}/rating-sessions.jsonl"      # judge sessions that rated checkpoints (rate_cmd)
RATE_TIMEOUT = 900
TURNS_AFTER_DEADLINE = 4  # turns Claude gets to wrap up after the budget deadline
EARLY_DONE_REFUSALS = 3   # agentctl done before the deadline is refused this often per task, then accepted
PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9.+-]+$")

AGENT = pwd.getpwnam("agent")
MAX_TURNS_WITHOUT_COMMIT = 5
MAX_ERRORS_IN_A_ROW = 3
BACKUP_EVERY = 3600
KEEP_BACKUPS = 3
SETUP_TIMEOUT = 900
# Leave on our own before Modal's lifetime cap, when the lifetime is long enough.
YIELD_BEFORE_END = 600

REST_MIN_HOURS, REST_MAX_HOURS = 0.5, 12  # same as runtime/agentctl
PAUSE_GRACE = 300  # time Claude gets to commit, send its summary and end its turn before a pause
RESERVE_OVERRIDE = "/run/reserve.json"  # written by ./opt budget into a running sandbox

# Relay for messages to Telegram. Kept from Claude's environment.
RELAY_URL = os.environ.pop("RELAY_URL", "")
RELAY_TOKEN = os.environ.pop("RELAY_TOKEN", "")
TASK_ID = os.environ.get("OPT_TASK", "?")
GRANTS_FILE = f"{AGENT.pw_dir}/.grants.env"
# Claude Code keeps its token out of the commands Claude runs. Tools that start their own Claude
# sessions on the plan (an evaluator running judges) read it from this file (local disk, mode 600).
TOKEN_FILE = f"{AGENT.pw_dir}/.claude_token"  # keys from ./opt grant (also in the environment at start)

LIFETIME = int(os.environ.get("OPT_LIFETIME", "86400"))
STARTED = time.time()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def read_json(path, default=None):
    try:
        with open(path) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    tmp = f"{path}.tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def granted():
    names = [n for n in os.environ.get("OPT_GRANT_NAMES", "").split(",") if n and n in os.environ]
    return {n: os.environ[n] for n in names}


def agent_env():
    return {
        **granted(),
        "HOME": AGENT.pw_dir,
        "USER": "agent",
        "LANG": "C.UTF-8",
        "PATH": f"{AGENT.pw_dir}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "CLAUDE_CONFIG_DIR": CLAUDE_DIR,
        "CLAUDE_CODE_OAUTH_TOKEN": os.environ["CLAUDE_CODE_OAUTH_TOKEN"],
        # tools the agent runs (e.g. an evaluator) can pause at the same points and record their spend
        "OPT_RESERVE": json.dumps(read_json(RESERVE_OVERRIDE) or json.loads(os.environ.get("OPT_RESERVE") or "null")
                                  or limits.DEFAULT_RESERVE),
        "OPT_LEDGER": JUDGE_LEDGER,
        "CLAUDE_TOKEN_FILE": TOKEN_FILE,
        "DISABLE_AUTOUPDATER": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }


def as_agent(cmd, **kw):
    """Run a command as the agent user in the working directory."""
    kw.setdefault("cwd", WORK)
    kw.setdefault("env", agent_env())
    return subprocess.run(
        cmd, user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], text=True,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw,
    )


def git(*args, **kw):
    return as_agent(["git", *args], **kw)


# ---------------------------------------------------------------- preparation

def prepare_dirs():
    for d in (WORK, CLAUDE_DIR, STATE, OUTBOX, INBOX, LOGS, BACKUPS, os.path.dirname(JUDGE_LEDGER)):
        os.makedirs(d, exist_ok=True)
    for d in (WORK, CLAUDE_DIR, OUTBOX, BACKUPS, os.path.dirname(JUDGE_LEDGER)):
        if os.stat(d).st_uid != AGENT.pw_uid:
            os.chown(d, AGENT.pw_uid, AGENT.pw_gid)
    settings = f"{CLAUDE_DIR}/settings.json"
    if not os.path.exists(settings):
        # Default is to delete conversations after 30 days.
        write_json(settings, {"cleanupPeriodDays": 3650, "autoContinueAtUsageLimit": False})
        os.chown(settings, AGENT.pw_uid, AGENT.pw_gid)


def prepare_git():
    """Create the repo, or repair it after a hard kill. Returns a note or None."""
    git("config", "--global", "user.name", "agent")
    git("config", "--global", "user.email", "agent@sandbox.invalid")
    git("config", "--global", "init.defaultBranch", "main")
    if not os.path.isdir(f"{WORK}/.git"):
        # Files from ./opt start --seed arrive owned by root.
        for root, dirs, files in os.walk(WORK):
            for n in [root] + [os.path.join(root, x) for x in dirs + files]:
                os.lchown(n, AGENT.pw_uid, AGENT.pw_gid)
        for rel, mode in (read_json(f"{STATE}/seed_modes.json") or {}).items():
            path = os.path.realpath(os.path.join(WORK, rel))
            if path.startswith(WORK + "/") and os.path.isfile(path):
                os.chmod(path, mode)
        git("init", "-q")
        with open(f"{WORK}/PROGRESS.md", "a"), open(f"{WORK}/setup.sh", "a"):
            pass
        if os.path.getsize(f"{WORK}/PROGRESS.md") == 0:
            with open(f"{WORK}/PROGRESS.md", "w") as f:
                f.write("# Progress\n")
        if os.path.getsize(f"{WORK}/setup.sh") == 0:
            with open(f"{WORK}/setup.sh", "w") as f:
                f.write("#!/usr/bin/env bash\n# Run on every sandbox start. Put installs here.\nset -e\n")
        for n in ("PROGRESS.md", "setup.sh"):
            os.chown(f"{WORK}/{n}", AGENT.pw_uid, AGENT.pw_gid)
        git("add", "-A")
        git("commit", "-qm", "Start of task")
        return None
    # No git process can be running yet, so every lock is left over.
    for lock in glob.glob(f"{WORK}/.git/**/*.lock", recursive=True):
        log("removing stale lock", lock)
        os.remove(lock)
    if git("fsck", "--connectivity-only").returncode == 0:
        return None
    bundles = sorted(glob.glob(f"{BACKUPS}/*.bundle"))
    for bundle in reversed(bundles):
        fresh = "/tmp/restored"
        shutil.rmtree(fresh, ignore_errors=True)
        if as_agent(["git", "clone", "-q", bundle, fresh], cwd="/tmp").returncode == 0:
            shutil.move(f"{WORK}/.git", f"{BACKUPS}/broken-git-{int(time.time())}")
            shutil.move(f"{fresh}/.git", f"{WORK}/.git")
            return (f"The git history was damaged and restored from backup {os.path.basename(bundle)}. "
                    "Files in the working directory were left as they were. Check git status.")
    return "git fsck reports damage and there is no usable backup. Inspect the repo before continuing."


def prepare_transcript(session_id):
    """Path of the saved conversation, with a half-written last line removed."""
    found = glob.glob(f"{CLAUDE_DIR}/projects/*/{session_id}.jsonl")
    if not found:
        return None
    path = found[0]
    with open(path, "rb") as f:
        raw = f.read()
    good = len(raw)
    if raw and not raw.endswith(b"\n"):
        last = raw.rsplit(b"\n", 1)[-1]
        try:
            json.loads(last)
            with open(path, "ab") as f:
                f.write(b"\n")
        except ValueError:
            good = len(raw) - len(last)
            log("cutting a half-written line off the conversation file")
            with open(path, "r+b") as f:
                f.truncate(good)
    return path if good else None


def run_setup(run_no):
    """Reinstall what the agent recorded. Returns a note if it failed."""
    if not os.path.exists(f"{WORK}/setup.sh"):
        return None
    out = f"{LOGS}/setup-{run_no:04d}.log"
    try:
        p = as_agent(["bash", "setup.sh"], timeout=SETUP_TIMEOUT)
        text, rc = p.stdout, p.returncode
    except subprocess.TimeoutExpired as e:
        text, rc = (e.stdout or ""), "timeout"
        text = text.decode(errors="replace") if isinstance(text, bytes) else text
    with open(out, "w") as f:
        f.write(text)
    log("setup.sh finished:", rc)
    if rc != 0:
        return f"setup.sh failed on this start ({rc}). End of its output:\n{text[-1500:]}"
    return None


def write_token_file():
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.environ["CLAUDE_CODE_OAUTH_TOKEN"])
    os.chown(TOKEN_FILE, AGENT.pw_uid, AGENT.pw_gid)


def write_grants_file():
    """./opt grant can also rewrite this file in a running sandbox."""
    if not os.path.exists(GRANTS_FILE) or granted():
        with open(GRANTS_FILE, "w") as f:
            f.write("".join(f"export {k}={shlex.quote(v)}\n" for k, v in granted().items()))
        os.chown(GRANTS_FILE, AGENT.pw_uid, AGENT.pw_gid)
        os.chmod(GRANTS_FILE, 0o600)


# ------------------------------------------------------------------ messages

def relay(m):
    """Send one outgoing message through the web endpoint. True when done."""
    if not RELAY_URL or not RELAY_TOKEN:
        return False
    req = urllib.request.Request(
        RELAY_URL, data=json.dumps({"task": TASK_ID, **m}).encode(),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {RELAY_TOKEN}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except Exception as e:
        log("message not sent yet:", str(e)[:200])
        return False


def send_outbox(deadline=None):
    """Send say/ask/notice files in the outbox, oldest first. "done" is the runner's."""
    for path in sorted(glob.glob(f"{OUTBOX}/*.json")):
        if deadline and time.time() > deadline:
            return
        m = read_json(path)
        if not m or m.get("kind") in ("done", "wait", "rest"):
            continue
        if not relay(m):
            return  # try again later, keep the order
        with open(f"{LOGS}/messages.jsonl", "a") as f:
            f.write(json.dumps({**m, "direction": "out", "sent_at": time.time()}) + "\n")
        try:
            os.remove(path)
        except FileNotFoundError:
            pass  # the other sender got it first; the relay drops duplicates


def outbox_loop():
    while True:
        send_outbox()
        time.sleep(3)


def notify(text, kind="notice"):
    """A message from the runner itself, e.g. paused or finished."""
    msg_id = f"{time.time_ns()}-runner"
    write_json(f"{OUTBOX}/{msg_id}.json", {"id": msg_id, "kind": kind, "text": text, "at": time.time()})


def inbox_loop(events):
    """Messages from you, written into /data/inbox by the web endpoint or at start."""
    os.makedirs(f"{INBOX}/done", exist_ok=True)
    seen = set()
    while True:
        for path in sorted(glob.glob(f"{INBOX}/*.json")):
            if path in seen:
                continue
            m = read_json(path)
            if m:
                # The main loop files it under done/ once Claude has it, so that one arriving while the
                # sandbox shuts down is handed over at the next start.
                seen.add(path)
                events.put((None, {"type": "inbox", "path": path, **m}))
                with open(f"{LOGS}/messages.jsonl", "a") as f:
                    f.write(json.dumps({**m, "direction": "in", "received_at": time.time()}) + "\n")
        time.sleep(2)


# ------------------------------------------------------------ package installs
# Modal sandboxes forbid sudo, so `agentctl install` asks us. Only apt packages
# by name, nothing else runs as root.

def apt_install(packages):
    if not packages or not all(PACKAGE_RE.match(p) for p in packages):
        return 2, "Only plain Debian package names are accepted.\n"
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive", "LANG": "C.UTF-8"}
    text = ""
    for cmd in (["apt-get", "update", "-qq"],
                ["apt-get", "install", "-y", "-qq", "--no-install-recommends", "--", *packages]):
        try:
            p = subprocess.run(cmd, env=env, text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=800)
        except subprocess.TimeoutExpired:
            return 1, text + "Timed out.\n"
        text += p.stdout
        if p.returncode:
            return p.returncode, text
    return 0, f"Installed: {' '.join(packages)}\n"


def serve_installs():
    if os.path.exists(INSTALL_SOCK):
        os.remove(INSTALL_SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(INSTALL_SOCK)
    os.chmod(INSTALL_SOCK, 0o666)
    srv.listen(4)
    while True:  # one at a time: apt holds a lock anyway
        conn, _ = srv.accept()
        with conn:
            try:
                conn.settimeout(10)
                req = json.loads(conn.makefile("r").readline())
                rc, text = apt_install([str(p) for p in req["packages"]][:100])
                conn.settimeout(30)
                conn.sendall((json.dumps({"rc": rc, "text": text[-4000:]}) + "\n").encode())
            except (OSError, ValueError, KeyError, TypeError) as e:
                log("bad install request:", e)


# ------------------------------------------------------------------ the lab
# agentctl lab ... -> /run/lab.sock -> here (root) -> the web endpoint on Modal, with the relay token.
# Claude never holds Modal credentials; the endpoint enforces the lab budget (control/lab.py).

LAB_SOCK = "/run/lab.sock"
LAB_URL = RELAY_URL[: -len("/out")] + "/lab/" + TASK_ID if RELAY_URL.endswith("/out") else ""
LAB_RUNNING = set()   # lab jobs and AAR runs of this task still running, as last seen (see the stall guard)
AAR_URL = RELAY_URL[: -len("/out")] + "/aar/" + TASK_ID if RELAY_URL.endswith("/out") else ""
AAR_RUNNING = set()


def lab_http(method, path, params=None, body=None, timeout=120, base=None, ctype="application/octet-stream"):
    """(status, headers, bytes) from the lab (or AAR) endpoint."""
    url = f"{base or LAB_URL}/{path}" + ("?" + urllib.parse.urlencode(params) if params else "")
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Authorization": f"Bearer {RELAY_TOKEN}", "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers or {}), e.read()


def lab_json(method, path, params=None, body=None, timeout=120, base=None, ctype="application/octet-stream"):
    code, _, data = lab_http(method, path, params, body, timeout, base, ctype)
    try:
        out = json.loads(data)
    except ValueError:
        return {"ok": False, "text": f"Lab endpoint error {code}: {data[:300]!r}"}
    if code != 200:
        return {"ok": False, "text": f"Lab endpoint error {code}: {out.get('detail') or out}"}
    if "running" in out:
        target = AAR_RUNNING if base == AAR_URL and base else LAB_RUNNING
        target.clear()
        target.update(out["running"])
    return out


def inside_work(path):
    """The real path of PATH (relative to the working directory) if it is inside it, else None."""
    root = os.path.realpath(WORK)  # /data is a symlink to the volume's mount point
    real = os.path.realpath(os.path.join(root, path))
    return real if real == root or real.startswith(root + "/") else None


def pack(src):
    """tar.gz of a directory inside the working directory, packed as the agent (so it holds only what the
    agent itself can read). (bytes, None) or (None, error)."""
    tar = subprocess.run(["tar", "-czf", "-", "--exclude=.git", "--exclude=__pycache__", "-C", src, "."],
                         user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], capture_output=True)
    if tar.returncode:
        return None, "Could not pack the directory: " + tar.stderr.decode(errors="replace")[-500:]
    return tar.stdout, None


def unpack_into(data, rel_dest):
    dest = inside_work(rel_dest)
    if not dest or dest == os.path.realpath(WORK):
        return 2, "The destination must be a folder inside the working directory.\n"
    as_agent(["mkdir", "-p", dest])
    x = subprocess.run(["tar", "-xzf", "-", "--no-same-owner", "--no-same-permissions", "-C", dest],
                       input=data, user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], capture_output=True)
    if x.returncode:
        return 1, "Could not unpack: " + x.stderr.decode(errors="replace")[-500:] + "\n"
    return 0, os.path.relpath(dest, os.path.realpath(WORK))


def read_inside(rel):
    path = inside_work(rel)
    if not path or not os.path.isfile(path):
        return None
    with open(path, errors="replace") as f:
        return f.read()


def aar_request(req):
    """One agentctl aar request. Returns (rc, text)."""
    if not AAR_URL or not RELAY_TOKEN:
        return 1, "AAR runs are not available: the relay is not set up (./opt telegram).\n"
    op, rid = req.get("op"), str(req.get("id") or "")
    if op == "start":
        src = inside_work(str(req.get("dir") or "aar"))
        if not src or not os.path.isdir(src):
            return 2, "The AAR directory must exist inside the working directory.\n"
        task = read_inside(str(req.get("task_file") or ""))
        if task is None:
            return 2, "The task file must exist inside the working directory.\n"
        resources = read_inside(str(req.get("resources_file") or "")) if req.get("resources_file") else ""
        if resources is None:
            return 2, "The resources file must exist inside the working directory.\n"
        data, err = pack(src)
        if err:
            return 1, err + "\n"
        import base64
        body = {"tar_b64": base64.b64encode(data).decode(), "task": task, "resources": resources,
                "minutes": req.get("minutes", 60), "model": req.get("model", ""), "label": req.get("label", ""),
                "max_usage_points": req.get("max_usage"), "cpu": req.get("cpu"), "memory": req.get("memory"),
                "grants": req.get("grants") or []}
        out = lab_json("POST", "start", body=json.dumps(body).encode(), timeout=300, base=AAR_URL,
                       ctype="application/json")
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "status":
        out = lab_json("GET", "status", {"run_id": rid} if rid else None, base=AAR_URL)
        return (0 if out.get("ok") else 1), out["text"] + "\n" + (f"STATUS={out['status']}\n" if out.get("status") else "")
    if op == "tail":
        out = lab_json("GET", "tail", {"run_id": rid, "what": req.get("what", "log"),
                                       "nbytes": int(req.get("nbytes", 4000))}, base=AAR_URL)
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "send":
        out = lab_json("POST", "send", body=json.dumps({"run_id": rid, "text": str(req.get("text", ""))}).encode(),
                       base=AAR_URL, ctype="application/json")
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "stop":
        out = lab_json("POST", "stop", {"run_id": rid, "why": str(req.get("why", ""))[:300],
                                        "hard": "true" if req.get("hard") else "false"}, base=AAR_URL)
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "fetch":
        code, headers, data = lab_http("GET", "fetch", {"run_id": rid}, timeout=600, base=AAR_URL)
        if code != 200:
            return 1, f"Fetch failed ({code}): {data[:300].decode(errors='replace')}\n"
        rc, where = unpack_into(data, str(req.get("dest") or f"aar_runs/{rid}"))
        if rc:
            return rc, where
        return 0, f"Fetched into {where}/ ({headers.get('X-Lab-Note') or headers.get('x-lab-note', '')}).\n"
    return 2, f"Unknown aar operation {op!r}.\n"


def lab_request(req):
    """One agentctl lab (or aar) request. Returns (rc, text)."""
    if req.get("svc") == "aar":
        return aar_request(req)
    if not LAB_URL or not RELAY_TOKEN:
        return 1, "The lab is not available: the relay is not set up (./opt telegram).\n"
    op = req.get("op")
    jid = str(req.get("id") or "")
    if op == "submit":
        src = inside_work(str(req.get("dir") or "."))
        if not src or not os.path.isdir(src):
            return 2, "The directory must exist inside the working directory.\n"
        # packed as the agent, so the archive holds only what the agent itself can read
        tar = subprocess.run(["tar", "-czf", "-", "--exclude=.git", "--exclude=__pycache__", "-C", src, "."],
                             user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], capture_output=True)
        if tar.returncode:
            return 1, "Could not pack the directory: " + tar.stderr.decode(errors="replace")[-500:] + "\n"
        out = lab_json("POST", "submit", {"kind": req.get("kind", "L4"), "timeout_s": int(req.get("timeout_s", 1800)),
                                          "cmd": str(req.get("cmd", "")), "label": str(req.get("label", ""))},
                       body=tar.stdout, timeout=300)
        if out.get("ok") and out.get("job_id"):
            LAB_RUNNING.add(out["job_id"])
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "status":
        out = lab_json("GET", "status", {"job_id": jid} if jid else None)
        return (0 if out.get("ok") else 1), out["text"] + "\n" + (f"STATUS={out['status']}\n" if out.get("status") else "")
    if op == "log":
        out = lab_json("GET", "log", {"job_id": jid, "nbytes": int(req.get("nbytes", 4000))})
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "cancel":
        out = lab_json("POST", "cancel", {"job_id": jid})
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "budget":
        out = lab_json("GET", "budget")
        return (0 if out.get("ok") else 1), out["text"] + "\n"
    if op == "fetch":
        dest = inside_work(str(req.get("dest") or f"lab_results/{jid}"))
        if not dest or dest == os.path.realpath(WORK):
            return 2, "The destination must be a folder inside the working directory.\n"
        code, headers, data = lab_http("GET", "fetch", {"job_id": jid}, timeout=600)
        if code != 200:
            return 1, f"Fetch failed ({code}): {data[:300].decode(errors='replace')}\n"
        as_agent(["mkdir", "-p", dest])
        x = subprocess.run(["tar", "-xzf", "-", "--no-same-owner", "--no-same-permissions", "-C", dest],
                           input=data, user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], capture_output=True)
        if x.returncode:
            return 1, "Could not unpack: " + x.stderr.decode(errors="replace")[-500:] + "\n"
        rel = os.path.relpath(dest, os.path.realpath(WORK))
        return 0, f"Fetched into {rel}/ ({headers.get('X-Lab-Note') or headers.get('x-lab-note', '')}).\n"
    return 2, f"Unknown lab operation {op!r}.\n"


def serve_lab():
    if os.path.exists(LAB_SOCK):
        os.remove(LAB_SOCK)
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(LAB_SOCK)
    os.chmod(LAB_SOCK, 0o666)
    srv.listen(8)

    def handle(conn):
        with conn:
            try:
                conn.settimeout(10)
                req = json.loads(conn.makefile("r").readline())
                try:
                    rc, text = lab_request(req)
                except Exception as e:  # never take the runner down
                    log("lab request failed:", e)
                    rc, text = 1, f"Lab request failed: {e}\n"
                conn.settimeout(30)
                conn.sendall((json.dumps({"rc": rc, "text": text}) + "\n").encode())
            except (OSError, ValueError, KeyError, TypeError) as e:
                log("bad lab request:", e)

    while True:
        conn, _ = srv.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


def block_hosts(hosts):
    """Point these host names nowhere, for tasks that must not reach certain sites."""
    if not hosts:
        return
    try:
        with open("/etc/hosts", "a") as f:
            f.write("".join(f"0.0.0.0 {h}\n:: {h}\n" for h in hosts))
    except OSError as e:
        log("could not write /etc/hosts:", e)


def openrouter_usage():
    """Dollars spent so far on the granted OpenRouter key, or None."""
    key = granted().get("OPENROUTER_API_KEY")
    try:
        with open(GRANTS_FILE) as f:  # a key granted while the sandbox runs is only in this file
            m = re.search(r"^export OPENROUTER_API_KEY=(.+)$", f.read(), re.M)
            key = shlex.split(m.group(1))[0] if m else key
    except OSError:
        pass
    if not key:
        return None
    req = urllib.request.Request("https://openrouter.ai/api/v1/key", headers={"Authorization": f"Bearer {key}"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return (json.load(r).get("data") or {}).get("usage")
    except Exception as e:
        log("openrouter usage not read:", str(e)[:200])
        return None


def rate(cmd, dest):
    """Run the task's rating command on a checkpoint. Returns (feedback text, rating dict or None)."""
    argv = [x.format(ckpt=dest, state=STATE, ledger=RATING_LEDGER) for x in shlex.split(cmd)]
    env = {**os.environ, "PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/root"}
    try:
        p = subprocess.run(argv, cwd="/opt/apart", env=env, capture_output=True, text=True, timeout=RATE_TIMEOUT)
        text = p.stdout.strip() or f"Rating failed: {p.stderr[-800:]}"
    except subprocess.TimeoutExpired:
        text = f"Rating timed out after {RATE_TIMEOUT}s."
    with open(f"{dest}/feedback.txt", "w") as f:
        f.write(text + "\n")
    return text, read_json(f"{dest}/rating.json")


def archive(path, dest):
    """Copy PATH as of the last commit into DEST (root-owned)."""
    os.makedirs(dest)
    tar = subprocess.run(["git", "archive", "--format=tar", "HEAD", "--", path], cwd=WORK, env=agent_env(),
                         user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[], capture_output=True)
    if tar.returncode:
        raise RuntimeError(tar.stderr.decode(errors="replace")[-500:])
    subprocess.run(["tar", "-x", "--no-same-owner", "-C", dest], input=tar.stdout, check=True)


# ------------------------------------------------------------------- the run

def rest_until(m, now):
    """When a rest asked for with agentctl rest ends. Bounded again here: the message file is the agent's."""
    try:
        hours = float(m.get("hours"))
    except (TypeError, ValueError):
        hours = 1.0
    return now + min(max(hours, REST_MIN_HOURS), REST_MAX_HOURS) * 3600


class Runner:
    def __init__(self):
        self.task = read_json(f"{STATE}/task.json")
        if not self.task:
            sys.exit("no /data/state/task.json")
        self.run = read_json(RUN_JSON) or {
            "session_id": str(uuid.uuid4()), "runs": 0, "sandboxes": [], "lost_context": 0,
            "turns_without_commit": 0,
        }
        self.prev_status = self.run.get("status")
        self.prev_reason = self.run.get("reason")
        self.run["runs"] += 1
        self.run["sandboxes"] = (self.run["sandboxes"] + [os.environ.get("MODAL_SANDBOX_ID", "?")])[-50:]
        self.no = self.run["runs"]
        self.proc = None
        self.events = queue.Queue()
        self.stop_reason = None
        self.errors = 0
        self.background = set()
        self.limit = None      # set when we must stop: limited or paused
        self.limit_deadline = None
        self.assistant_events = 0
        self.result_seen = False
        self.resumed = False
        self.rest_until = None
        self.last_backup = time.time()
        self.checkpoint_lock = threading.Lock()

    def save(self, status, reason=None, **extra):
        if status not in ("paused", "limited", "resting"):
            self.run.pop("resume_at", None)
        # time per sandbox, for the compute cost (a hard kill loses at most the time since the last save)
        self.run.setdefault("sandbox_seconds", {})[self.sandbox_key()] = round(time.time() - STARTED)
        self.run.update(status=status, reason=reason, updated_at=time.time(), **extra)
        write_json(RUN_JSON, self.run)

    def sandbox_key(self):
        return os.environ.get("MODAL_SANDBOX_ID") or f"run-{self.no}"

    def new_session(self):
        self.run["old_sessions"] = self.run.get("old_sessions", []) + [self.run["session_id"]]
        self.run["session_id"] = str(uuid.uuid4())

    # -- prompts

    def task_prompt(self):
        with open(f"{STATE}/task.md") as f:
            return f.read()

    def resume_prompt(self, notes):
        why = {
            "running": "the sandbox was killed without warning",
            "stopped": "you were stopped on purpose",
            "yielded": "the sandbox reached its maximum lifetime",
            "paused": "paused to keep a usage reserve; usage is available again",
            "limited": "the plan's usage limit was reached; it has reset",
            "resting": f"you rested with agentctl rest: {self.prev_reason}",
        }.get(self.prev_status, self.prev_reason or self.prev_status or "unknown")
        now = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime())
        if self.prev_status == "waiting":
            return "\n\n".join([
                f"You were waiting for the user's answer ({self.prev_reason}). New sandbox, time now: {now}. "
                "The user has written on Telegram; their message follows right after this one.", *notes])
        if self.prev_status == "done" and self.task.get("deadline") and not self.deadline_passed():
            when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.task["deadline"]))
            return "\n\n".join([
                f"You had reported this task as done, and it was started again: it runs until {when}, and "
                f"there is usage budget left. New sandbox, time now: {now}. Check git status, git log and "
                "PROGRESS.md, then carry on with the most promising open idea or a new one.", *notes])
        if self.prev_status == "done":
            return "\n\n".join([
                f"You had reported this task as done, and it was started again. New sandbox, time now: {now}. "
                "Check whether anything in the task is unfinished or any idea is still open, and work on that. "
                "If there is nothing left, run agentctl done again.", *notes])
        lines = [
            f"You were interrupted ({why}) and are now in a new sandbox. Time now: {now}.",
            "Check git status, git log and PROGRESS.md, then continue the task from where you were. "
            "Don't start over. Your last step may be half finished or already finished, so check "
            "before repeating it.",
        ]
        return "\n\n".join(lines + notes)

    def followup_prompt(self, notes):
        with open(NEXT) as f:
            return "\n\n".join(["You are in a new sandbox. New instruction:", f.read(), *notes])

    def handoff_prompt(self, notes):
        return "\n\n".join([
            "An earlier session worked on this task but its conversation could not be restored. "
            "Its files are in the working directory. Read PROGRESS.md and git log first and continue "
            "from there. Don't start over. The task was:",
            self.task_prompt(), *notes,
        ])

    # -- claude process

    def start_claude(self, resume):
        cmd = [
            "claude", "-p", "--verbose",
            "--input-format", "stream-json", "--output-format", "stream-json",
            "--dangerously-skip-permissions",
            "--disallowedTools", "AskUserQuestion", "EnterPlanMode", "ExitPlanMode", *self.task.get("disallow", []),
            "--append-system-prompt-file", "/opt/runtime/SYSTEM.md",
        ]
        if self.task.get("model"):
            cmd += ["--model", self.task["model"]]
        cmd += ["--resume" if resume else "--session-id", self.run["session_id"]]
        self.resumed = resume
        self.result_seen = False
        err = open(f"{LOGS}/stderr-{self.no:04d}.log", "ab")
        self.proc = subprocess.Popen(
            cmd, cwd=WORK, env=agent_env(), user=AGENT.pw_uid, group=AGENT.pw_gid, extra_groups=[],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, bufsize=1,
            start_new_session=True,
        )
        threading.Thread(target=self.reader, args=(self.proc,), daemon=True).start()

    def reader(self, proc):
        with open(f"{LOGS}/run-{self.no:04d}.jsonl", "a", buffering=1) as out:
            for line in proc.stdout:
                out.write(line if line.endswith("\n") else line + "\n")
                try:
                    self.events.put((proc, json.loads(line)))
                except ValueError:
                    log("unreadable line from claude, skipped:", line[:200])
        self.events.put((proc, None))  # end of stream

    def send(self, text):
        msg = {"type": "user", "message": {"role": "user", "content": text}, "parent_tool_use_id": None}
        try:
            self.proc.stdin.write(json.dumps(msg) + "\n")
            self.proc.stdin.flush()
            with open(f"{LOGS}/run-{self.no:04d}.jsonl", "a") as f:
                f.write(json.dumps({"type": "runner_sent", "text": text, "at": time.time()}) + "\n")
        except (BrokenPipeError, OSError):
            log("claude is gone, message not sent")

    def kill_claude(self, grace=20):
        if not self.proc or self.proc.poll() is not None:
            return
        for sig, wait in ((signal.SIGTERM, grace), (signal.SIGKILL, 5)):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                self.proc.wait(wait)
                return
            except subprocess.TimeoutExpired:
                pass

    # -- checks

    def head(self):
        p = git("rev-parse", "HEAD")
        return p.stdout.strip() if p.returncode == 0 else None

    def signal(self):
        """("done" | "wait" | "rest", text) if Claude ran agentctl done, wait or rest. Sets self.rest_until."""
        for path in sorted(glob.glob(f"{OUTBOX}/*.json")):
            m = read_json(path)
            if m and m.get("kind") in ("done", "wait", "rest"):
                os.remove(path)
                if m["kind"] == "rest":
                    self.rest_until = rest_until(m, time.time())
                return m["kind"], m["text"]
        return None

    def done_summary(self):
        return self.signal()

    # -- checkpoints (agentctl checkpoint): a frozen copy plus what was spent to get there

    def checkpoint(self, note):
        with self.checkpoint_lock:
            records = ledger.read_records(CHECKPOINT_LOG)
            cap = self.task.get("max_checkpoints")
            if cap is not None and len(records) >= cap:
                return 1, f"Not recorded: all {cap} checkpoints are used.\n"
            path = self.task.get("checkpoint_path") or "."
            if git("status", "--porcelain", "--", path).stdout.strip():
                return 1, f"Not recorded: {path} has uncommitted changes. Commit first; a checkpoint is a commit.\n"
            head, name = self.head(), ledger.next_checkpoint(records)
            archive(path, f"{CHECKPOINTS}/{name}")
            git("tag", "-f", name, head)
            secs = {**self.run.get("sandbox_seconds", {}), self.sandbox_key(): round(time.time() - STARTED)}
            feedback, rating = None, None
            if self.task.get("rate_cmd"):
                feedback, rating = rate(self.task["rate_cmd"], f"{CHECKPOINTS}/{name}")
            rec = {"name": name, "commit": head, "note": note[:2000], "at": time.time(), "path": path,
                   "run": self.no, "sandbox_seconds": sum(secs.values()),
                   "rate_limit": self.run.get("rate_limit"), "openrouter_usage_usd": openrouter_usage(),
                   **ledger.spend(CLAUDE_DIR, JUDGE_LEDGER, RATING_LEDGER if rating is not None else None)}
            if rating is not None:
                rec["rating"] = {k: rating.get(k) for k in ("mean", "overall_each", "samples", "cost_usd", "title",
                                                            "report_words")}
            with open(CHECKPOINT_LOG, "a") as f:
                f.write(json.dumps(rec) + "\n")
                f.flush()
                os.fsync(f.fileno())
            subprocess.run(["sync", CHECKPOINTS, CHECKPOINT_LOG])  # commit to the volume: the tick reads it
            log("checkpoint", name, head)
            left = "" if cap is None else f" {cap - len(records) - 1} left."
            if feedback is None:
                notify(f"📌 Checkpoint {name} ({head[:8]}): {note[:500]}")
                return 0, (f"Checkpoint {name} recorded at commit {head[:8]}.{left} It is scored outside this "
                           "sandbox on data you don't have; you won't see the result. Carry on.\n")
            score = (rating or {}).get("mean", {}).get("overall")
            earlier = ", ".join(f"{r['name']} {r.get('rating', {}).get('mean', {}).get('overall')}"
                                for r in records if r.get("rating"))
            notify(f"📌 Checkpoint {name} ({head[:8]}), judge overall {score}: {note[:400]}")
            return 0, (f"Checkpoint {name} recorded at commit {head[:8]}.{left}\n"
                       + (f"Earlier checkpoints (overall): {earlier}\n" if earlier else "")
                       + f"\n{feedback}\n\n(Saved in {CHECKPOINTS}/{name}/feedback.txt and rating.json.)\n")

    def serve_checkpoints(self):
        if os.path.exists(CHECKPOINT_SOCK):
            os.remove(CHECKPOINT_SOCK)
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(CHECKPOINT_SOCK)
        os.chmod(CHECKPOINT_SOCK, 0o666)
        srv.listen(4)
        while True:
            conn, _ = srv.accept()
            with conn:
                try:
                    conn.settimeout(10)
                    req = json.loads(conn.makefile("r").readline())
                    try:
                        rc, text = self.checkpoint(str(req["note"]))
                    except Exception as e:  # never take the runner down
                        log("checkpoint failed:", e)
                        rc, text = 1, f"Checkpoint failed: {e}\n"
                    conn.settimeout(30)
                    conn.sendall((json.dumps({"rc": rc, "text": text}) + "\n").encode())
                except (OSError, ValueError, KeyError, TypeError) as e:
                    log("bad checkpoint request:", e)

    def deadline_passed(self):
        d = self.task.get("deadline")
        return bool(d) and time.time() > d

    def weekly_left(self):
        """Share of the weekly budget left before the task's weekly pause point, or None if unknown."""
        w = ((self.run.get("rate_limit") or {}).get("unifiedWindows") or {}).get("seven_day") or {}
        if w.get("utilization") is None:
            return None
        return self.reserve().get("seven_day", 1) - limits.share(w["utilization"])

    def refuse_early_done(self):
        """True if agentctl done came too early and is sent back (a few times per task).

        Too early: before the task's deadline, or (final_week tasks) with weekly budget left.
        Accepted once all checkpoints are used, or after EARLY_DONE_REFUSALS refusals (a real blocker)."""
        if self.task.get("open_ended"):
            log("agentctl done in an open-ended task: refused")
            self.send("Not accepted: this task is open-ended and has no finish line. It runs until the resources "
                      "run out; you are paused and resumed automatically around the usage windows. Run agentctl "
                      "budget, pick the most valuable next step, and carry on.")
            return True
        d, cap = self.task.get("deadline"), self.task.get("max_checkpoints")
        refused = self.run.get("early_done_refused", 0)
        left = self.weekly_left() if self.task.get("final_week") else None
        budget_left = left is not None and left > 0.03
        if refused >= EARLY_DONE_REFUSALS or not ((d and not self.deadline_passed()) or budget_left):
            return False
        if cap and len(ledger.read_records(CHECKPOINT_LOG)) >= cap:
            return False
        self.run["early_done_refused"] = refused + 1
        self.save("running")
        log("agentctl done too early: refused", refused + 1)
        why = []
        if d and not self.deadline_passed():
            why.append(f"this task runs until {time.strftime('%Y-%m-%d %H:%M UTC', time.gmtime(d))}")
        if budget_left:
            why.append(f"about {left:.0%} of the weekly usage budget is left (that is several more hours of work)")
        self.send(f"Not accepted: {' and '.join(why)}. Usage is managed for you: you are paused automatically at "
                  "the pause points and resumed after each reset, and the run ends by itself when the weekly "
                  "budget is used up, so spending the budget is expected, not a risk. Unused budget is wasted. "
                  "No clear result yet is a reason to try the next idea, not to stop; a finished report can "
                  "still get stronger evidence, more baselines, more seeds, ablations or a sharper analysis. "
                  "Run agentctl budget, pick the most valuable next step, and carry on. Run agentctl done early "
                  "only for a real blocker that no further work can get around, and explain it in PROGRESS.md "
                  "first.")
        return True

    def wrapup_prompt(self):
        when = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(self.task["deadline"]))
        return (f"The budget for this task ended at {when}. Don't start anything new. If the task allows a final "
                "checkpoint and you have an unrecorded improvement, commit it and record it now. Then bring "
                "PROGRESS.md up to date as a final summary, commit, and run agentctl done.")

    def backup(self):
        path = f"{BACKUPS}/{int(time.time())}.bundle"
        if git("bundle", "create", "-q", path, "--all").returncode == 0:
            for old in sorted(glob.glob(f"{BACKUPS}/*.bundle"))[:-KEEP_BACKUPS]:
                os.remove(old)
        self.last_backup = time.time()

    # -- main

    def main(self):
        with open(PIDFILE, "w") as f:
            f.write(str(os.getpid()))
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop_reason", ("stopped", "stopped by you")))
        self.save("running", sandbox_started_at=STARTED)
        threading.Thread(target=serve_installs, daemon=True).start()
        threading.Thread(target=self.serve_checkpoints, daemon=True).start()
        threading.Thread(target=serve_lab, daemon=True).start()
        block_hosts(self.task.get("block_hosts"))
        write_grants_file()
        write_token_file()

        notes = [n for n in (prepare_git(), run_setup(self.no)) if n]
        for lock in glob.glob(f"{WORK}/.git/*.lock"):
            os.remove(lock)
        # A leftover "done" from an earlier run must not end this one.
        self.done_summary()

        if prepare_transcript(self.run["session_id"]):
            self.start_claude(resume=True)
            self.send(self.followup_prompt(notes) if os.path.exists(NEXT) else self.resume_prompt(notes))
        else:
            untouched = (not git("log", "--skip=1", "-1", "--format=%h").stdout.strip()
                         and not git("status", "--porcelain").stdout.strip())
            if self.no > 1:
                self.new_session()
            if self.no > 1 and not untouched:
                self.run["lost_context"] += 1
                log("no usable conversation, handing over through PROGRESS.md")
            self.save("running")
            self.start_claude(resume=False)
            self.send(self.task_prompt() if self.no == 1 or untouched else self.handoff_prompt(notes))
        log("claude started, session", self.run["session_id"], "resume:", self.resumed)
        threading.Thread(target=outbox_loop, daemon=True).start()
        threading.Thread(target=inbox_loop, args=(self.events,), daemon=True).start()
        if self.prev_status in ("paused", "limited"):
            notify("▶️ Usage is available again, continuing.")
        elif self.no == 1:
            notify("🚀 Started.")

        last_head = self.head()
        nudge_at = None
        while True:
            if self.stop_reason:
                return self.finish(*self.stop_reason)
            if LIFETIME > 3 * YIELD_BEFORE_END and time.time() - STARTED > LIFETIME - YIELD_BEFORE_END:
                return self.finish("yielded", "sandbox lifetime almost over")
            if self.limit_deadline and time.time() > self.limit_deadline:
                return self.finish_limited()
            if time.time() - self.last_backup > BACKUP_EVERY:
                self.backup()
            if self.deadline_passed() and not self.run.get("wrapup_sent_at"):
                log("budget deadline passed, asking Claude to wrap up")
                self.run["wrapup_sent_at"] = time.time()
                self.save("running")
                self.send(self.wrapup_prompt())
            if nudge_at and time.time() >= nudge_at:
                nudge_at = None
                if LAB_RUNNING or AAR_RUNNING:
                    self.send(f"Continue with the task. Still running: {', '.join(sorted(LAB_RUNNING | AAR_RUNNING))}. "
                              "Work on something that doesn't need their results, or wait for one with "
                              "agentctl lab wait ID / agentctl aar wait ID.")
                elif self.task.get("open_ended"):
                    self.send("Continue: pick the next most valuable step and do it.")
                elif self.task.get("deadline") and not self.deadline_passed():
                    self.send("Continue with the task: pick the next useful step and do it.")
                else:
                    self.send("Continue with the task. If it is complete, run agentctl done. Otherwise pick the "
                              "next useful step and do it.")
            try:
                proc, ev = self.events.get(timeout=1)
            except queue.Empty:
                continue
            if ev and ev.get("type") == "inbox":
                when = time.strftime("%H:%M UTC", time.gmtime(ev.get("at") or time.time()))
                self.send(f"Message from the user on Telegram (sent {when}):\n\n{ev['text']}\n\n"
                          "This doesn't pause your work: take it into account and carry on.")
                os.replace(ev["path"], f"{INBOX}/done/{os.path.basename(ev['path'])}")
                self.run["turns_without_commit"] = 0  # answering a message is not a stall
                nudge_at = None
                continue
            if proc is not self.proc:
                continue

            if ev is None:
                rc = self.proc.wait()
                if self.stop_reason:
                    continue
                if self.limit:
                    return self.finish_limited()
                if self.resumed and not self.result_seen:
                    # Could not restore the conversation: hand over through PROGRESS.md.
                    log("resume failed, rc", rc)
                    self.run["lost_context"] += 1
                    self.new_session()
                    self.save("running")
                    self.start_claude(resume=False)
                    self.send(self.handoff_prompt(notes))
                    continue
                return self.finish("crashed", f"claude exited with code {rc}")

            t, sub = ev.get("type"), ev.get("subtype")
            if t == "system" and sub == "background_tasks_changed":
                self.background = {b.get("task_id") for b in ev.get("tasks", [])}
            elif t == "rate_limit_event":
                self.on_rate_limit(ev.get("rate_limit_info") or {})
            elif t == "assistant":
                self.result_seen = True
                nudge_at = None
                self.assistant_events += 1
                self.maybe_fake_limit()
                if os.path.exists(NEXT):  # Claude has it now; task.md keeps a copy
                    os.remove(NEXT)
            elif t == "result":
                sig = self.signal()
                if sig and sig[0] == "done" and self.refuse_early_done():
                    continue
                if sig and sig[0] == "rest":
                    if self.limit:  # the usage pause comes first
                        return self.finish_limited()
                    self.run["turns_without_commit"] = 0  # resting is not a stall
                    return self.finish("resting", sig[1], resume_at=self.rest_until)
                if sig:
                    return self.finish("done" if sig[0] == "done" else "waiting", sig[1])
                if ev.get("is_error") and not self.limit:
                    self.limit = limits.limit_from_text(str(ev.get("result") or ev.get("errors")))
                if self.limit:
                    return self.finish_limited()
                if ev.get("is_error"):
                    self.errors += 1
                    log("turn ended with an error:", str(ev.get("result") or ev.get("errors"))[:300])
                    if self.errors >= MAX_ERRORS_IN_A_ROW:
                        return self.finish("crashed", f"repeated errors: {str(ev.get('result') or ev.get('errors'))[:300]}")
                    nudge_at = time.time() + 30 * self.errors
                    continue
                self.errors = 0
                if self.run.get("wrapup_sent_at"):
                    self.run["turns_after_deadline"] = self.run.get("turns_after_deadline", 0) + 1
                    if self.run["turns_after_deadline"] >= TURNS_AFTER_DEADLINE:
                        return self.finish("done", "budget deadline passed")
                head = self.head()
                # waiting for lab jobs is not a stall
                self.run["turns_without_commit"] = (0 if head != last_head or LAB_RUNNING or AAR_RUNNING
                                                    else self.run["turns_without_commit"] + 1)
                last_head = head
                if self.run["turns_without_commit"] >= MAX_TURNS_WITHOUT_COMMIT:
                    return self.finish("stalled", f"{MAX_TURNS_WITHOUT_COMMIT} turns in a row without a commit")
                self.save("running")
                # If background work is still going, Claude is woken by it. Give it time.
                nudge_at = time.time() + (900 if self.background else 2)

    def reserve(self):
        r = read_json(RESERVE_OVERRIDE) or json.loads(os.environ.get("OPT_RESERVE") or "null")
        return r or limits.DEFAULT_RESERVE

    def on_rate_limit(self, info):
        self.run["rate_limit"] = {**info, "seen_at": time.time()}
        try:  # for agentctl budget
            write_json(USAGE_JSON, {"rate_limit": info, "seen_at": time.time(), "reserve": self.reserve(),
                                    "final_week": bool(self.task.get("final_week"))})
        except OSError:
            pass
        self.budget_warnings(info)
        verdict = limits.check(info, self.reserve())
        if not verdict:
            return
        if verdict["status"] == "limited":
            # Requests are refused: nothing to wait for. The turn ends with an error.
            self.limit, self.limit_deadline = verdict, time.time() + 60
        elif not self.limit and verdict.get("window") == "seven_day" and self.task.get("final_week"):
            log("weekly budget used up, ending:", verdict["reason"])
            self.limit, self.limit_deadline = {**verdict, "final": True}, time.time() + PAUSE_GRACE
            self.send("The weekly usage budget for this task is used up: this is the end of the run. Don't start "
                      "anything new. Commit everything now, make sure the deliverables are in their final state "
                      "and PROGRESS.md is a final summary, send the operator a short summary with agentctl say, "
                      "and end your turn.")
        elif not self.limit:
            log("pausing:", verdict["reason"])
            self.limit, self.limit_deadline = verdict, time.time() + PAUSE_GRACE
            self.send("Pause: the usage reserve is reached, and this sandbox shuts down in a few minutes. Don't "
                      "start anything new. Now: (1) commit your work and update PROGRESS.md so you can continue "
                      "later; (2) send the operator a short summary with agentctl say: what you did since your "
                      "last summary, what you found, what you spent, what comes next; (3) end your turn. Running AAR "
                      "runs stop by themselves at the same pause point; lab jobs keep running. You will be resumed "
                      "automatically when usage is available again.")

    def budget_warnings(self, info):
        """For tasks that end at the weekly pause point: say when the end is getting close (once each)."""
        if not self.task.get("final_week"):
            return
        w = (info.get("unifiedWindows") or {}).get("seven_day") or {}
        if w.get("utilization") is None:
            return
        cap = self.reserve().get("seven_day", 1)
        left = cap - limits.share(w["utilization"])
        for key, threshold, text in (
            ("warned_last_session", 0.10,
             "Budget note: about {left:.0%} of the weekly usage budget is left before the run ends for good "
             "(weekly usage {used:.0%}, the run ends at {cap:.0%}), roughly one more 5-hour session. Plan so the "
             "deliverables are complete and consistent by the end of it; spend what remains on the most valuable "
             "improvements. Start long lab jobs now if you need them."),
            ("warned_final", 0.04,
             "Budget note: only about {left:.0%} of the weekly usage budget is left (the run ends at {cap:.0%}). "
             "Finish now: no new experiments. Make the report, write-up and code final and consistent, "
             "update PROGRESS.md, and commit."),
        ):
            if left <= threshold and not self.run.get(key):
                self.run[key] = time.time()
                self.save("running")
                log("budget warning:", key)
                self.send(text.format(left=max(left, 0), used=limits.share(w["utilization"]), cap=cap))

    def maybe_fake_limit(self):
        """Testing only: pretend the 5-hour reserve was reached. Once per task."""
        spec = os.environ.get("OPT_FAKE_LIMIT")
        if not spec or self.run.get("fake_limit_used"):
            return
        opts = dict(kv.split("=") for kv in spec.split(","))
        if self.assistant_events >= int(opts["after"]):
            self.run["fake_limit_used"] = True
            log("testing: fake usage report")
            self.on_rate_limit({"status": "allowed", "unifiedWindows": {"five_hour": {
                "utilization": 0.99, "resetsAt": int(time.time()) + int(opts["reset"])}}})

    def finish_limited(self):
        if self.limit.get("final"):
            return self.finish("done", f"weekly budget for this task used up ({self.limit['reason']})")
        return self.finish(self.limit["status"], self.limit["reason"], resume_at=self.limit["resume_at"])

    def finish(self, status, reason, **extra):
        log("finishing:", status, "|", reason)
        self.kill_claude()
        when = lambda ts: time.strftime("%a %H:%M UTC", time.gmtime(ts)) if ts else "later"
        text = {
            "done": f"✅ Finished: {reason}",
            "paused": f"😴 Pausing: {reason}. Continues automatically around {when(extra.get('resume_at'))}.",
            "limited": f"😴 {reason}. Continues automatically around {when(extra.get('resume_at'))}.",
            "crashed": f"⚠️ Stopped by an error: {reason}. It will be restarted automatically (at most 3 times an hour).",
            "waiting": f"⏸️ Nothing left to do without your answer ({reason}). Reply here and it continues.",
            "resting": f"😴 Resting: {reason}. Continues around {when(extra.get('resume_at'))}, or when you write.",
            "stalled": f"⚠️ Stopped: {reason}. It won't restart by itself. Continue with ./opt resume {TASK_ID}.",
        }.get(status)
        if text:
            notify(text)
        if git("status", "--porcelain").stdout.strip():
            for lock in glob.glob(f"{WORK}/.git/*.lock"):
                os.remove(lock)
            git("add", "-A")
            git("commit", "-qm", f"auto: checkpoint ({status})")
        self.backup()
        self.save(status, reason, finished_at=time.time(), **extra)
        self.send_final_messages()
        subprocess.run(["sync", DATA])
        log("saved, leaving")

    def send_final_messages(self):
        send_outbox(deadline=time.time() + 20)  # whatever is left, the tick sends later


if __name__ == "__main__":
    prepare_dirs()
    Runner().main()
