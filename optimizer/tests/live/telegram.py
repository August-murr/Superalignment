"""Two Phase 3 checks, run separately:
  grant  - a key granted with ./opt grant reaches a running task
  asleep - a "no" (and a "stop") sent while the task sleeps for usage arrives once on restart
Replies are simulated by posting Telegram-shaped updates to the real webhook from a helper sandbox.
Usage: .venv/bin/python tests/live/telegram.py grant|asleep <task>"""
import hashlib, json, secrets, subprocess, sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
from control import cli, image as names, sandbox as sbx  # noqa: E402
import modal  # noqa: E402

MODE, T = sys.argv[1], sys.argv[2]
checks = {}
def say(*a): print(time.strftime("[%H:%M:%S]"), *a, flush=True)
def opt(*a, stdin=None):
    p = subprocess.run([str(ROOT / "opt"), *a], capture_output=True, text=True, input=stdin)
    say("./opt", *a[:2], "->", (p.stdout + p.stderr).strip()[:160]); assert p.returncode == 0
def until(cond, limit, what, every=5):
    end = time.time() + limit
    while time.time() < end:
        v = cond()
        if v: return v
        time.sleep(every)
    raise SystemExit(f"timed out: {what}")
def msgs():
    out = []
    for l in (sbx.read_file(T, "logs/messages.jsonl") or b"").decode().splitlines():
        try: out.append(json.loads(l))
        except ValueError: pass
    return out
asks = lambda: [m for m in msgs() if m.get("direction") == "out" and m.get("kind") == "ask"]
lines = lambda f: (sbx.read_file(T, f"work/{f}") or b"").decode().splitlines()
mine = lambda: (lambda sb: sb if sb and sb.get_tags().get("task") == T else None)(sbx.alive())
finished = lambda: cli.run_json(T).get("status") in ("done", "stalled", "crashed") and mine() is None
def commits():
    sb = mine()
    if not sb: return -1
    p = sb.exec("git", "-C", "/data/work", "-c", "safe.directory=*", "rev-list", "--count", "HEAD")
    n = p.stdout.read().strip(); p.wait(); return int(n or -1)

PROMPT = """Two ideas, A and B.
- A: 8 steps. Step N: run `sleep 10`, append a line `A N` to a.txt, commit `A step N`. One command per step.
- B: needs the environment variable TEST_API_KEY, which you don't have. Ask the user for it once, with agentctl ask,
  right at the start, then work on A. If you get it, B is: write the sha256 hex digest of the value to b.txt with
  `printf %s "$TEST_API_KEY" | sha256sum | cut -d' ' -f1 > b.txt` (never print the key) and commit `B done`.
  If the user says no, drop B.
When A is done and B is done or refused, run agentctl done."""

if MODE == "grant":
    opt("start", T, "--model", "haiku", "--prompt", PROMPT)
    until(asks, 300, "ask sent")
    c0 = commits(); time.sleep(45); c1 = commits()
    say("commits when asked:", c0, "| 45s later, no answer:", c1)
    checks["kept working after asking, no answer"] = c1 > c0 > 0
    key = secrets.token_hex(16)
    opt("grant", "TEST_API_KEY", "--stdin", stdin=key + "\n")
    until(finished, 900, "finish")
    opt("grant", "TEST_API_KEY", "--remove")
    checks["B done with the key granted mid-run"] = lines("b.txt") == [hashlib.sha256(key.encode()).hexdigest()]
    checks["A complete"] = lines("a.txt") == [f"A {i}" for i in range(1, 9)]
    checks["asked once"] = len(asks()) == 1
    stored = [n for n in ["logs/messages.jsonl", "work/PROGRESS.md", "work/a.txt"] + [f"logs/{x}" for x in cli.log_files(T)]
              if key.encode() in (sbx.read_file(T, n) or b"")]
    checks["key never printed or stored"] = not stored
    checks["finished"] = cli.run_json(T)["status"] == "done"

elif MODE == "asleep":
    helper = modal.Sandbox.create(app=modal.App.lookup(names.APP), image=modal.Image.debian_slim(python_version="3.12"),
                                  timeout=1800, cpu=0.25, memory=256,
                                  secrets=[modal.Secret.from_name(names.TELEGRAM_SECRET), modal.Secret.from_name(names.RELAY_SECRET)])
    seq = [int(time.time())]
    def user_says(text):
        seq[0] += 1
        upd = {"update_id": seq[0], "message": {"message_id": 1, "date": int(time.time()), "text": text, "chat": {"id": 0, "type": "private"}}}
        code = ("import json,os,urllib.request;u=json.loads(os.environ['U']);u['message']['chat']['id']=int(os.environ['TELEGRAM_CHAT_ID']);"
                "r=urllib.request.Request(os.environ['RELAY_URL'].rsplit('/',1)[0]+'/telegram',data=json.dumps(u).encode(),"
                "headers={'Content-Type':'application/json','X-Telegram-Bot-Api-Secret-Token':os.environ['TELEGRAM_WEBHOOK_SECRET']});"
                "print(urllib.request.urlopen(r,timeout=60).read().decode())")
        p = helper.exec("env", f"U={json.dumps(upd)}", "python3", "-c", code); out = p.stdout.read(); p.wait()
        say("you (simulated):", repr(text), "->", out.strip()[:60])
    try:
        opt("start", T, "--model", "haiku", "--fake-limit", "after=14,reset=90", "--prompt", PROMPT)
        until(asks, 300, "ask sent")
        r = until(lambda: (lambda r: r if r.get("status") == "paused" else None)(cli.run_json(T)), 600, "pause")
        until(lambda: mine() is None, 120, "asleep")
        a_before = len(lines("a.txt")); say("asleep after A step", a_before)
        checks["paused partway, before A was done"] = 0 < a_before < 8
        user_says("No, you won't get that key. Drop idea B.")
        user_says("stop")
        queued = [k for k in sbx.state().keys() if k.startswith(f"inbox:{T}:")]
        checks["both messages queued while asleep, nothing started"] = len(queued) == 2 and mine() is None
        until(mine, r["resume_at"] - time.time() + 60 + 400, "automatic restart", 10)
        say("restarted by the scheduler")
        until(finished, 900, "finish")
    finally:
        helper.terminate()
    got = [m["text"] for m in msgs() if m.get("direction") == "in"]
    checks["each message delivered exactly once"] = sorted(got) == sorted(["No, you won't get that key. Drop idea B.", "stop"])
    checks["nothing left queued"] = not [k for k in sbx.state().keys() if k.startswith(f"inbox:{T}:")]
    checks["'stop' on Telegram didn't stop it"] = cli.run_json(T)["status"] == "done"
    checks["B dropped and not asked again"] = not lines("b.txt") and len(asks()) == 1
    checks["A finished after the restart"] = lines("a.txt") == [f"A {i}" for i in range(1, 9)]

say("result:", cli.run_json(T).get("reason"))
for k, v in checks.items(): print("PASS" if v else "FAIL", k)
sys.exit(0 if checks and all(checks.values()) else 1)
