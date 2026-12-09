"""What a task has spent so far, for checkpoints. Standard library only; pure functions, tested.

Token counts, not dollars: prices are applied later, outside the sandbox (evaluator/prices.py).

- The optimizer's own Claude usage comes from Claude Code's saved conversations
  (CLAUDE_DIR/projects/**/*.jsonl, subagents included). Each content block of a reply is saved with
  the reply's final usage, so entries are deduplicated by message id. The live stream-json output is
  not used: it reports output tokens from the start of a reply (e.g. 5 instead of 959).
- Judge sessions the agent runs for its own (training) evaluations are appended by the evaluator to a
  ledger file, one line per judged submission: {"at", "id", "models": {model: token counts}}.
"""
import glob
import json
import os

FIELDS = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
CACHE_SPLIT = ("ephemeral_5m_input_tokens", "ephemeral_1h_input_tokens")
# Claude Code's modelUsage names, as the evaluator writes them
CC_FIELDS = {"inputTokens": "input_tokens", "cacheCreationInputTokens": "cache_creation_input_tokens",
             "cacheReadInputTokens": "cache_read_input_tokens", "outputTokens": "output_tokens",
             "cacheCreationEphemeral5mInputTokens": "ephemeral_5m_input_tokens",
             "cacheCreationEphemeral1hInputTokens": "ephemeral_1h_input_tokens"}


def _lines(path):
    try:
        with open(path, errors="replace") as f:
            for line in f:
                try:
                    yield json.loads(line)
                except ValueError:
                    continue  # a half-written last line after a kill
    except OSError:
        return


def _flat(usage):
    out = {k: int(usage.get(k) or 0) for k in FIELDS}
    split = usage.get("cache_creation") or {}
    for k in CACHE_SPLIT:
        out[k] = int(split.get(k) or 0)
    return out


def _add(total, model, counts):
    t = total.setdefault(model, {})
    for k, v in counts.items():
        t[k] = t.get(k, 0) + v


def conversation_tokens(paths):
    """{model: token counts} over saved Claude Code conversations, each reply counted once."""
    best = {}  # message id -> (model, counts) with the largest output count seen
    for p in paths:
        for e in _lines(p):
            if e.get("type") != "assistant":
                continue
            m = e.get("message") or {}
            mid, usage = m.get("id"), m.get("usage")
            if not mid or not usage or m.get("model") in (None, "<synthetic>"):
                continue
            counts = _flat(usage)
            if mid not in best or counts["output_tokens"] >= best[mid][1]["output_tokens"]:
                best[mid] = (m["model"], counts)
    total = {}
    for model, counts in best.values():
        _add(total, model, counts)
    return total, len(best)


def judge_tokens(path):
    """{model: token counts} and number of judged submissions, from the evaluator's ledger file."""
    total, n = {}, 0
    for e in _lines(path):
        n += 1
        for model, u in (e.get("models") or {}).items():
            _add(total, model, {CC_FIELDS[k]: int(v or 0) for k, v in u.items() if k in CC_FIELDS})
    return total, n


def spend(claude_dir, judge_ledger, rating_ledger=None):
    opt, replies = conversation_tokens(sorted(glob.glob(f"{claude_dir}/projects/**/*.jsonl", recursive=True)))
    judge, judged = judge_tokens(judge_ledger)
    out = {"optimizer_tokens": opt, "optimizer_replies": replies,
           "train_eval_tokens": judge, "train_eval_submissions": judged}
    if rating_ledger:
        out["rating_tokens"], out["rating_sessions"] = judge_tokens(rating_ledger)
    return out


def next_checkpoint(existing):
    """Name of the next checkpoint, given the records so far."""
    return f"ckpt-{len(existing) + 1:03d}"


def read_records(path):
    return list(_lines(path)) if os.path.exists(path) else []
