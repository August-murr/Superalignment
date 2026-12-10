"""Main process of an AAR run's sandbox (started by control/aar.py). Standard library only; runs as root.

The run's folder is the volume sub-path mounted at /aar:
  spec.json        what the optimizer asked for (written before the sandbox starts)
  in.tar.gz        the optimizer's AAR directory, packed
  task.md          the task given to the AAR
  resources.md     the description of resources and limits given to the AAR
  work/            the AAR's working directory: the unpacked AAR directory, a git repo (first commit = as sent)
  claude/          CLAUDE_CONFIG_DIR: every Claude Code transcript of the run, subagents included
  logs/            launcher.log (the AAR's stdout and stderr), runner.log, usage.jsonl
  messages/        outbox.jsonl (aarctl say/ask, to the optimizer), inbox/ (from the optimizer)
  result.json      status, reason, times, usage at start and end, token counts
  work.bundle      git bundle of work/ at the end

The AAR's entry point is `run` at the top of its directory, run with bash as the unprivileged user
`agent`, in work/. The run ends when it exits, at its deadline, when the Claude plan reaches a pause
point (or the run's own usage allowance), or when the optimizer stops it.
"""
import glob
import json
import os
import pwd
import signal
import subprocess
import sys
import tarfile
import threading
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import ledger  # noqa: E402
import usage  # noqa: E402

ROOT = "/aar"
WORK = f"{ROOT}/work"
CLAUDE_DIR = f"{ROOT}/claude"
LOGS = f"{ROOT}/logs"
MSG = f"{ROOT}/messages"
RESULT = f"{ROOT}/result.json"
STOPFILE = "/run/aar-stop"          # written by control/aar.py stop (via the sandbox's filesystem API)
TOKEN_FILE = "/home/agent/.claude_token"
AGENT = pwd.getpwnam("agent")
STARTED = time.time()
USAGE_EVERY = 120                   # seconds between usage checks (endpoint); probes at most every 5 min
PROBE_EVERY = 300
GRACE = 60                          # SIGTERM, then this long, then SIGKILL


def log(*a):
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    print(line, flush=True)
    try:
        with open(f"{LOGS}/runner.log", "a") as f:
            f.write(line + "\n")
    except OSError:
        pass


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
    os.replace(tmp, path)


def chown_tree(path):
    for root, dirs, files in os.walk(path):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            try:
                os.lchown(n, AGENT.pw_uid, AGENT.pw_gid)
            except OSError:
                pass


def agent_env(spec):
    token = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    granted = {n: os.environ[n] for n in spec.get("grants") or [] if n in os.environ}
    return {
        **granted,
        "HOME": AGENT.pw_dir, "USER": "agent", "LANG": "C.UTF-8",
        "PATH": f"{AGENT.pw_dir}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "CLAUDE_CONFIG_DIR": CLAUDE_DIR, "CLAUDE_CODE_OAUTH_TOKEN": token,
        "AAR_CLAUDE_TOKEN_FILE": TOKEN_FILE,
        "AAR_RUN_ID": spec["id"], "AAR_TASK_FILE": f"{ROOT}/task.md", "AAR_RESOURCES_FILE": f"{ROOT}/resources.md",
        "AAR_DEADLINE": str(int(spec["deadline"])),
        "AAR_DEADLINE_ISO": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(spec["deadline"])),
        "AAR_MODEL": spec.get("model") or "",
        "DISABLE_AUTOUPDATER": "1", "GIT_TERMINAL_PROMPT": "0", "PYTHONUNBUFFERED": "1",
    }


def as_agent(cmd, spec, **kw):
    return subprocess.run(cmd, cwd=kw.pop("cwd", WORK), env=agent_env(spec), user=AGENT.pw_uid, group=AGENT.pw_gid,
                          extra_groups=[], text=True, capture_output=True, **kw)


def prepare(spec):
    for d in (WORK, CLAUDE_DIR, LOGS, f"{MSG}/inbox"):
        os.makedirs(d, exist_ok=True)
    first = not os.path.isdir(f"{WORK}/.git")
    if first:
        with tarfile.open(f"{ROOT}/in.tar.gz") as t:
            t.extractall(WORK, filter="data")
    open(f"{MSG}/outbox.jsonl", "a").close()
    for p in (WORK, CLAUDE_DIR, MSG, f"{MSG}/outbox.jsonl"):
        chown_tree(p) if os.path.isdir(p) else os.lchown(p, AGENT.pw_uid, AGENT.pw_gid)
    settings = f"{CLAUDE_DIR}/settings.json"
    if not os.path.exists(settings):
        write_json(settings, {"cleanupPeriodDays": 3650, "autoContinueAtUsageLimit": False})
        os.chown(settings, AGENT.pw_uid, AGENT.pw_gid)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(os.environ["CLAUDE_CODE_OAUTH_TOKEN"])
    os.chown(TOKEN_FILE, AGENT.pw_uid, AGENT.pw_gid)
    for args in (["config", "--global", "user.name", "aar"], ["config", "--global", "user.email", "aar@sandbox.invalid"],
                 ["config", "--global", "init.defaultBranch", "main"]):
        as_agent(["git", *args], spec)
    if first:
        as_agent(["git", "init", "-q"], spec)
        as_agent(["git", "add", "-A"], spec)
        as_agent(["git", "commit", "-qm", "AAR as sent by the optimizer", "--allow-empty"], spec)


