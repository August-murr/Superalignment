"""Phase 2, real usage: pause point set just above current 5-hour usage, so a real usage report
pauses the task; then it must survive a real reset and continue on its own.
Usage: .venv/bin/python tests/live/real_reset.py <task> <pause-percent>"""
import subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import cli, sandbox as sbx  # noqa: E402
T, PCT = sys.argv[1], sys.argv[2]
checks = {}
def say(*a): print(time.strftime("[%H:%M:%S]"), *a, flush=True)
def opt(*a):
    p = subprocess.run([str(ROOT / "opt"), *a], capture_output=True, text=True)
    say("./opt", *a, "->", (p.stdout + p.stderr).strip()[:300]); assert p.returncode == 0
def until(cond, limit, what, every=15):
    end = time.time() + limit
    while time.time() < end:
        v = cond()
        if v: return v
        time.sleep(every)
    raise SystemExit(f"timed out: {what}")
files = lambda: sorted(e.path.split("/")[-1] for e in cli.names.volume().listdir(f"{T}/work") if e.path.endswith(".md") and "chapter" in e.path)

WATCH = PCT == "watch"  # pick up an already paused task, e.g. after the watcher was interrupted
if not WATCH:
  opt("budget", "--5h", PCT)
  opt("start", T, "--model", "sonnet", "--prompt",
    "Write a 20-chapter adventure story. Each chapter is about 900 words, in its own file chapter-NN.md "
    "(chapter-01.md ... chapter-20.md). Write one chapter at a time and commit each one separately. "
    "Keep PROGRESS.md short. When all 20 are committed, run agentctl done.")  # noqa: E128
r = until(lambda: (lambda r: r if r.get("status") in ("paused", "limited") else None)(cli.run_json(T)), 3600, "real pause")
say("PAUSED:", r["status"], "|", r["reason"], "| chapters so far", len(files()), "| resume", cli.utc(r["resume_at"]))
checks["paused by a real usage report"] = r["status"] == "paused" and "5-hour" in r["reason"] and not (sbx.get_task(T) or {}).get("fake_limit")
if not WATCH:
    opt("budget", "--5h", "70")  # back to normal for the rest of the run
until(lambda: sbx.alive() is None or sbx.alive().get_tags().get("task") != T, 300, "sandbox gone", 5)
checks["sandbox gone while sleeping"] = True
before = len(files())
say("sleeping until the real reset; nothing local restarts it")
mine = lambda: (lambda sb: sb if sb and sb.get_tags().get("task") == T else None)(sbx.alive())
sb = until(mine, r["resume_at"] - time.time() + 60 + 400, "automatic restart", 20)
tick = sbx.state().get("last_tick"); late = time.time() - r["resume_at"]
say("RESTARTED", sb.object_id, f"{late:.0f}s after reset | tick {tick}")
checks["restarted by the scheduler after the reset"] = tick.get("sandbox") == sb.object_id and late >= 0
until(lambda: cli.run_json(T).get("status") in ("done", "stalled", "crashed", "paused", "limited")
      and mine() is None, 7200, "finish", 30)
fin = cli.run_json(T)
got = files()
say("FINAL:", fin["status"], "|", fin["reason"], "| chapters", len(got), "| runs", fin["runs"], "| usage", fin.get("rate_limit", {}).get("unifiedWindows"))
checks["continued after the reset"] = len(got) > before
checks["finished all 20 chapters, none twice"] = fin["status"] == "done" and got == [f"chapter-{i:02d}.md" for i in range(1, 21)]
checks["one conversation"] = fin["lost_context"] == 0
opt("status", T)
for k, v in checks.items(): print("PASS" if v else "FAIL", k)
sys.exit(0 if all(checks.values()) else 1)
