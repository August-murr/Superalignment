"""Checks the runner's repair code in a throwaway sandbox (no volume, no Claude calls)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from control import cli, image as names  # noqa: E402,F401
import modal  # noqa: E402

INSIDE = r'''
import sys, os, glob, subprocess, json
sys.path.insert(0, "/opt/runtime")
os.environ["CLAUDE_CODE_OAUTH_TOKEN"] = "unused"
import runner as r
ok = lambda name, v: print("PASS" if v else "FAIL", name)
r.prepare_dirs(); assert r.prepare_git() is None
for i in range(3):
    r.as_agent(["bash", "-c", f"echo {i} > f{i} && git add -A && git commit -qm c{i}"])
R = r.Runner.__new__(r.Runner); R.backup()
ok("backup written", len(glob.glob("/data/backups/*.bundle")) == 1)

open("/data/work/.git/index.lock", "w").close(); os.makedirs("/data/work/.git/refs/heads", exist_ok=True)
open("/data/work/.git/refs/heads/main.lock", "w").close()
r.prepare_git()
r.as_agent(["bash", "-c", "echo x > x && git add -A && git commit -qm after-lock"])
ok("stale locks removed, commits work", "after-lock" in r.git("log", "--format=%s").stdout)

head = r.git("rev-parse", "HEAD").stdout.strip()
obj = f"/data/work/.git/objects/{head[:2]}/{head[2:]}"; os.chmod(obj, 0o644); open(obj, "w").close()
note = r.prepare_git()
ok("damaged git restored from backup", bool(note) and "restored" in note)
ok("history back to the backup", "c2" in r.git("log", "--format=%s").stdout and r.git("fsck").returncode == 0)
ok("working files untouched", os.path.exists("/data/work/x"))
ok("can commit afterwards", r.as_agent(["bash", "-c", "git add -A && git commit -qm again"]).returncode == 0)

d = "/data/claude/projects/p"; os.makedirs(d); p = d + "/S.jsonl"
open(p, "w").write('{"a":1}\n{"b":2}\n{"c":"ha'); r.prepare_transcript("S")
ok("half-written line cut", open(p).read() == '{"a":1}\n{"b":2}\n')
open(p, "w").write('{"a":1}\n{"b":2}'); r.prepare_transcript("S")
ok("complete last line kept", open(p).read() == '{"a":1}\n{"b":2}\n')
open(p, "w").write('{"a'); ok("unusable conversation reported as missing", r.prepare_transcript("S") is None)
ok("no conversation reported as missing", r.prepare_transcript("T") is None)
ok("install rejects anything but names", r.apt_install(["a; id"])[0] == 2 and r.apt_install(["-o=x"])[0] == 2 and r.apt_install([])[0] == 2)
'''
app = modal.App.lookup(names.APP, create_if_missing=True)
sb = modal.Sandbox.create(app=app, image=names.sandbox_image(), cpu=0.5, memory=512, timeout=300)
try:
    p = sb.exec("python3", "-c", INSIDE)
    out = p.stdout.read(); err = p.stderr.read()
    rc = p.wait(); print(out, err[-1500:])
finally:
    sb.terminate()
sys.exit(1 if rc or "FAIL" in out else 0)
