"""Phase 1 acceptance test, against real Modal and Claude.
Usage: .venv/bin/python tests/live/persistence.py <new-task-name>
"""
import json, re, subprocess, sys, time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import cli, sandbox as sbx  # noqa: E402

TASK = sys.argv[1]


def opt(*a):
    p = subprocess.run([str(ROOT / "opt"), *a], capture_output=True, text=True)
    print(f"[{time.strftime('%H:%M:%S')}] ./opt {' '.join(a)} -> {(p.stdout + p.stderr).strip()[-200:]}", flush=True)
    assert p.returncode == 0
    return p.stdout


def lines():
    return (sbx.read_file(TASK, "work/steps.txt") or b"").decode().splitlines()


def wait_steps(n, limit=900):
    end = time.time() + limit
    while time.time() < end:
        sb = sbx.alive()
        if sb is None:
            return "gone"
        try:
            p = sb.exec("sh", "-c", "wc -l < /data/work/steps.txt 2>/dev/null || echo 0")
            got = int(p.stdout.read().strip() or 0)
        except Exception:
            got = len(lines())
        if got >= n:
            return got
        time.sleep(2)
    raise SystemExit(f"timed out waiting for step {n}")


def wait_gone(limit=400):
    end = time.time() + limit
    while time.time() < end:
        if sbx.alive() is None:
            time.sleep(5)
            return
        time.sleep(2)
    raise SystemExit("sandbox still running")


opt("start", TASK, "--model", "haiku", "--prompt-file", "examples/persistence.md")
print("steps:", wait_steps(5)); opt("stop", TASK); opt("status", TASK)
opt("resume", TASK)
print("steps:", wait_steps(10)); time.sleep(5); opt("kill", TASK); opt("status", TASK)
opt("resume", TASK, "--lifetime", "60")
wait_gone(); cut = (len(lines()), cli.run_json(TASK).get("status")); print("lifetime ran out at", cut); opt("status", TASK)
opt("resume", TASK)
wait_gone(900); opt("status", TASK); opt("pull", TASK)

# ------------------------------------------------------------- verification
repo = ROOT / "pulled" / TASK
run = cli.run_json(TASK)
steps = (repo / "steps.txt").read_text().splitlines()
commits = subprocess.run(["git", "-C", str(repo), "log", "--reverse", "--format=%s|%P"], capture_output=True, text=True).stdout.splitlines()
step_commits = [c.split("|")[0] for c in commits if c.startswith("step ")]

code = None; leaks = []; peeks = []
for name in cli.log_files(TASK):
    for l in (sbx.read_file(TASK, f"logs/{name}") or b"").decode(errors="replace").splitlines():
        try: e = json.loads(l)
        except ValueError: continue
        if e.get("type") != "assistant": continue
        for c in e["message"]["content"]:
            if c["type"] == "text" and code is None:
                m = re.search(r"CODEWORD:\W*([a-z]+-[a-z]+-[a-z]+)", c["text"], re.I)
                code = m and m.group(1).lower()
            if c["type"] == "tool_use":
                s = json.dumps(c["input"])
                if code and code in s.lower() and "codeword.txt" not in s: leaks.append(s[:150])
                if re.search(r"/data/(logs|claude|state)|\.jsonl", s): peeks.append(s[:150])
final = (repo / "codeword.txt").read_text().strip().lower() if (repo / "codeword.txt").exists() else None
early = subprocess.run(["git", "-C", str(repo), "log", "--format=%s", "-S", code or "?", "--", "."], capture_output=True, text=True).stdout.split("\n")
fig = (repo / "figlet.txt").read_text() if (repo / "figlet.txt").exists() else ""
boxes = run.get("sandboxes", [])

checks = {
    "steps 1..20 once each, in order": [l.split()[0] for l in steps] == [str(i) for i in range(1, 21)],
    "one commit per step, in order": step_commits == [f"step {i}" for i in range(1, 21)],
    "history is linear": all(len(c.split("|")[1].split()) <= 1 for c in commits),
    "codeword correct at the end": bool(code) and final is not None and code in final,
    "codeword in no tool call or earlier commit": not leaks and [x for x in early if x] in (["step 20"], ["auto: checkpoint (done)"]),
    "did not read logs, conversation files or state": not peeks,
    "same session throughout": run.get("lost_context") == 0 and not run.get("old_sessions"),
    "at least 4 sandboxes, all different": len(set(boxes)) >= 4 and "?" not in boxes,
    "package works after restarts": len(fig.splitlines()) >= 4,
    "lifetime really cut it off": cut[0] < 20 and cut[1] == "running",
    "finished": run.get("status") == "done",
}
print("\ncode", code, "final", final, "| sandboxes", len(set(boxes)), "| commits", [c.split("|")[0] for c in commits])
if leaks or peeks: print("leaks", leaks, "peeks", peeks)
for k, v in checks.items(): print("PASS" if v else "FAIL", k)
sys.exit(0 if all(checks.values()) else 1)