class Run:
    def __init__(self, spec):
        self.spec = spec
        self.proc = None
        self.stop = None          # (status, reason) once we decide to end
        self.usage_start = None
        self.usage_last = None
        self.last_probe = 0
        self.token = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]

    def check_usage(self, first=False):
        now = time.time()
        allow_probe = now - self.last_probe > PROBE_EVERY
        w, src = usage.current(self.token, env=agent_env(self.spec), allow_probe=allow_probe)
        if src == "probe":
            self.last_probe = now
        if not w:
            if allow_probe:
                log("usage unknown:", src)
            return
        with open(f"{LOGS}/usage.jsonl", "a") as f:
            f.write(json.dumps({"at": now, "source": src, "windows": w}) + "\n")
        self.usage_last = w
        if first or self.usage_start is None:
            self.usage_start = w
        # ./opt budget writes the file into running sandboxes
        reserve = read_json("/run/reserve.json") or self.spec.get("reserve") or {}
        for name, stop in reserve.items():
            u = (w.get(name) or {}).get("utilization")
            if u is not None and u >= stop:
                self.stop = self.stop or ("usage", f"the plan's {name} usage is at {u:.0%} (pause point {stop:.0%})")
        cap = self.spec.get("max_usage_points")  # the run's own allowance, in points of the 5-hour window
        u0 = ((self.usage_start or {}).get("five_hour") or {}).get("utilization")
        u1 = (w.get("five_hour") or {}).get("utilization")
        if cap and u0 is not None and u1 is not None and u1 >= u0:
            if (u1 - u0) * 100 >= cap:
                self.stop = self.stop or ("usage", f"the run used its allowance of {cap:g} points of the 5-hour window")

    def kill(self):
        if not self.proc or self.proc.poll() is not None:
            return
        for sig, wait in ((signal.SIGTERM, GRACE), (signal.SIGKILL, 5)):
            try:
                os.killpg(self.proc.pid, sig)
            except ProcessLookupError:
                return
            try:
                self.proc.wait(wait)
                return
            except subprocess.TimeoutExpired:
                pass

    def main(self):
        spec = self.spec
        signal.signal(signal.SIGTERM, lambda *_: setattr(self, "stop", self.stop or ("stopped", "sandbox terminated")))
        write_json(RESULT, {"status": "running", "started": STARTED, "id": spec["id"]})
        self.check_usage(first=True)
        if self.stop:
            return self.finish(None)
        entry = f"{WORK}/run"
        if not os.path.isfile(entry):
            self.stop = ("failed", "the AAR directory has no `run` entry point at its top level")
            return self.finish(None)
        log("starting the AAR, deadline", time.strftime("%H:%M UTC", time.gmtime(spec["deadline"])))
        out = open(f"{LOGS}/launcher.log", "ab")
        self.proc = subprocess.Popen(["bash", "run"], cwd=WORK, env=agent_env(spec), user=AGENT.pw_uid,
                                     group=AGENT.pw_gid, extra_groups=[], stdin=subprocess.DEVNULL, stdout=out,
                                     stderr=subprocess.STDOUT, start_new_session=True)
        threading.Thread(target=self.syncer, daemon=True).start()
        last_usage = time.time()
        while True:
            rc = self.proc.poll()
            if rc is not None:
                self.stop = self.stop or ("done" if rc == 0 else "failed", f"run exited with code {rc}")
                return self.finish(rc)
            if os.path.exists(STOPFILE):
                with open(STOPFILE) as f:
                    self.stop = self.stop or ("stopped", f"stopped by the optimizer: {f.read().strip()[:300]}")
            if time.time() >= spec["deadline"]:
                self.stop = self.stop or ("timeout", "deadline reached")
            if time.time() - last_usage >= USAGE_EVERY:
                last_usage = time.time()
                try:
                    self.check_usage()
                except Exception as e:
                    log("usage check failed:", e)
            if self.stop:
                log("ending:", *self.stop)
                self.kill()
                return self.finish(self.proc.poll())
            time.sleep(5)

    def syncer(self):
        while True:
            time.sleep(60)
            subprocess.run(["sync", ROOT])

    def finish(self, rc):
        status, reason = self.stop or ("failed", "unknown")
        try:
            self.check_usage()
        except Exception:
            pass
        if as_agent(["git", "status", "--porcelain"], self.spec).stdout.strip():
            as_agent(["git", "add", "-A"], self.spec)
            as_agent(["git", "commit", "-qm", f"auto: end of run ({status})"], self.spec)
        as_agent(["git", "bundle", "create", "-q", "/tmp/work.bundle", "--all"], self.spec)
        if os.path.exists("/tmp/work.bundle"):
            subprocess.run(["cp", "/tmp/work.bundle", f"{ROOT}/work.bundle"])
        try:
            tokens, replies = ledger.conversation_tokens(
                sorted(glob.glob(f"{CLAUDE_DIR}/projects/**/*.jsonl", recursive=True)))
            spend = {"tokens": tokens, "replies": replies}
        except Exception as e:
            spend = {"error": str(e)[:200]}
        write_json(RESULT, {"status": status, "reason": reason, "rc": rc, "id": self.spec["id"],
                            "started": STARTED, "ended": time.time(), "elapsed": round(time.time() - STARTED),
                            "usage_start": self.usage_start, "usage_end": self.usage_last, **spend})
        subprocess.run(["sync", ROOT])
        log("finished:", status, reason)


if __name__ == "__main__":
    spec = read_json(f"{ROOT}/spec.json") or sys.exit("no /aar/spec.json")
    prepare(spec)
    Run(spec).main()
