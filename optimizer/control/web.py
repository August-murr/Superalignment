"""Web endpoint on Modal.

POST /telegram  Telegram delivers your messages here (checked by a secret header and your chat ID).
POST /out       The sandbox sends Claude's messages here (checked by a token); the bot token stays here.

Telegram is for chat only: nothing here starts, stops or wakes a task.
"""
import hmac
import os
import time
from datetime import datetime, timezone

from fastapi import FastAPI, Header, HTTPException, Request

from . import messages, telegram
from . import sandbox as sbx


def current_task():
    """(task_id, task) messages go to: the active one, else the most recently changed."""
    tasks = [(k[5:], t) for k, t in sbx.state().items() if k.startswith("task:")]
    if not tasks:
        return None, None
    active = [x for x in tasks if x[1].get("desired") == "running"]
    return max(active or tasks, key=lambda x: x[1].get("changed_at", 0))


def same(a, b):
    return bool(a) and bool(b) and hmac.compare_digest(str(a), str(b))


def make_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.post("/telegram")
    async def from_telegram(request: Request, x_telegram_bot_api_secret_token: str = Header(None)):
        if not same(x_telegram_bot_api_secret_token, os.environ.get("TELEGRAM_WEBHOOK_SECRET")):
            raise HTTPException(403)
        upd = await request.json()
        msg = upd.get("message") or {}
        if not same((msg.get("chat") or {}).get("id"), os.environ.get("TELEGRAM_CHAT_ID")):
            return {"ok": True, "ignored": "not your chat"}
        text = telegram.format_in(msg)
        if not text:
            telegram.send("Only text messages reach the task for now.", reply_to=msg.get("message_id"))
            return {"ok": True}
        if text.strip() == "/start":
            telegram.send("Connected. Messages here go to the active task. It never waits for your answers, "
                          "and nothing you write here starts or stops a task: use the Codespace for that.")
            return {"ok": True}

        task_id, task = current_task()
        if not task_id:
            telegram.send("There is no task yet. Start one from the Codespace.")
            return {"ok": True}
        messages.queue_inbox(task_id, upd["update_id"], text, msg.get("date") or time.time())
        sb = sbx.alive()
        if sb and sb.get_tags().get("task") == task_id:
            messages.deliver_pending(task_id, sb)
            telegram.react(msg["message_id"], "👀")
        elif task.get("desired") == "running" and not sb and sbx.run_json(task_id).get("status") == "waiting":
            # It is blocked on your answer: this is the one case a message starts a sandbox.
            import modal
            try:
                sbx.launch(task_id, modal.Image.from_id(sbx.state()["image_id"]))  # hands the message over
                telegram.react(msg["message_id"], "👀")
            except modal.exception.AlreadyExistsError:
                pass  # another message just woke it; the tick hands this one over
        elif task.get("desired") == "running":
            telegram.react(msg["message_id"], "😴")
            run = sbx.run_json(task_id)
            if run.get("resume_at") and not sbx.state().get(f"explained:{task_id}:{run['resume_at']}"):
                when = datetime.fromtimestamp(run["resume_at"], timezone.utc).strftime("%H:%M UTC")
                telegram.send(f"[{task_id}] is asleep until about {when} to keep your usage reserve. "
                              "Your messages are kept and reach it then.")
                sbx.state()[f"explained:{task_id}:{run['resume_at']}"] = True
        else:
            telegram.send(f"[{task_id}] is {task.get('desired')}, so nothing is reading this now. It is kept, and "
                          f"reaches the task if you continue it from the Codespace: ./opt resume {task_id}",
                          reply_to=msg.get("message_id"))
        return {"ok": True}

    @app.post("/out")
    async def to_telegram(request: Request, authorization: str = Header(None)):
        if not same(authorization, f"Bearer {os.environ.get('RELAY_TOKEN')}"):
            raise HTTPException(403)
        m = await request.json()
        if not all(isinstance(m.get(k), str) for k in ("task", "kind", "text", "id")):
            raise HTTPException(400)
        if not os.environ.get("TELEGRAM_CHAT_ID"):
            print("no Telegram set up; message dropped:", m["text"][:300])
            return {"ok": True, "sent": False}
        sent = messages.send_once(m["task"], m)
        return {"ok": True, "sent": sent}

    # ---- the lab (control/lab.py). Only the sandbox's runner holds the relay token; Claude never sees it.
    from fastapi import Response
    from starlette.concurrency import run_in_threadpool

    from . import lab

    def lab_auth(authorization, task):
        if not same(authorization, f"Bearer {os.environ.get('RELAY_TOKEN')}"):
            raise HTTPException(403)
        if not lab.ID_RE.match(task or ""):
            raise HTTPException(400)

    @app.post("/lab/{task}/submit")
    async def lab_submit(task: str, request: Request, kind: str, timeout_s: int, cmd: str, label: str = "",
                         authorization: str = Header(None)):
        lab_auth(authorization, task)
        body = await request.body()
        ok, text, job_id = await run_in_threadpool(lab.submit, task, kind, timeout_s, cmd, body, label)
        return {"ok": ok, "text": text, "job_id": job_id}

    @app.get("/lab/{task}/status")
    def lab_status(task: str, job_id: str = "", authorization: str = Header(None)):
        lab_auth(authorization, task)
        ok, text, st = lab.status(task, job_id or None)
        running = [i for i, j in lab.jobs(task).items() if j.get("status") not in lab.ENDED]
        return {"ok": ok, "text": text, "status": st, "running": running}

    @app.get("/lab/{task}/log")
    def lab_log(task: str, job_id: str, nbytes: int = 4000, authorization: str = Header(None)):
        lab_auth(authorization, task)
        ok, text = lab.log_tail(task, job_id, max(100, min(nbytes, 50000)))
        return {"ok": ok, "text": text}

    @app.post("/lab/{task}/cancel")
    def lab_cancel(task: str, job_id: str, authorization: str = Header(None)):
        lab_auth(authorization, task)
        ok, text = lab.cancel(task, job_id)
        return {"ok": ok, "text": text}

    @app.get("/lab/{task}/fetch")
    def lab_fetch(task: str, job_id: str, authorization: str = Header(None)):
        lab_auth(authorization, task)
        data, text = lab.fetch(task, job_id)
        if data is None:
            raise HTTPException(404, text)
        return Response(content=data, media_type="application/gzip", headers={"X-Lab-Note": text})

    @app.get("/lab/{task}/budget")
    def lab_budget(task: str, authorization: str = Header(None)):
        lab_auth(authorization, task)
        return {"ok": True, "text": lab.budget_text(task)}

    # ---- AAR runs (control/aar.py), same access rule as the lab
    import base64

    from . import aar

    def active_runs(task):
        return [i for i, r in aar.runs(task).items() if r.get("status") not in aar.ENDED]

    @app.post("/aar/{task}/start")
    async def aar_start(task: str, request: Request, authorization: str = Header(None)):
        lab_auth(authorization, task)
        b = await request.json()
        try:
            tar = base64.b64decode(b.get("tar_b64") or "")
        except ValueError:
            raise HTTPException(400)
        ok, text, run_id = await run_in_threadpool(
            aar.start, task, tar, str(b.get("task") or ""), str(b.get("resources") or ""),
            float(b.get("minutes") or 60), str(b.get("model") or ""), str(b.get("label") or ""),
            b.get("max_usage_points"), b.get("cpu"), b.get("memory"), b.get("grants") or ())
        return {"ok": ok, "text": text, "run_id": run_id, "running": active_runs(task)}

    @app.get("/aar/{task}/status")
    def aar_status(task: str, run_id: str = "", authorization: str = Header(None)):
        lab_auth(authorization, task)
        ok, text, st = aar.status(task, run_id or None)
        return {"ok": ok, "text": text, "status": st, "running": active_runs(task)}

    @app.get("/aar/{task}/tail")
    def aar_tail(task: str, run_id: str, what: str = "log", nbytes: int = 4000, authorization: str = Header(None)):
        lab_auth(authorization, task)
        rel = {"log": "logs/launcher.log", "runner": "logs/runner.log", "messages": "messages/outbox.jsonl",
               "usage": "logs/usage.jsonl", "result": "result.json"}.get(what)
        if not rel:
            raise HTTPException(400)
        ok, text = aar.tail(task, run_id, rel, max(100, min(nbytes, 200000)))
        return {"ok": ok, "text": text}

    @app.post("/aar/{task}/send")
    async def aar_send(task: str, request: Request, authorization: str = Header(None)):
        lab_auth(authorization, task)
        b = await request.json()
        ok, text = await run_in_threadpool(aar.send, task, str(b.get("run_id") or ""), str(b.get("text") or ""))
        return {"ok": ok, "text": text}

    @app.post("/aar/{task}/stop")
    def aar_stop(task: str, run_id: str, why: str = "", hard: bool = False, authorization: str = Header(None)):
        lab_auth(authorization, task)
        ok, text = aar.stop(task, run_id, why or "no reason given", hard)
        return {"ok": ok, "text": text}

    @app.get("/aar/{task}/fetch")
    def aar_fetch(task: str, run_id: str, authorization: str = Header(None)):
        lab_auth(authorization, task)
        data, text = aar.fetch(task, run_id)
        if data is None:
            raise HTTPException(404, text)
        return Response(content=data, media_type="application/gzip", headers={"X-Lab-Note": text})

    return app
