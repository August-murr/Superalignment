"""The conversation file is destroyed between runs. The task must continue from
PROGRESS.md and git, not start over. Usage: ... <new-task-name>"""
import subprocess, sys, time, io
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import cli, image as names, sandbox as sbx  # noqa: E402
TASK = sys.argv[1]

def opt(*a):
    p = subprocess.run([str(ROOT / "opt"), *a], capture_output=True, text=True)
    print((p.stdout + p.stderr).strip()[-160:], flush=True); assert p.returncode == 0

def wait(cond, limit=400):
    end = time.time() + limit
    while time.time() < end:
        if cond(): return
        time.sleep(2)
    raise SystemExit("timeout")

n = lambda: len((sbx.read_file(TASK, "work/steps.txt") or b"").splitlines())
opt("start", TASK, "--model", "haiku", "--prompt",
    "Do 8 steps. Step N: run `sleep 6`, append a line `N <random word>` to steps.txt, commit `step N`. One separate command "
    "per step, no loops. Then run agentctl done.")
wait(lambda: n() >= 3); opt("stop", TASK)
before = cli.run_json(TASK)
vol = names.volume()
files = [e.path for e in vol.listdir(f"{TASK}/claude/projects", recursive=True) if e.path.endswith(".jsonl")]
print("emptying", len(files), "conversation file(s)")
with vol.batch_upload(force=True) as up:
    for f in files: up.put_file(io.BytesIO(b""), "/" + f)
opt("resume", TASK); wait(lambda: cli.run_json(TASK).get("status") in cli.ENDED); time.sleep(3)
after = cli.run_json(TASK)
opt("pull", TASK)
rows = (ROOT / "pulled" / TASK / "steps.txt").read_text().splitlines()
checks = {
    "had real progress before": len(files) == 1,
    "new session": after["session_id"] != before["session_id"],
    "loss is reported": after["lost_context"] == 1,
    "continued, not restarted": [r.split()[0] for r in rows] == [str(i) for i in range(1, 9)],
    "finished": after["status"] == "done",
}
for k, v in checks.items(): print("PASS" if v else "FAIL", k)
sys.exit(0 if all(checks.values()) else 1)
