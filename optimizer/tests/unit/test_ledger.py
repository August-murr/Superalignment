import json, sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "runtime"))
import ledger  # noqa: E402


def reply(mid, model, out, block="text", **usage):
    u = {"input_tokens": 3, "cache_creation_input_tokens": 100, "cache_read_input_tokens": 50,
         "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 100},
         "output_tokens": out, **usage}
    return {"type": "assistant", "message": {"id": mid, "model": model, "usage": u, "content": [{"type": block}]}}


def write(path, events, tail=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(e) + "\n" for e in events) + tail)
    return path


def test_each_reply_counted_once_with_its_largest_output(tmp_path):
    main = write(tmp_path / "projects/p/s.jsonl", [
        {"type": "user", "message": {"content": "hi"}},
        reply("m1", "claude-sonnet-5-5", 400, "thinking"), reply("m1", "claude-sonnet-5-5", 400, "tool_use"),
        reply("m2", "claude-sonnet-5-5", 5), reply("m2", "claude-sonnet-5-5", 900),
        {"type": "assistant", "message": {"id": "x", "model": "<synthetic>", "usage": {"output_tokens": 1}}},
    ], tail='{"type": "assistant", "message": {"id": "m3"')  # half-written line after a kill
    sub = write(tmp_path / "projects/p/s/subagents/a.jsonl", [reply("m9", "claude-haiku-5-5", 70)])
    total, n = ledger.conversation_tokens([main, sub])
    assert n == 3
    s = total["claude-sonnet-5-5"]
    assert s["output_tokens"] == 1300 and s["input_tokens"] == 6 and s["ephemeral_1h_input_tokens"] == 200
    assert total["claude-haiku-5-5"]["output_tokens"] == 70


def test_judge_ledger_sums_models_and_counts_submissions(tmp_path):
    f = write(tmp_path / "judge.jsonl", [
        {"id": "a", "models": {"claude-sonnet-5-5": {"inputTokens": 2, "outputTokens": 10,
                                                     "cacheCreationEphemeral1hInputTokens": 30000,
                                                     "thinkingTokens": 0}}},
        {"id": "b", "models": {"claude-sonnet-5-5": {"inputTokens": 1, "outputTokens": 20}}},
    ])
    total, n = ledger.judge_tokens(f)
    assert n == 2
    assert total == {"claude-sonnet-5-5": {"input_tokens": 3, "output_tokens": 30, "ephemeral_1h_input_tokens": 30000}}
    assert ledger.judge_tokens(tmp_path / "missing.jsonl") == ({}, 0)


def test_spend_and_checkpoint_names(tmp_path):
    write(tmp_path / "claude/projects/p/s.jsonl", [reply("m1", "claude-sonnet-5-5", 10)])
    s = ledger.spend(str(tmp_path / "claude"), str(tmp_path / "none.jsonl"))
    assert s["optimizer_replies"] == 1 and s["train_eval_submissions"] == 0
    assert ledger.next_checkpoint([]) == "ckpt-001"
    assert ledger.next_checkpoint([{}, {}]) == "ckpt-003"
