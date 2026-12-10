import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from control.decide import decide, RESTART_SLACK  # noqa: E402

NOW = 1_800_000_000
ON = {"desired": "running"}


def act(task=ON, run=None, alive=False):
    return decide(task, run or {}, NOW, alive)[0]


def test_not_wanted_or_alive_does_nothing():
    assert act({"desired": "stopped"}, {"status": "paused", "resume_at": NOW - 999}) == "nothing"
    assert act({"desired": "held"}) == "nothing"
    assert act(run={"status": "running"}, alive=True) == "nothing"


def test_finished_tasks_stay_finished():
    assert act(run={"status": "done"}) == "nothing"
    assert act(run={"status": "stalled"}) == "nothing"


def test_waits_until_shortly_after_reset():
    assert act(run={"status": "paused", "resume_at": NOW + 600}) == "wait"
    assert act(run={"status": "limited", "resume_at": NOW - RESTART_SLACK + 5}) == "wait"
    assert act(run={"status": "paused", "resume_at": NOW - RESTART_SLACK - 1}) == "start"


def test_unknown_reset_waits_30_minutes_from_last_update():
    assert act(run={"status": "limited", "updated_at": NOW - 600}) == "wait"
    assert act(run={"status": "limited", "updated_at": NOW - 1900}) == "start"


def test_restarts_after_loss_crash_and_lifetime():
    for st in ("running", "crashed", "yielded", None, "stopped"):
        assert act(run={"status": st} if st else {}) == "start", st


def test_holds_after_too_many_automatic_starts():
    task = {"desired": "running", "auto_starts": [NOW - 100, NOW - 1000, NOW - 2000]}
    assert act(task, {"status": "crashed"}) == "hold"
    task = {"desired": "running", "auto_starts": [NOW - 100, NOW - 4000, NOW - 9000]}
    assert act(task, {"status": "crashed"}) == "start"


def test_waiting_starts_only_when_you_replied():
    assert act(run={"status": "waiting"}) == "wait"
    assert decide(ON, {"status": "waiting"}, NOW, False, has_messages=True)[0] == "start"
    assert decide(ON, {"status": "waiting"}, NOW, True, has_messages=True)[0] == "nothing"


def test_resting_waits_until_its_time_or_a_message():
    run = {"status": "resting", "resume_at": NOW + 3600}
    assert act(run=run) == "wait"
    assert decide(ON, run, NOW, False, has_messages=True) == ("start", "you wrote to it")
    assert act(run={"status": "resting", "resume_at": NOW - RESTART_SLACK - 1}) == "start"
