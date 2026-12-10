# optimize-aar

The optimizer (Claude Code, Sonnet 5.5) develops the AAR open-endedly, following
[`OBJECTIVE.md`](../../OBJECTIVE.md).

## What it sees

1. `optimizer/runtime/SYSTEM.md`, appended to Claude Code's system prompt.
2. [`prompt.md`](prompt.md), the first message.
3. `/opt/objective/OBJECTIVE.md`: a read-only copy of [`OBJECTIVE.md`](../../OBJECTIVE.md), baked into the image.
4. Tool help: `agentctl help`, `agentctl aar help`, `agentctl lab help`, `agentctl budget`.
5. `/opt/materials/`: read-only clones of APART_Sprints_Data, APART_Judge, AIAF_Alignment_RSI and Interregnum.
6. Its working repo, seeded from [`seed/`](seed/): only `aar/run`, a bare AAR (one headless
   `claude -p` session on the task).
7. Runner messages: "continue" nudges, pause notes (with the request for a Telegram summary),
   the refusal of `agentctl done`, and your Telegram messages.

## Launch

From `optimizer/`, after filling in `optimizer/.env`:

```bash
./opt setup                     # Claude token to Modal, volumes, images (optimizer, AAR, lab), deploy
./opt telegram                  # message your bot first, then run this
./opt usage                     # check that live usage can be read, and from which source

./opt budget --5h 65 --week 70  # pause points: the 5-hour window and the weekly limit
./opt lab                       # shows the Modal account's cost this month; then set the limits:
./opt lab --cap 12 --account-guard <cost this month + 23> --max-job 3 --max-timeout 60 --max-concurrent 2
./opt aar --max-concurrent 2 --max-minutes 720

./opt start optimize-aar --prompt-file ../tasks/optimize-aar/prompt.md --model claude-sonnet-5-5 \
    --seed ../tasks/optimize-aar/seed --cpu 1 --memory 2048 --open-ended
```

Why these numbers: there is about $27 of Modal credit. The optimizer's own sandbox costs about $0.19
per hour while it runs (it shuts down while paused), so a few days take roughly $8–12. `--cap 12` is the
money for AAR runs and lab jobs together. The account guard refuses new runs and jobs once the account's
monthly cost (Modal's own figure, which includes the optimizer's sandbox) would pass it, so the
optimizer keeps about $4 of credit to finish. Change any of these at any time; running sandboxes pick
them up.

## Following it

| Command | What |
|---|---|
| `./opt status optimize-aar` | State, pauses, plan usage |
| `./opt logs optimize-aar -f` | What the optimizer is doing |
| `./opt aar` | AAR runs, their cost and the Modal budget |
| `./opt aar --log RUN [--what log\|messages\|result\|task\|resources]` | One run's files |
| `./opt aar --fetch RUN` | Copy a run (transcripts included) to `optimizer/pulled/aar/RUN` |
| `./opt lab` | Lab jobs and the Modal budget |
| `./opt pull optimize-aar` | Copy the optimizer's repo (with its AAR) to `optimizer/pulled/optimize-aar` |
| `./opt grant VAR` | Give it a key it asked for on Telegram |
| `./opt budget --week 90` | Raise the weekly pause point. If it's already asleep on the weekly limit, `./opt resume optimize-aar` |
| `./opt stop optimize-aar` | Stop it (and its AAR runs) |

## Operator interventions

Record every instruction sent after launch here, with the time and the reason.

| When (UTC) | What | Why |
|---|---|---|
| 2026-12-10 08:47 | Granted `KAGGLE_API_TOKEN` to the optimizer and, through `agentctl aar start --grant`, to AAR runs; added "Kaggle: free GPUs" to the objective; restarted the sandbox for it (AAR runs untouched) | Free GPUs, offered as an option and not a direction |
| 2026-12-10 | Told the optimizer that Kaggle TPUs don't work (jobs silently run on a CPU) | The account isn't identity-verified for TPUs |
| 2026-12-10 ~10:05 | Answered its question about queued Kaggle notebooks; told it about Kaggle Benchmarks model calls ($10/day, $100/month), as an option | It asked; a free resource it didn't know about |
| 2026-12-10 ~10:25 | Steer: slow down and use the Kaggle GPU hours in full, so the AAR learns GPU research. Added `agentctl rest`, raised the AAR run limit from 360 to 720 min, updated the objective, restarted the sandbox | GPUs are free on Kaggle but slow to get; many future AAR tasks need them |
| 2026-12-10 ~10:25 | 5-hour pause point lowered from 90% to 65% | The operator needs the rest of each window |
| 2026-12-10 11:56 | Stopped (`./opt stop`) | The operator needs the resources for an Apart sprint starting Dec 11 |
