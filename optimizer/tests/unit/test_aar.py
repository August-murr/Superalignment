"""AAR runs (control/aar.py) and the usage reader (runtime/usage.py), with the Dict and Modal faked."""
import contextlib
import json
import sys
import time
from pathlib import Path

import pytest

from control import aar, lab

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runtime"))
import usage  # noqa: E402


class FakeSandbox:
    alive = {}

    def __init__(self, sid):
        self.object_id = sid
        self.written = {}

    def poll(self):
        return None if FakeSandbox.alive.get(self.object_id) else 0

    class _FS:
        def __init__(self, sb):
            self.sb = sb

        def write_text(self, text, path):
            self.sb.written[path] = text

    @property
    def filesystem(self):
        return FakeSandbox._FS(self)

    def terminate(self):
        FakeSandbox.alive[self.object_id] = False


@pytest.fixture
def env(monkeypatch):
    state, files, boxes = {"aar_image_id": "im-1"}, {}, {}

    class Vol:
        def batch_upload(self, force=False):
            class Up:
                def put_file(self, src, path):
                    files[path.lstrip("/")] = src.read()
            return contextlib.nullcontext(Up())

        def read_file(self, path):
            if path not in files:
                raise FileNotFoundError
            return [files[path]]

        def with_mount_options(self, **kw):
            return self

    def create(*a, **kw):
        sb = FakeSandbox(f"sb-{len(boxes) + 1}")
        FakeSandbox.alive[sb.object_id] = True
        boxes[sb.object_id] = (sb, kw)
        return sb

    monkeypatch.setattr(aar.sbx, "state", lambda: state)
    monkeypatch.setattr(aar.sbx, "reserve", lambda: {"five_hour": 0.9, "seven_day": 0.7})
    monkeypatch.setattr(lab, "account_month_cost", lambda: state.get("_acct"))
    monkeypatch.setattr(aar.names, "aar_volume", lambda: Vol())
    monkeypatch.setattr(aar.modal.App, "lookup", lambda *a, **k: None)
    monkeypatch.setattr(aar.modal.Image, "from_id", lambda i: i)
    monkeypatch.setattr(aar.modal.Secret, "from_name", lambda n: n)
    monkeypatch.setattr(aar.modal.Sandbox, "create", create)
    monkeypatch.setattr(aar.modal.Sandbox, "from_id", lambda i: boxes[i][0])
    return state, files, boxes


def test_start_reserves_writes_spec_and_settles_from_wall_time(env):
    state, files, boxes = env
    ok, text, rid = aar.start("opt", b"tar", "Do research.", "Only the plan.", 30, model="sonnet", label="x")
    assert ok, text
    r = state[f"aarrun:{rid}"]
    rate = aar.rate(1.0, 2048)
    assert r["reserved"] == pytest.approx(rate * (30 * 60 + aar.BOOT_ALLOWANCE), abs=1e-4)
    spec = json.loads(files[f"opt/{rid}/spec.json"])
    assert spec["reserve"] == {"five_hour": 0.9, "seven_day": 0.7} and spec["model"] == "sonnet"
    assert files[f"opt/{rid}/task.md"] == b"Do research."
    sb, kw = boxes[r["sandbox_id"]]
    assert kw["secrets"] == [aar.names.CLAUDE_SECRET]  # the token only: no relay, no Telegram
    assert lab.spent() == (0, pytest.approx(r["reserved"], abs=1e-4))
    # the AAR claims it ran for 1 second; the cost comes from our own clock, not its file
    files[f"opt/{rid}/result.json"] = json.dumps({"status": "done", "elapsed": 1, "reason": "ok"}).encode()
    FakeSandbox.alive[sb.object_id] = False
    aar.settle_all(now=r["created"] + 600)
    r = state[f"aarrun:{rid}"]
    assert r["status"] == "done"
    assert r["cost"] == pytest.approx(rate * (600 + aar.BOOT_ALLOWANCE), abs=1e-4)
    assert lab.spent() == (pytest.approx(r["cost"], abs=1e-4), 0)


def test_runs_and_lab_jobs_share_one_budget(env):
    state, _, _ = env
    lab.set_policy(cap_usd=0.5)
    ok, text, _ = aar.start("opt", b"tar", "t", "", 120)   # ~$0.39
    assert ok, text
    ok, text, _ = aar.start("opt", b"tar", "t", "", 60)    # would pass $0.50
    assert not ok and "budget" in text


