"""The lab: experiments the agent runs on Modal outside its own sandbox (agentctl lab ...).

The agent never holds Modal credentials. Its runner relays each request (with the relay token) to
the web endpoint, which calls the functions here. Spending is enforced here, on Modal, in the Dict,
which the agent cannot write:

- each job reserves rate x (timeout + boot allowance) before it starts, and is refused if that would
  pass the lab cap, the per-job cap, or the number of jobs at once;
- when it ends, the reservation becomes its cost: rate x (measured time + boot allowance);
- a job whose function died without a result is charged its whole reservation;
- the functions enforce the timeout themselves (and Modal's function timeout backs that up).

Costs are estimates from Modal's list prices (see RATES), not Modal's bill.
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

# Function resources (cloud.py uses these too) and USD per second at Modal's list prices (2026-12):
# GPU + CPU cores x $0.0000131 + GiB x $0.00000222.
KINDS = {
    "cpu": {"gpu": None, "cpu": 4, "memory": 8192, "rate": 4 * 0.0000131 + 8 * 0.00000222},
}
BOOT_ALLOWANCE = 120   # seconds charged per job on top of its measured time (container start, image load)
MAX_TIMEOUT_HARD = 3 * 3600  # functions are deployed with this timeout (+ margin); the policy is lower
OVERDUE_GRACE = 900    # a job still "running" this long after its timeout is cancelled and charged in full
# cap_usd is the budget for lab jobs and AAR runs together (control/aar.py); the optimizer's own sandbox
# is not in it, but the account guard below keeps credit for it.
DEFAULT_POLICY = {"cap_usd": 20.0, "max_job_usd": 3.0, "max_timeout_s": 3600, "max_concurrent": 3,
                  # Modal's real charges this month (all usage, from its billing API) + running reservations
                  # may not pass this: the rest of the monthly credit keeps the agent's own sandbox alive.
                  "account_guard_usd": 26.0,
                  # ...and, until protect_until (epoch, the task's deadline), the guard is lowered by what the
                  # agent's sandbox and the always-on parts may still cost by then, so it can always finish.
                  "protect_until": None, "sandbox_usd_per_h": 0.20, "credit_usd": 30.0}
BILLING_TTL = 600
MAX_UPLOAD = 50 * 2**20
MAX_FETCH = 25 * 2**20
ENDED = ("ok", "failed", "timeout", "error", "cancelled")
ID_RE = re.compile(r"^[a-z0-9-]{1,80}$")


def policy():
    return {**DEFAULT_POLICY, **(sbx.state().get("lab_policy") or {})}


def set_policy(**changes):
    p = {**policy(), **{k: v for k, v in changes.items() if v is not None}}
    sbx.state()["lab_policy"] = p
    return p


def jobs(task=None):
    """All job records (reading also keeps them from expiring), optionally for one task."""
    out = {k[7:]: j for k, j in sbx.state().items() if k.startswith("labjob:")}
    return {i: j for i, j in out.items() if task is None or j.get("task") == task}


def put(job_id, j):
    sbx.state()[f"labjob:{job_id}"] = j


def account_month_cost():
    """Modal's metered cost for this month so far (USD, all usage), cached; None if unavailable."""
    st = sbx.state()
    c = st.get("billing_cache")
    if c and time.time() - c["at"] < BILLING_TTL:
        return c["cost"]
    try:
        cost = float(modal.Workspace.from_context().billing.summary().metered_cost)
    except Exception as e:
        st["billing_error"] = {"at": time.time(), "error": str(e)[:300]}
        return c["cost"] if c else None
    st["billing_cache"] = {"at": time.time(), "cost": cost}
    return cost


def account_guard(p=None, now=None):
    """USD the account may reach (with running reservations) before new jobs are refused."""
    p = p or policy()
    guard = p["account_guard_usd"]
    if p.get("protect_until"):
        hours_left = max(0.0, (p["protect_until"] - (now or time.time())) / 3600)
        guard = min(guard, p["credit_usd"] - p["sandbox_usd_per_h"] * hours_left)
    return round(guard, 2)


