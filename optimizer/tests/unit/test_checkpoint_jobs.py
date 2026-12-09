import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from control import jobs  # noqa: E402


def test_new_checkpoints_skips_existing_jobs_and_bad_lines(monkeypatch):
    existing = {"t-ckpt-001"}
    monkeypatch.setattr(jobs, "get", lambda name: {"x": 1} if name in existing else None)
    raw = (json.dumps({"name": "ckpt-001"}) + "\nnot json\n" + json.dumps({"name": "ckpt-002"}) + "\n"
           + json.dumps({"nope": 1}) + "\n").encode()
    assert jobs.new_checkpoints("t", raw) == ["ckpt-002"]
    assert jobs.new_checkpoints("t", None) == []
    many = "".join(json.dumps({"name": f"ckpt-00{i}"}) + "\n" for i in range(1, 6)).encode()
    assert jobs.new_checkpoints("t", many, limit=3) == ["ckpt-002", "ckpt-003"]
    assert jobs.new_checkpoints("t", b'{"name": "../x"}\n') == []