def test_limits_on_concurrency_and_minutes(env):
    aar.set_policy(max_concurrent=1, max_minutes=60)
    assert not aar.start("opt", b"tar", "t", "", 61)[0]
    assert aar.start("opt", b"tar", "t", "", 10)[0]
    ok, text, _ = aar.start("opt", b"tar", "t", "", 10)
    assert not ok and "at once" in text


def test_account_guard_refuses(env):
    state, _, _ = env
    state["_acct"] = 25.9
    ok, text, _ = aar.start("opt", b"tar", "t", "", 60)
    assert not ok and "account" in text


def test_sandbox_lost_without_result_is_an_error_charged_its_time(env):
    state, files, boxes = env
    ok, _, rid = aar.start("opt", b"tar", "t", "", 60)
    r = state[f"aarrun:{rid}"]
    FakeSandbox.alive[r["sandbox_id"]] = False
    aar.settle_all(now=r["created"] + 300)
    r = state[f"aarrun:{rid}"]
    assert r["status"] == "error" and r["cost"] > 0


def test_orphans_are_stopped_when_the_task_is_not_wanted(env):
    state, _, boxes = env
    state["task:opt"] = {"desired": "stopped"}
    ok, _, rid = aar.start("opt", b"tar", "t", "", 60)
    out = aar.kill_orphans()
    sb, _ = boxes[state[f"aarrun:{rid}"]["sandbox_id"]]
    assert rid in out and "/run/aar-stop" in sb.written


def test_send_reaches_the_runs_inbox(env):
    state, _, boxes = env
    ok, _, rid = aar.start("opt", b"tar", "t", "", 60)
    ok, text = aar.send("opt", rid, "use the APART data")
    sb, _ = boxes[state[f"aarrun:{rid}"]["sandbox_id"]]
    assert ok and any(p.startswith("/aar/messages/inbox/") for p in sb.written)


# ---------------------------------------------------------------- usage reader

def test_usage_endpoint_percent_is_converted():
    w = usage.parse_endpoint({"five_hour": {"utilization": 37.0, "resets_at": "2026-12-09T20:00:00+00:00"},
                              "seven_day": {"utilization": 1.0, "resets_at": None}})
    assert w["five_hour"]["utilization"] == pytest.approx(0.37)
    assert w["seven_day"]["utilization"] == pytest.approx(0.01)   # 1.0 means 1%, not 100%
    assert w["five_hour"]["resetsAt"] == pytest.approx(1796846400)


def test_usage_from_stream_rate_limit_event():
    lines = [json.dumps({"type": "system"}),
             json.dumps({"type": "rate_limit_event", "rate_limit_info": {"status": "allowed", "unifiedWindows": {
                 "five_hour": {"utilization": 0.42, "resetsAt": 1765310400},
                 "seven_day": {"utilization": 0.11, "resetsAt": 1765800000}}}}),
             "not json"]
    w = usage.parse_stream(lines)
    assert w["five_hour"]["utilization"] == pytest.approx(0.42) and w["seven_day"]["utilization"] == pytest.approx(0.11)


def test_usage_describe_mentions_pause_points():
    text = usage.describe({"five_hour": {"utilization": 0.5, "resetsAt": time.time()}}, {"five_hour": 0.9})
    assert "50% used" in text and "pause point 90%" in text


def test_grants_only_when_allowed_for_aar_and_asked_for(env):
    state, files, boxes = env
    state.update(grants=["KAGGLE_API_TOKEN", "OTHER_KEY"], aar_grants=["KAGGLE_API_TOKEN"])
    ok, text, _ = aar.start("opt", b"tar", "t", "", 10, grants=["OTHER_KEY"])
    assert not ok and "OTHER_KEY" in text
    ok, _, plain = aar.start("opt", b"tar", "t", "", 10)
    ok, _, rid = aar.start("opt", b"tar", "t", "", 10, grants=["KAGGLE_API_TOKEN"])
    secrets = lambda i: boxes[state[f"aarrun:{i}"]["sandbox_id"]][1]["secrets"]
    assert secrets(plain) == [aar.names.CLAUDE_SECRET]
    assert secrets(rid) == [aar.names.CLAUDE_SECRET, aar.names.grant_secret("KAGGLE_API_TOKEN")]
    assert json.loads(files[f"opt/{rid}/spec.json"])["grants"] == ["KAGGLE_API_TOKEN"]