def spent(all_jobs=None):
    """(settled cost, reserved by running jobs and runs) in USD, over every task: lab jobs and AAR runs."""
    from . import aar

    all_jobs = jobs() if all_jobs is None else all_jobs
    done = sum(j.get("cost") or 0 for j in all_jobs.values() if j.get("status") in ENDED)
    held = sum(j.get("reserved") or 0 for j in all_jobs.values() if j.get("status") not in ENDED)
    for r in aar.runs().values():
        if r.get("status") in aar.ENDED:
            done += r.get("cost") or 0
        else:
            held += r.get("reserved") or 0
    return round(done, 4), round(held, 4)


def can_spend(reserve, p=None):
    """(ok, why not) for a new reservation of RESERVE USD against the budget and the account guard."""
    p = p or policy()
    done, held = spent()
    if done + held + reserve > p["cap_usd"]:
        return False, (f"Only ${max(p['cap_usd'] - done - held, 0):.2f} of the Modal budget for lab jobs and AAR "
                       f"runs is left (${done:.2f} spent, ${held:.2f} reserved). Ask for less time or a smaller "
                       "machine, or wait for running ones to settle.")
    acct = account_month_cost()
    guard = account_guard(p)
    if acct is not None and acct + held + reserve > guard:
        return False, (f"The Modal account has used ${acct:.2f} this month; with ${held:.2f} reserved it would pass "
                       f"${guard:.2f}, the limit that keeps credit for your own sandbox.")
    return True, ""


def budget_text(task=None):
    p = policy()
    done, held = spent()
    left = p["cap_usd"] - done - held
    lines = [f"Modal budget (lab jobs and AAR runs together): ${done:.2f} spent + ${held:.2f} reserved by running "
             f"ones, of ${p['cap_usd']:.2f}. "
             f"Left: ${max(left, 0):.2f}.",
             f"Lab limits: at most ${p['max_job_usd']:.2f} and {p['max_timeout_s'] // 60} min per job, "
             f"{p['max_concurrent']} jobs at once.",
             "Lab rates (estimated, per hour, incl. CPU and memory): " +
             ", ".join(f"{k} ${v['rate'] * 3600:.2f}" for k, v in KINDS.items()) +
             f"; each job is also charged {BOOT_ALLOWANCE}s for starting."]
    acct = account_month_cost()
    if acct is not None:
        rising = p.get("protect_until") and p["protect_until"] > time.time()
        lines.append(f"Whole Modal account this month (Modal's own figure, all usage, can lag): ${acct:.2f}; new "
                     f"jobs are refused if it plus running reservations would pass ${account_guard(p):.2f} " +
                     ("(this limit keeps enough credit for your own sandbox until the deadline, and rises as "
                      "time passes)." if rising else
                      "(a fixed limit: the credit above it is kept for your own sandbox, and your sandbox's "
                      "running cost counts against it, so the room shrinks while you run)."))
    return "\n".join(lines)


def _path(task, job_id, rel=""):
    return f"/jobs/{task}/{job_id}" + (f"/{rel}" if rel else "")


