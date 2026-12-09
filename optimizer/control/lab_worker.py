"""Runs one lab job inside a lab function's container (see lab.py and cloud.py).

The job's files are at /lab/jobs/<task>/<id>/: in.tar.gz (the agent's directory), in/ (unpacked,
the working directory), out/ (results to fetch), log.txt, result.json. /lab/shared/<task>/ keeps
files between jobs (models, adapters, datasets); /lab/hf is the Hugging Face cache.
"""
import json
import os
import pwd
import signal
import subprocess
import tarfile
import time


def run_job(task, job_id, cmd, timeout_s, commit, reload=None):
    """Always returns a result dict, even when something here fails."""
    started = time.time()
    try:
        return _run_job(task, job_id, cmd, timeout_s, commit, reload)
    except Exception as e:
        try:
            with open(f"/lab/jobs/{task}/{job_id}/log.txt", "a") as f:
                f.write(f"\n=== the lab could not run the job: {type(e).__name__}: {e} ===\n")
            commit()
        except Exception:
            pass
        return {"status": "error", "rc": None, "elapsed": time.time() - started, "attempts": 1,
                "error": f"{type(e).__name__}: {e}"[:300]}


def _run_job(task, job_id, cmd, timeout_s, commit, reload):
    base = f"/lab/jobs/{task}/{job_id}"
    if reload and not os.path.exists(f"{base}/in.tar.gz"):
        reload()  # a warm container still sees the volume as it was when it started
    shared = f"/lab/shared/{task}"
    for d in (f"{base}/out", shared, "/lab/hf"):
        os.makedirs(d, exist_ok=True)
    # a preempted job starts again from the top; keep what the first attempt measured
    prev = {}
    try:
        with open(f"{base}/result.json") as f:
            prev = json.load(f)
    except (OSError, ValueError):
        pass
    attempts = int(prev.get("attempts", 0)) + 1
    spent_before = float(prev.get("elapsed", 0))
    started = time.time()

    def save(status, rc=None):
        with open(f"{base}/result.json", "w") as f:
            json.dump({"status": status, "rc": rc, "attempts": attempts, "started": started,
                       "elapsed": spent_before + time.time() - started}, f)
        commit()

    save("running")
    if not os.path.isdir(f"{base}/in"):
        with tarfile.open(f"{base}/in.tar.gz") as t:
            t.extractall(f"{base}/in", filter="data")
    # The job runs as an unprivileged user without the container's Modal settings: it must not reach
    # the Modal API (that would get around the lab budget), nor read them from /proc/1/environ.
    user = pwd.getpwnam("job")
    for root, dirs, files in os.walk(base):
        for n in [root] + [os.path.join(root, x) for x in dirs + files]:
            try:
                os.lchown(n, user.pw_uid, user.pw_gid)
            except OSError:
                pass
    for d in ("/lab", "/lab/shared", shared, "/lab/hf", "/lab/hf/hub", "/lab/hf/xet"):  # shared, made by root
        if os.path.isdir(d) and os.stat(d).st_uid != user.pw_uid:
            try:
                os.chown(d, user.pw_uid, user.pw_gid)
            except OSError:
                pass
    env = {k: v for k, v in os.environ.items() if not k.startswith("MODAL_")}
    # Modal's own client lives in /pkg, which the job user can't read: keep it off the path
    pp = [x for x in env.pop("PYTHONPATH", "").split(":") if x and not x.startswith("/pkg")]
    if pp:
        env["PYTHONPATH"] = ":".join(pp)
    env = {**env, "HOME": user.pw_dir, "USER": "job", "JOB_ID": job_id, "JOB_DIR": base, "OUT_DIR": f"{base}/out", "SHARED_DIR": shared,
           "HF_HOME": "/lab/hf"}
    left = max(60, timeout_s - spent_before)
    with open(f"{base}/log.txt", "ab") as log:
        if attempts > 1:
            log.write(f"\n=== restarted (attempt {attempts}; the container was preempted) ===\n".encode())
        p = subprocess.Popen(["bash", "-c", cmd], cwd=f"{base}/in", env=env, stdout=log,
                             stderr=subprocess.STDOUT, start_new_session=True,
                             user=user.pw_uid, group=user.pw_gid, extra_groups=[])
        try:
            rc = p.wait(timeout=left)
            status = "ok" if rc == 0 else "failed"
        except subprocess.TimeoutExpired:
            for sig, wait in ((signal.SIGTERM, 20), (signal.SIGKILL, 10)):
                try:
                    os.killpg(p.pid, sig)
                    p.wait(wait)
                    break
                except (ProcessLookupError, subprocess.TimeoutExpired):
                    pass
            log.write(f"\n=== stopped: timeout of {timeout_s // 60} min reached ===\n".encode())
            rc, status = None, "timeout"
    save(status, rc)
    return {"status": status, "rc": rc, "elapsed": spent_before + time.time() - started, "attempts": attempts}
