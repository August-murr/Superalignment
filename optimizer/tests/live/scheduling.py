"""Phase 2: simulated pause -> Modal's scheduler restarts it; stop while sleeping; one task at a time.
Usage: .venv/bin/python tests/live/scheduling.py <prefix>"""
import subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import cli, sandbox as sbx  # noqa: E402
P = sys.argv[1]
A, B, C = f"{P}-a", f"{P}-b", f"{P}-c"
checks = {}

def say(*a): print(time.strftime("[%H:%M:%S]"), *a, flush=True)
def opt(*a, ok=True):
    p = subprocess.run([str(ROOT / "opt"), *a], capture_output=True, text=True)
    say("./opt", *a, "->", (p.stdout + p.stderr).strip()[:150]); assert (p.returncode == 0) == ok, p.returncode
    return p.stdout + p.stderr
def until(cond, limit, what):
    end = time.time() + limit
    while time.time() < end:
        v = cond()
        if v: return v
        time.sleep(5)
    raise SystemExit(f"timed out: {what}")
steps = lambda t: [l.split()[0] for l in (sbx.read_file(t, "work/steps.txt") or b"").decode().splitlines()]
PROMPT = ("Do 12 steps. Step N: run `sleep 8`, append a line `N <random word>` to steps.txt, commit `step N`. "
          "One separate command per step, no loops. Then run agentctl done.")

# --- simulated pause, restarted by Modal alone
opt("start", A, "--model", "haiku", "--fake-limit", "after=4,reset=150", "--prompt", PROMPT)
r = until(lambda: (lambda r: r if r.get("status") == "paused" else None)(cli.run_json(A)), 400, "pause")
paused_at = time.time()
say("paused:", r["reason"], "| resume_at in", int(r["resume_at"] - time.time()), "s | steps so far", len(steps(A)))
until(lambda: sbx.alive() is None, 60, "sandbox gone")
checks["sandbox gone while paused"] = sbx.alive() is None
checks["pause came after real progress, before the end"] = 0 < len(steps(A)) < 12
out = opt("start", C, "--prompt", "x", ok=False)
checks["second task refused while one sleeps"] = "Only one task" in out or "is active" in out
say("waiting for Modal's scheduler (no local restarts)...")
sb = until(sbx.alive, r["resume_at"] - time.time() + 60 + 330, "automatic restart")
started = time.time(); tick = sbx.state().get("last_tick")
say("restarted", sb.object_id, int(started - r["resume_at"]), "s after reset | tick:", tick)
checks["restarted by the scheduler"] = tick["action"] == "start" and tick["task"] == A and tick.get("sandbox") == sb.object_id
checks["not before the reset"] = started >= r["resume_at"]
checks["within ~6 min of the reset"] = started - r["resume_at"] < 60 + 330
until(lambda: cli.run_json(A).get("status") == "done", 600, "finish")
fin = cli.run_json(A)
checks["finished, every step once and in order"] = steps(A) == [str(i) for i in range(1, 13)]
checks["same conversation, 2 sandboxes"] = fin["runs"] == 2 and fin["lost_context"] == 0
until(lambda: sbx.alive() is None, 60, "gone after done")

# --- stop while sleeping: must not come back
opt("start", B, "--model", "haiku", "--fake-limit", "after=2,reset=30", "--prompt", PROMPT)
r = until(lambda: (lambda r: r if r.get("status") == "paused" else None)(cli.run_json(B)), 400, "pause B")
until(lambda: sbx.alive() is None, 60, "B gone")
opt("stop", B)
say("waiting past reset + two ticks...")
time.sleep(max(0, r["resume_at"] - time.time()) + 60 + 610)
tick = sbx.state().get("last_tick")
checks["stopped task stays stopped past its reset"] = sbx.alive() is None and cli.run_json(B).get("status") == "paused"
checks["scheduler saw it and did nothing"] = tick["action"] == "nothing" and time.time() - tick["at"] < 330
say("last tick:", tick)
opt("status", B)
for k, v in checks.items(): print("PASS" if v else "FAIL", k)
sys.exit(0 if all(checks.values()) else 1)