def submit(task, kind, timeout_s, cmd, tar_bytes, label=""):
    """Start a job. Returns (ok, text, job_id or None)."""
    p = policy()
    if kind not in KINDS:
        return False, f"Unknown kind '{kind}'. Use one of: {', '.join(KINDS)}.", None
    if not cmd.strip():
        return False, "No command given.", None
    timeout_s = int(timeout_s)
    if not 60 <= timeout_s <= min(p["max_timeout_s"], MAX_TIMEOUT_HARD):
        return False, f"Timeout must be between 1 and {p['max_timeout_s'] // 60} minutes.", None
    if len(tar_bytes) > MAX_UPLOAD:
        return False, (f"The directory is {len(tar_bytes) / 2**20:.0f} MB packed; the limit is "
                       f"{MAX_UPLOAD // 2**20} MB. Download large data inside the job instead."), None
    rate = KINDS[kind]["rate"]
    reserve = round(rate * (timeout_s + BOOT_ALLOWANCE), 4)
    if reserve > p["max_job_usd"]:
        longest = int(p["max_job_usd"] / rate - BOOT_ALLOWANCE) // 60
        return False, (f"Refused: {kind} for {timeout_s // 60} min reserves ${reserve:.2f}, over the per-job "
                       f"limit of ${p['max_job_usd']:.2f}. The longest {kind} job allowed is {longest} min."), None
    all_jobs = jobs()
    running = [i for i, j in all_jobs.items() if j.get("status") not in ENDED]
    if len(running) >= p["max_concurrent"]:
        return False, (f"Refused: {len(running)} jobs are running ({', '.join(sorted(running))}); the limit is "
                       f"{p['max_concurrent']} at once. Wait for one to finish."), None
    ok, why = can_spend(reserve, p)
    if not ok:
        return False, f"Refused: this job reserves ${reserve:.2f}. {why}", None

    n = sbx.state().get(f"labseq:{task}", 0) + 1
    sbx.state()[f"labseq:{task}"] = n
    job_id = f"{n:03d}-{uuid.uuid4().hex[:4]}"
    j = {"task": task, "kind": kind, "cmd": cmd[:4000], "label": label[:200], "timeout_s": timeout_s,
         "submitted": time.time(), "status": "starting", "reserved": reserve, "cost": None}
    put(job_id, j)  # reserved before anything can spend
    try:
        with names.lab_volume().batch_upload(force=True) as up:
            up.put_file(io.BytesIO(tar_bytes), _path(task, job_id, "in.tar.gz"))
        fn = modal.Function.from_name(names.APP, f"lab_{kind.lower()}")
        call = fn.spawn(task, job_id, cmd, timeout_s)
    except Exception as e:
        j.update(status="error", cost=0.0, error=f"could not start: {e}"[:500], ended=time.time())
        put(job_id, j)
        return False, f"Could not start the job: {e}", None
    j.update(status="running", call_id=call.object_id)
    put(job_id, j)
    return True, (f"Started job {job_id} ({kind}, timeout {timeout_s // 60} min, ${reserve:.2f} reserved).\n"
                  f"Check it with: agentctl lab status {job_id}   (or: agentctl lab wait {job_id})"), job_id


def _read(path):
    try:
        return b"".join(names.lab_volume().read_file(path))
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None


def settle(job_id, j, now=None):
    """Bring one running job's record up to date. Returns the (possibly changed) record."""
    if j.get("status") in ENDED or not j.get("call_id"):
        return j
    now = now or time.time()
    rate = KINDS[j["kind"]]["rate"]
    call = modal.FunctionCall.from_id(j["call_id"])
    result = None
    try:
        result = call.get(timeout=0)
    except (TimeoutError, modal.exception.TimeoutError):
        if now > j["submitted"] + j["timeout_s"] + OVERDUE_GRACE:
            try:
                call.cancel(terminate_containers=True)
            except Exception:
                pass
            j.update(status="error", cost=j["reserved"], ended=now, error="overdue: cancelled, charged in full")
            put(job_id, j)
        return j
    except Exception as e:  # the container died without returning (out of memory, killed, ...)
        # charged for the whole time since it was submitted: an upper bound on what it can have used
        j.update(status="error", ended=now, error=f"the job's machine failed: {type(e).__name__}: {e}"[:500],
                 cost=round(min(j["reserved"], rate * (now - j["submitted"] + BOOT_ALLOWANCE)), 4))
        put(job_id, j)
        return j
    elapsed = float(result.get("elapsed") or 0)
    if result.get("error"):
        j["error"] = result["error"]
    j.update(status=result.get("status", "error"), rc=result.get("rc"), elapsed=round(elapsed, 1), ended=now,
             cost=round(min(j["reserved"], rate * (elapsed + BOOT_ALLOWANCE)), 4),
             attempts=result.get("attempts"))
    put(job_id, j)
    return j


