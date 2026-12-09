import json, sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runtime"))
import limits  # noqa: E402

REAL = json.loads((Path(__file__).parent / "fixtures/rate_limit_event.json").read_text())["rate_limit_info"]
NOW = 1795600000


def with_use(five=None, week=None):
    info = json.loads(json.dumps(REAL))
    if five is not None: info["unifiedWindows"]["five_hour"]["utilization"] = five
    if week is not None: info["unifiedWindows"]["seven_day"]["utilization"] = week
    return info


def test_real_event_under_reserve_keeps_going():
    assert limits.check(REAL, now=NOW) is None


def test_five_hour_reserve_pauses_until_its_reset():
    v = limits.check(with_use(five=0.70), now=NOW)
    assert v["status"] == "paused" and v["resume_at"] == 1795615800 and "5-hour usage at 70%" in v["reason"]


def test_weekly_reserve_waits_for_weekly_reset():
    v = limits.check(with_use(week=0.81), now=NOW)
    assert v["resume_at"] == 1796130000 and "weekly" in v["reason"]


def test_both_hit_waits_for_the_later_reset():
    assert limits.check(with_use(five=0.9, week=0.9), now=NOW)["resume_at"] == 1796130000


def test_custom_reserve():
    assert limits.check(with_use(five=0.5), {"five_hour": 0.4, "seven_day": 0.8}, now=NOW)["status"] == "paused"
    assert limits.check(with_use(five=0.75), {"five_hour": 0.9, "seven_day": 0.8}, now=NOW) is None


def test_rejected_is_limited():
    v = limits.check({"status": "rejected", "rateLimitType": "five_hour", "resetsAt": 1795615800}, now=NOW)
    assert v == {"status": "limited", "reason": "5-hour limit reached", "resume_at": 1795615800}


def test_rejected_without_reset_retries_later():
    assert limits.check({"status": "rejected"}, now=NOW)["resume_at"] == NOW + limits.UNKNOWN_WAIT


def test_paid_overage_pauses():
    assert limits.check({**REAL, "isUsingOverage": True}, now=NOW)["status"] == "paused"


def test_milliseconds_and_percent_are_understood():
    info = with_use(five=72)
    info["unifiedWindows"]["five_hour"]["resetsAt"] = 1795615800000
    assert limits.check(info, now=NOW)["resume_at"] == 1795615800


def test_top_level_fields_when_windows_missing():
    info = {"status": "allowed_warning", "rateLimitType": "five_hour", "utilization": 0.91, "resetsAt": 1795615800}
    assert limits.check(info, now=NOW)["resume_at"] == 1795615800


def test_reset_from_text():
    now = datetime(2026, 11, 26, 10, 0, tzinfo=timezone.utc).timestamp()  # Thursday
    t = limits.reset_from_text("You've hit your session limit · resets 3:45pm", now)
    assert datetime.fromtimestamp(t, timezone.utc) == datetime(2026, 11, 26, 15, 45, tzinfo=timezone.utc)
    t = limits.reset_from_text("resets 9am", now)  # already past today -> tomorrow
    assert datetime.fromtimestamp(t, timezone.utc).day == 27
    t = limits.reset_from_text("You've hit your weekly limit · resets Mon 12:00am", now)
    assert datetime.fromtimestamp(t, timezone.utc) == datetime(2026, 11, 30, 0, 0, tzinfo=timezone.utc)
    assert limits.reset_from_text("nothing here", now) is None


def test_limit_from_text():
    assert limits.limit_from_text("You've hit your session limit · resets 3:45pm", NOW)["status"] == "limited"
    assert limits.limit_from_text("API Error: 500 internal", NOW) is None
