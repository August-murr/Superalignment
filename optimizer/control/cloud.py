"""The part that lives on Modal. Deployed by ./opt setup.

- tick: every 5 minutes, restarts the active task when due and sends leftover messages.
- web: Telegram webhook, the sandbox's message relay, and the lab's endpoints (control/lab.py).
- lab_cpu: runs one lab job (control/lab_worker.py). No GPU functions on this account.
"""
import modal

from . import image as names

app = modal.App(names.APP)

base = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install("modal==1.6.4", "fastapi[standard]")
    .add_local_python_source("control")
)
# Always exists: ./opt setup creates it empty, ./opt telegram fills it in.
telegram_secret = modal.Secret.from_name(names.TELEGRAM_SECRET)


@app.function(image=base, schedule=modal.Cron("*/5 * * * *"), timeout=240, cpu=0.25, memory=256,
              secrets=[telegram_secret])
def tick():
    from .tick import run_once

    run_once()


@app.function(image=base, timeout=300, cpu=0.5, memory=1024, secrets=[telegram_secret])
@modal.concurrent(max_inputs=20)
@modal.asgi_app()
def web():
    from .web import make_app

    return make_app()


# ------------------------------------------------------------------ the lab
from .lab import KINDS, MAX_TIMEOUT_HARD  # noqa: E402

lab_image = names.lab_image()
lab_volume = names.lab_volume()


def _run(task, job_id, cmd, timeout_s):
    from .lab_worker import run_job

    return run_job(task, job_id, cmd, timeout_s, commit=lab_volume.commit, reload=lab_volume.reload)


def _opts(kind):
    k = KINDS[kind]
    return dict(image=lab_image, gpu=k["gpu"], cpu=k["cpu"], memory=k["memory"], volumes={"/lab": lab_volume},
                timeout=MAX_TIMEOUT_HARD + 600, retries=0, max_containers=3)


# No GPU functions: Modal refuses them without a payment method, and Modal credit is kept for
# sandboxes. GPU work should use free sources.


@app.function(**_opts("cpu"))
def lab_cpu(task: str, job_id: str, cmd: str, timeout_s: int):
    return _run(task, job_id, cmd, timeout_s)