def settle_all(now=None):
    changed = {}
    for job_id, j in jobs().items():
        if j.get("status") not in ENDED:
            new = settle(job_id, dict(j), now)
            if new.get("status") != j.get("status"):
                changed[job_id] = new.get("status")
    return changed


def cancel(task, job_id):
    j = jobs(task).get(job_id)
    if not j:
        return False, f"No job {job_id} in this task."
    j = settle(job_id, j)
    if j.get("status") in ENDED:
        return False, f"Job {job_id} has already ended ({j['status']})."
    try:
        modal.FunctionCall.from_id(j["call_id"]).cancel(terminate_containers=True)
    except Exception as e:
        return False, f"Could not cancel: {e}"
    used = time.time() - j["submitted"]
    j.update(status="cancelled", ended=time.time(),
             cost=round(min(j["reserved"], KINDS[j["kind"]]["rate"] * (used + BOOT_ALLOWANCE)), 4))
    put(job_id, j)
    return True, f"Cancelled {job_id}; charged ${j['cost']:.2f}. Files it wrote so far can still be fetched."


def describe(job_id, j):
    took = j.get("elapsed")
    if took is None:
        took = time.time() - j["submitted"]
    cost = f"${j['cost']:.2f}" if j.get("cost") is not None else f"≤${j['reserved']:.2f} reserved"
    extra = f" rc={j['rc']}" if j.get("rc") is not None else ""
    extra += f" ({j['error']})" if j.get("error") else ""
    label = f" [{j['label']}]" if j.get("label") else ""
    return f"{job_id}{label}: {j['status']}{extra} | {j['kind']} | {took / 60:.1f} min | {cost} | {j['cmd'][:120]}"


def status(task, job_id=None):
    mine = jobs(task)
    if job_id:
        if job_id not in mine:
            return False, f"No job {job_id} in this task.", None
        j = settle(job_id, mine[job_id])
        return True, describe(job_id, j), j.get("status")
    if not mine:
        return True, "No lab jobs yet.\n" + budget_text(task), None
    rows = []
    for i in sorted(mine):
        rows.append(describe(i, settle(i, mine[i])))
    return True, "\n".join(rows[-40:]) + "\n\n" + budget_text(task), None


def log_tail(task, job_id, nbytes=4000):
    if job_id not in jobs(task):
        return False, f"No job {job_id} in this task."
    raw = _read(_path(task, job_id, "log.txt"))
    if raw is None:
        return True, "(no log yet: the job may still be starting)"
    return True, raw[-nbytes:].decode(errors="replace")


def fetch(task, job_id):
    """A tar.gz of the job's out/ folder, log.txt and result.json (what fits in MAX_FETCH)."""
    if job_id not in jobs(task):
        return None, f"No job {job_id} in this task."
    vol, base = names.lab_volume(), _path(task, job_id)
    try:
        entries = [e for e in vol.listdir(base, recursive=True) if e.type == modal.volume.FileEntryType.FILE]
    except (FileNotFoundError, modal.exception.NotFoundError):
        return None, "The job has written nothing yet."
    rel = base.lstrip("/")
    name = lambda e: e.path.lstrip("/")[len(rel):].lstrip("/")  # path inside the job folder
    keep = [e for e in entries if name(e).startswith("out/") or name(e) in ("log.txt", "result.json")]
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
            note = ("Too large to fetch (over the 25 MB per fetch); still on the lab volume at "
                    f"/lab{base}/ for later jobs:\n" + "\n".join(left_out) + "\n").encode()
            info = tarfile.TarInfo("NOT_FETCHED.txt")
            info.size = len(note)
            tar.addfile(info, io.BytesIO(note))
    return buf.getvalue(), f"{len(keep) - len(left_out)} files, {total / 2**20:.1f} MB"
