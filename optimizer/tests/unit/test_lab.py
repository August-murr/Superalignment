"""The lab's budget rules (control/lab.py), with the Dict and Modal faked."""
import contextlib
import time

import pytest

from control import lab


class FakeCall:
    def __init__(self, result=None):
        self.object_id = f"fc-{id(self)}"
        self.result = result

    def get(self, timeout=None):
        if self.result is None:
            raise TimeoutError()
        return self.result

    def cancel(self, terminate_containers=False):
        self.result = {"status": "cancelled"}


@pytest.fixture
def env(monkeypatch):
    state, calls = {}, {}

    class Fn:
        def __init__(self, name):
            self.name = name

        def spawn(self, *a):
            c = FakeCall()
            calls[c.object_id] = c
            return c

    class Vol:
        def batch_upload(self, force=False):
            class Up:
                def put_file(self, *a):
                    pass
            return contextlib.nullcontext(Up())

        def read_file(self, path):
            raise FileNotFoundError

    # GPU kinds are not deployed on this account; the budget rules are tested with their old rates
    monkeypatch.setitem(lab.KINDS, "T4", {"gpu": "T4", "cpu": 2, "memory": 12288,
                                          "rate": 0.000150 + 2 * 0.0000131 + 12 * 0.00000222})
    monkeypatch.setitem(lab.KINDS, "L4", {"gpu": "L4", "cpu": 2, "memory": 12288,
                                          "rate": 0.000206 + 2 * 0.0000131 + 12 * 0.00000222})
    monkeypatch.setattr(lab.sbx, "state", lambda: state)
    monkeypatch.setattr(lab, "account_month_cost", lambda: state.get("_acct"))
    monkeypatch.setattr(lab.names, "lab_volume", lambda: Vol())
    monkeypatch.setattr(lab.modal.Function, "from_name", lambda app, name: Fn(name))
    monkeypatch.setattr(lab.modal.FunctionCall, "from_id", lambda i: calls[i])
    return state, calls


def test_submit_reserves_and_settles(env):
    state, calls = env
    ok, text, jid = lab.submit("t", "L4", 1800, "python x.py", b"tar")
    assert ok, text
    j = state[f"labjob:{jid}"]
    rate = lab.KINDS["L4"]["rate"]
    assert j["reserved"] == pytest.approx(rate * (1800 + lab.BOOT_ALLOWANCE), abs=1e-4)
    assert lab.spent() == (0, pytest.approx(j["reserved"], abs=1e-4))
    calls[j["call_id"]].result = {"status": "ok", "rc": 0, "elapsed": 600}
    lab.settle_all()
    j = state[f"labjob:{jid}"]
    assert j["status"] == "ok"
    assert j["cost"] == pytest.approx(rate * (600 + lab.BOOT_ALLOWANCE), abs=1e-4)
    assert lab.spent()[1] == 0


def test_refusals(env):
    state, _ = env
    assert not lab.submit("t", "A100", 600, "x", b"")[0]                      # unknown kind
    assert not lab.submit("t", "L4", 7200, "x", b"")[0]                       # over max timeout
    assert not lab.submit("t", "L4", 600, "x", b"0" * (lab.MAX_UPLOAD + 1))[0]  # too big
    lab.set_policy(max_job_usd=0.2)
    ok, text, _ = lab.submit("t", "L4", 3600, "x", b"")
    assert not ok and "per-job" in text
    lab.set_policy(max_job_usd=3.0, cap_usd=1.0)
    assert lab.submit("t", "L4", 3000, "x", b"")[0]                           # ~$0.80 reserved
    ok, text, _ = lab.submit("t", "L4", 1200, "x", b"")                       # would pass $1
    assert not ok and "budget" in text
    lab.set_policy(cap_usd=20.0, max_concurrent=2)
    assert lab.submit("t", "T4", 600, "x", b"")[0]
    ok, text, _ = lab.submit("t", "T4", 600, "x", b"")
    assert not ok and "at once" in text


def test_dead_function_charged_in_full_and_overdue_cancelled(env):
    state, calls = env
    _, _, a = lab.submit("t", "T4", 600, "x", b"")
    _, _, b = lab.submit("t", "T4", 600, "x", b"")

    def boom(timeout=None):
        raise RuntimeError("container died")
    calls[state[f"labjob:{a}"]["call_id"]].get = boom
    lab.settle_all(now=time.time() + 600 + lab.OVERDUE_GRACE + 5)
    for jid in (a, b):
        j = state[f"labjob:{jid}"]
        assert j["status"] == "error" and j["cost"] == j["reserved"]


def test_cancel_charges_time_used(env):
    state, _ = env
    _, _, jid = lab.submit("t", "cpu", 1800, "x", b"")
    ok, _ = lab.cancel("t", jid)
    j = state[f"labjob:{jid}"]
    assert ok and j["status"] == "cancelled" and j["cost"] < j["reserved"]
    assert not lab.cancel("other-task", jid)[0]


def test_account_guard(env):
    state, _ = env
    state["_acct"] = 26.9
    ok, text, _ = lab.submit("t", "T4", 600, "x", b"")
    assert not ok and "account" in text
    state["_acct"] = 5.0
    assert lab.submit("t", "T4", 600, "x", b"")[0]


def test_guard_keeps_credit_for_the_sandbox(env):
    state, _ = env
    now = time.time()
    lab.set_policy(protect_until=now + 50 * 3600)
    assert lab.account_guard(now=now) == pytest.approx(30.0 - 0.20 * 50, abs=0.01)
    assert lab.account_guard(now=now + 50 * 3600) == 26.0   # at the deadline: the fixed guard
    state["_acct"] = 19.1
    ok, text, _ = lab.submit("t", "L4", 3600, "x", b"")       # 19.1 + 0.96 > 20.0
    assert not ok and "account" in text
