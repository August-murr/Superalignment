"""Checks the web endpoint's access rules, from a throwaway sandbox holding the real secrets.
Sends you one test message on Telegram."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from control import cli, image as names  # noqa: E402,F401
import modal  # noqa: E402

INSIDE = r'''
import json, os, time, urllib.request, urllib.error
base = os.environ["RELAY_URL"].rsplit("/", 1)[0]
def post(path, body, headers={}):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", **headers})
    try:
        with urllib.request.urlopen(req, timeout=60) as r: return r.status, json.load(r)
    except urllib.error.HTTPError as e: return e.code, None
ok = lambda name, v: print("PASS" if v else "FAIL", name, flush=True)
upd = lambda chat: {"update_id": 1, "message": {"message_id": 1, "date": int(time.time()), "chat": {"id": chat, "type": "private"}, "text": "from a stranger"}}
H = {"X-Telegram-Bot-Api-Secret-Token": os.environ["TELEGRAM_WEBHOOK_SECRET"]}
ok("webhook without secret header is refused", post("/telegram", upd(1))[0] == 403)
ok("webhook with wrong secret is refused", post("/telegram", upd(1), {"X-Telegram-Bot-Api-Secret-Token": "nope"})[0] == 403)
s, b = post("/telegram", upd(123456789), H)
ok("message from another chat is ignored", s == 200 and b.get("ignored") == "not your chat")
m = {"task": "endpoint-check", "kind": "say", "text": "Test message from the endpoint check. No need to reply.", "id": f"check-{time.time_ns()}"}
ok("relay without token is refused", post("/out", m)[0] == 403)
ok("relay with wrong token is refused", post("/out", m, {"Authorization": "Bearer nope"})[0] == 403)
s, b = post("/out", m, {"Authorization": "Bearer " + os.environ["RELAY_TOKEN"]})
ok("relay with token sends to Telegram", s == 200 and b["sent"] is True)
s, b = post("/out", m, {"Authorization": "Bearer " + os.environ["RELAY_TOKEN"]})
ok("same message twice is sent once", s == 200 and b["sent"] is False)
'''
app = modal.App.lookup(names.APP, create_if_missing=True)
sb = modal.Sandbox.create(app=app, image=modal.Image.debian_slim(python_version="3.12"), timeout=300, cpu=0.25, memory=256,
                          secrets=[modal.Secret.from_name(names.TELEGRAM_SECRET), modal.Secret.from_name(names.RELAY_SECRET)])
try:
    p = sb.exec("python3", "-c", INSIDE); out = p.stdout.read(); err = p.stderr.read(); rc = p.wait()
    print(out, err[-800:])
finally:
    sb.terminate()
sys.exit(1 if rc or "FAIL" in out else 0)
