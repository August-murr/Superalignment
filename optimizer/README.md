# Optimizer: long-running Claude Code tasks on Modal, and AAR runs

Adapted from [AIAF_Alignment_RSI](https://github.com/August-murr/AIAF_Alignment_RSI) (itself from
APART_Judge). This copy adds:

- **AAR runs** (`agentctl aar`, `control/aar.py`, `runtime/aar_runner.py`, `runtime/aarctl`): the optimizer
  starts its AAR on a task in a separate sandbox and oversees it. See "AAR runs" below.
- **A live usage reader** (`runtime/usage.py`): Claude Code's usage endpoint, with a one-turn Haiku probe
  as the fallback. AAR runs use it to stop at the pause points; `agentctl budget` uses it.
- **Read-only objective and materials**, baked into the images at `/opt/objective/` and `/opt/materials/`.
- **`--open-ended`**: `agentctl done` is always refused; the task runs until stopped or out of budget.
- **Shutdown summaries**: at a pause point Claude is told to send a Telegram summary before it ends its turn.
- Modal objects are prefixed `superalign`. The lab budget is now one Modal budget for lab jobs and AAR
  runs together.
- Inherited and unused here: checkpoints, rating, scoring jobs (`jobs.py`), `--final-week`, `agentctl wait`.

The optimizer runs one Claude Code session unattended in a Modal CPU sandbox, for as long as a
task needs. It has three features:

1. **Persistence.** Sandboxes are disposable. The task's files (a git repo) and Claude's
   conversation live on a Modal Volume. A new sandbox resumes the *same* conversation, so a stop,
   a crash, a kill or the 24-hour sandbox cap costs nothing but a restart.
2. **Credit scheduling.** The session uses a Claude subscription (Pro or higher), which has a
   5-hour and a weekly usage window. The runner reads Claude Code's own usage reports and pauses at
   a pause point that leaves a reserve for the human, by default 70% (5-hour) and 80% (weekly). The
   sandbox then shuts down, and a scheduled Modal function restarts it after the window resets.
3. **Telegram chat.** Claude can message the user and ask for things (input, keys, access). It
   never waits for an answer: it keeps working on whatever doesn't depend on it. The user's replies
   are injected into the running conversation, or queued while it sleeps.

Tasks are started, stopped and inspected only from the Codespace with `./opt`. Telegram is for chat.
The one exception: a task blocked *entirely* on an answer (`agentctl wait`) is started again by the
user's reply.

It is a building block for APART_Judge, which sits beside it in this repo.

---

## Status (2026-11-27)

| Area | Tested with real Modal, Claude and Telegram |
|---|---|
| Persistence | 20-step task through a clean stop, a hard kill and an expired lifetime. Every step once, a codeword kept only in the conversation, a package reinstalled via `setup.sh`. Repair of a damaged git repo and a cut-off conversation file. Handoff through `PROGRESS.md` when the conversation is lost. Follow-up instructions across 3 sandboxes. |
| Credit scheduling | Simulated pause, restarted by the scheduler alone. **Real** pause on a real usage report (pause point set to 10%), restarted at 13:15 after the 13:10 reset, then finished in the same conversation. A stopped task stays stopped past its reset. Second task refused. |
| Telegram | Webhook and relay access rules (7 checks). Ask, then keep working. Key granted mid-run used without re-asking, never printed. "No" and "stop" sent while asleep, delivered once each after the restart, "stop" ignored. Reply waking a waiting task (`topic-paragraph`). |

**Not exercised yet:**
- a real run longer than 24 hours (the runner leaves 10 minutes before the cap: `yielded`)
- hourly bundle backups on a long run
- the hold after 3 crashes in an hour
- a real *weekly* pause
- the paid-overage pause
- several resets in one task

---

## Fresh clone: what you must provide

Git ignores these. A clone has to supply them:

| What | Where | Notes |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | `optimizer/.env` | From `claude setup-token` (one year, Pro plan or higher). **Not** a Console API key. |
| `MODAL_TOKEN_ID`, `MODAL_TOKEN_SECRET` | `optimizer/.env` | modal.com/settings/tokens |
| `TELEGRAM_BOT_TOKEN` | `optimizer/.env` | New bot from @BotFather. A bot can deliver updates to only one webhook, so don't share it with another app. |
| Your Telegram chat | Telegram | Send the bot any message before `./opt telegram`, so it can find your chat ID. |

Copy `optimizer/.env.example` to `optimizer/.env` to start. Also ignored and recreated
automatically: `.venv/` (by `./opt`), `pulled/` (by `./opt pull`), and `local-tests/` (personal
test tasks).

Then:
```bash
cd optimizer
./opt setup       # creates the venv; stores the Claude token as a Modal Secret; builds the image; deploys tick + web
./opt telegram    # finds your chat, stores the secrets, points the bot's webhook at Modal, says hello
```
`./opt setup` is safe to repeat. Run it after changing anything in `control/cloud.py`, `tick.py`,
`web.py`, `decide.py`, `messages.py`, `telegram.py` or `sandbox.py`, since those run on Modal.
Changes in `runtime/` need nothing: every `start` and `resume` rebuilds the image (cached when
unchanged).

**Modal state is shared, not cloned.** The secrets, the Volume, the Dict and the deployed app live
in the Modal workspace that the `.env` tokens belong to. A clone with the same tokens sees the same
tasks. A different workspace starts empty.

---

## Using it

All commands run from `optimizer/`.

| Command | What it does |
|---|---|
| `./opt start NAME --prompt-file F` (or `--prompt TEXT`) `[--model haiku\|sonnet\|opus]` | New task. Refused if another task is active (running, sleeping or waiting). |
| `./opt resume NAME [--prompt TEXT]` | Continue a stopped or finished task, optionally with a new instruction. |
| `./opt stop NAME` | Clean stop: Claude ends, leftovers are committed, nothing restarts it. |
| `./opt status [NAME]` | State, reason, wake-up time, usage, the scheduler's last decision. |
| `./opt logs NAME [-f] [--all]` | What Claude said and did (last run, or all runs). |
| `./opt pull NAME` | Copy the task's git repo to `pulled/NAME`. |
| `./opt grant VAR [--remove] [--stdin]` | Give Claude a key, e.g. `OPENROUTER_API_KEY`. Hidden input; stored as its own Modal Secret. A running task gets it at once, without a restart. |
| `./opt budget [--5h 70] [--week 80]` | Show or change the pause points (percent). A running sandbox picks them up immediately. |
| `./opt kill NAME` | Testing: terminate the sandbox with no warning. The task stays wanted, so the scheduler restarts it. |
| `./opt setup`, `./opt telegram` | See "Fresh clone". |

`./opt start` options for tasks that need more than a prompt:

| Option | Effect |
|---|---|
| `--seed DIR` | DIR's files become the first commit of `work/`. Executable bits are recorded in `state/seed_modes.json` (uploads drop them; see "Things learned"). |
| `--cpu N --memory MiB` | Sandbox size for this task (default 0.5 CPU, 1 GiB). |
| `--disallow TOOL...` | More Claude Code tools to turn off, e.g. `WebSearch WebFetch`. |
| `--block-hosts HOST...` | The runner points these names at nowhere in `/etc/hosts`. |
| `--deadline ISO` | After it Claude is told to wrap up and call `agentctl done`; after 4 more turns the runner finishes the task itself. Before it, `agentctl done` is refused (twice per task at most, then accepted) unless all checkpoints are used: Claude is told to keep working, and the routine nudges stop suggesting `done`. Agents otherwise stop early when the result looks flat or a criticism looks unfixable. |
| `--max-checkpoints N --checkpoint-path P` | `agentctl checkpoint "note"` records the last commit's P (default: the whole repo), at most N times. See "Checkpoints". |
| `--eval-image FILE` | Score each checkpoint with this image and command (from `evaluator/modal_run.py eval-image`). |
| `--rate-cmd CMD` | Run CMD as root on each checkpoint inside the sandbox (placeholders `{ckpt}`, `{state}`, `{ledger}`). Its output is `agentctl checkpoint`'s reply, so Claude gets the rating at once; `rating.json` goes into the record. Used with `evaluator/rate.py` (base judge, several reviews). The image carries `/opt/apart/{evaluator,judge,sprints}` for this. |

Hidden testing flags: `start --lifetime S` (short sandbox lifetime), `start --fake-limit after=N,reset=S`
(pretend the 5-hour pause point was hit after N assistant messages, once per task), and
`start --while-others-sleep` (allow a start while another task only sleeps).

Writing a task prompt: just describe the work. The standing instructions in `runtime/SYSTEM.md`
already tell Claude about restarts, git, `PROGRESS.md`, `setup.sh`, `agentctl` and never waiting.

---

## AAR runs (`agentctl aar`, `control/aar.py`)

```
agentctl aar start ... ─▶ /run/lab.sock ─▶ runner (root) ─▶ POST {web}/aar/<task>/start (relay token)
                                                             └▶ aar.start: limits + ledger (Dict), Sandbox.create
AAR sandbox (1 CPU, 2 GiB by default, unnamed, tags aar=<id>, task=<task>)
  aar_runner.py (root) ─▶ bash run (user "agent", cwd /aar/work)
  /aar = Volume superalign-aar, sub_path=<task>/<run id>
```
- **The contract** with an AAR directory is in `agentctl aar help`: a top-level `run` started with
  `bash run`, with `$AAR_TASK_FILE`, `$AAR_RESOURCES_FILE`, `$AAR_DEADLINE`, `$AAR_MODEL`, the plan's token,
  and `aarctl say|ask|inbox` as its only channel (to the optimizer, never to Telegram).
- **The run ends** when `run` exits, at its deadline (`--minutes`), when the plan reaches either pause point
  (checked every 2 minutes), when it has used `--max-usage` points of the 5-hour window, or on
  `agentctl aar stop` (a stop file; `--hard` terminates). Then the runner commits `work/`, writes
  `work.bundle` and `result.json` (status, reason, usage at start and end, token counts), and exits.
- **Money:** each run reserves sandbox rate × (minutes + 2 min) from the shared Modal budget
  (`./opt lab --cap`) and the account guard, and is settled at rate × wall time measured by the tick,
  never from files the AAR can write. Limits: `./opt aar --max-concurrent N --max-minutes M`
  (defaults 2 and 360).
- **Oversight:** `agentctl aar status|wait|log|send|stop|fetch`. `fetch` copies the whole run folder,
  including every Claude Code transcript (`claude/projects/**`). From the Codespace: `./opt aar`,
  `./opt aar --log RUN [--what ...]`, `./opt aar --fetch RUN` (into `pulled/aar/RUN`).
- **Isolation:** the AAR sandbox gets only the Claude secret: no relay token, no Telegram, no Modal
  credentials. The tick stops runs whose optimizer task is no longer wanted; `./opt stop` stops them at once.
- **Files reach the volume about once a minute** (the runner runs `sync`), so `log` and `fetch` lag a little.

### Usage reading (`runtime/usage.py`)
`GET https://api.anthropic.com/api/oauth/usage` with the plan's token (what Claude Code's `/usage` shows).
If that fails, a one-turn Haiku call is read for its `rate_limit_event`, at most every 5 minutes.
**Check which source works** after setup: `./opt usage` prints the live figures and their source.

---

## How it works

```
 Codespace                       Modal (app "superalign")                     Phone
 ./opt ──────────────────────▶   Dict superalign-state  (tasks, inbox, …)
   start/resume/stop/…           tick   (cron */5): restart when due, send leftovers
                                 web    (asgi):  POST /telegram ◀──── Telegram ◀── you
                                                 POST /out ──────────▶ Telegram ──▶ you
                                 Sandbox "active" (0.5 CPU, 1 GiB, ≤24 h)
                                   runner.py (root) ─▶ claude -p --resume … (user "agent")
                                   /data = Volume superalign-data, sub_path=<task>
```

### Code map
- `opt`: shell wrapper. Creates `.venv` and runs `python -m control.cli`.
- `control/cli.py`: the commands. Loads `.env` *before* importing modal.
- `control/image.py`: names of every Modal object, the image (Debian + Claude Code **pinned to
  2.1.332**), and a user `agent` (uid 1000).
- `control/sandbox.py`: launch, find, stop. Run state from the Volume, task records in the Dict.
- `control/decide.py`: pure decision function for the tick (unit tested).
- `control/jobs.py`: batch jobs (see below), restarted by the tick like a paused task; also the jobs
  that score a task's checkpoints.
- `control/tick.py`: one scheduler pass. `control/cloud.py` defines the Modal app (tick + web).
- `control/web.py`, `messages.py`, `telegram.py`: Telegram webhook, relay, message queueing.
- `runtime/runner.py`: the sandbox's main process. `runtime/limits.py`: usage rules (unit tested).
  `runtime/agentctl`: Claude's tool. `runtime/SYSTEM.md`: appended to Claude's system prompt.
  `runtime/ledger.py`: what a task has spent, recorded with each checkpoint (unit tested).

### A run, step by step (`runtime/runner.py`)
1. Prepare `/data` dirs; `chown` what the agent writes. `/data` is a symlink to
   `/__modal/volumes/vo-…`, so chown `/data/.`, not `/data`.
2. Repair after a hard kill: remove stale `.git/*.lock`; `git fsck`, restoring from the newest
   bundle in `backups/` if broken; cut a half-written last line off the conversation `.jsonl`.
3. Run `work/setup.sh` as `agent`, logged to `logs/setup-NNNN.log`.
4. Start `claude -p --input-format stream-json --output-format stream-json --verbose
   --dangerously-skip-permissions --disallowedTools AskUserQuestion EnterPlanMode ExitPlanMode
   --append-system-prompt-file SYSTEM.md`:
   - with `--session-id <uuid>` the first time and `--resume <uuid>` afterwards, always with cwd `/data/work`
   - as uid 1000 (the flag refuses root)
   - with a clean environment: the Claude token, granted keys, and `CLAUDE_CONFIG_DIR=/data/claude`
5. Send the first message: the task, a resume note with the reason, a follow-up instruction
   (`state/next.md`), or a handoff if the conversation is unusable.
6. Read events (raw copy in `logs/run-NNNN.jsonl`):
   - `rate_limit_event`: pause logic
   - `result`: check `outbox/` for done or wait; otherwise nudge "continue"
   - `background_tasks_changed`: if background work is running, wait up to 15 min before nudging
7. Finish:
   - stop Claude (SIGTERM to its process group)
   - auto-commit leftovers, write a bundle backup
   - write `state/run.json`, send the notice, `sync /data`
   - exit, which ends the sandbox

Guards:
- 5 turns in a row with no new commit → `stalled`
- 3 errored turns in a row → `crashed`
- 10 minutes before the sandbox's lifetime → `yielded`

### Task statuses (`state/run.json` → `status`) and what the tick does

| Status | Meaning | Tick |
|---|---|---|
| `running` + sandbox alive | working | nothing |
| `running` + no sandbox | killed or lost | restart |
| `paused` | pause point reached | restart 60 s after `resume_at` |
| `limited` | plan refused requests | restart 60 s after `resume_at` (else after 30 min) |
| `yielded` | lifetime almost over | restart |
| `crashed` | errors | restart; after 3 automatic starts in an hour → `held` |
| `waiting` | `agentctl wait`: blocked on the user | start only when a message is queued (the web endpoint usually starts it at once) |
| `stopped` | `./opt stop` | nothing (the task's `desired` is `stopped`) |
| `done`, `stalled` | finished, or no progress | nothing; record marked `finished` |

The Dict record `task:<name>` holds `desired` (`running`, `stopped`, `held` or `finished`),
`auto_starts`, `model` and `fake_limit`. Only one task may have `desired=running`, and the fixed
sandbox name `active` enforces one sandbox at the Modal level (`AlreadyExistsError`).

### Batch jobs (`control/jobs.py`)
A job is a command in a sandbox with no Claude conversation to keep, used for long judge evaluations
(`evaluator/modal_run.py`). The command saves its progress on the volume and writes a state file there,
with the same statuses as `run.json` (`running`, `paused` + `resume_at`, `limited`, `done`, `stalled`,
`crashed`). At the pause point it exits, so no sandbox runs while it waits. Each tick runs `decide()`
on every job with `desired=running`: it restarts after the reset, marks `done` or `stalled` jobs
finished (Telegram notice), and holds a job after 3 automatic starts in an hour.
- Dict record `job:<name>` holds `desired`, `image_id`, `cmd`, `cpu`, `memory`, `timeout`,
  `state_path`, `sandbox_id`, `auto_starts`.
- Sandboxes are unnamed, with tag `job=<name>`.
- A job never starts while a task's sandbox runs, and `./opt start` refuses while a job is running:
  both share the plan's usage. Exception: checkpoint jobs (`concurrent`), which belong to the task.
- Evaluation output goes to `superalign-data/_judge-tests/<name>/`. The underscore can't clash
  with a task name.

### Checkpoints
For tasks whose result is scored elsewhere, e.g. on data the task must not see.
- `agentctl checkpoint "note"` asks the runner (root, over `/run/checkpoint.sock`). The runner refuses
  if the checkpoint path has uncommitted changes or the limit is used up. Otherwise it copies the
  path as of HEAD (`git archive`) to `state/checkpoints/ckpt-NNN/`, tags the commit, and appends a
  record to `state/checkpoints.jsonl`.
- The record holds the commit, note and time, plus the spend so far:
  - the optimizer's tokens per model, from Claude Code's saved conversations, deduplicated by
    message id (`runtime/ledger.py`);
  - tokens of judge sessions the task ran itself, from `/data/ledger/judge-sessions.jsonl` (the
    evaluator appends there via `APART_LEDGER`);
  - sandbox seconds and the last usage report.
  Prices are applied later, outside the sandbox.
- With an eval spec (`--eval-image`), each tick turns new records (at most `max_checkpoints`) into
  job `<task>-<ckpt>`. It copies the checkpoint to `_judge-tests/<task>-<ckpt>/checkpoint/` and
  mounts only that folder, at `/out`; Modal mounts a volume once per sandbox. Results stay out of
  the task's sub-path, so the task never sees them. Telegram gets the score when the job finishes.
- Tools the agent runs get `OPT_RESERVE` (pause at the same points) and `APART_CLAUDE_TOKEN_FILE`.
  Claude Code strips its own token from the agent's commands, so tools that start Claude sessions
  read it from that file (local disk, mode 600).

### Volume layout (per task, `superalign-data/<task>/`)

| Path | Content | Writer |
|---|---|---|
| `work/` | The task's git repo, including `PROGRESS.md` and `setup.sh` | Claude |
| `claude/` | `CLAUDE_CONFIG_DIR`. The conversation is `projects/*/<session>.jsonl`; `settings.json` sets `cleanupPeriodDays: 3650` and `autoContinueAtUsageLimit: false`. | Claude Code |
| `state/` | `task.md` (every instruction), `task.json`, `run.json`, transient `next.md`; `checkpoints.jsonl` and `checkpoints/` | CLI and runner |
| `ledger/` | `judge-sessions.jsonl`: token use of evaluations the task ran | evaluator (as agent) |
| `logs/` | `run-NNNN.jsonl` (raw events), `setup-NNNN.log`, `stderr-NNNN.log`, `messages.jsonl` | Runner |
| `backups/` | Last 3 `git bundle`s (hourly and at each finish) | Runner |
| `inbox/` | Your messages waiting for the runner; then `inbox/done/` | Web, tick, CLI |
| `outbox/` | `agentctl` and runner messages until sent; `.history` rate limit | agentctl and runner |

The sandbox is the only writer of its subfolder while it runs. The CLI and the tick write there
only when no sandbox runs, or via `sb.filesystem` into the live one. Modal Volume v2 commits every
few seconds and on shutdown. A hard kill lost nothing in tests.

### Modal objects

| Kind | Name | Notes |
|---|---|---|
| App | `superalign` | Functions `tick` and `web`; sandboxes are attached to it |
| Volume (v2) | `superalign-data` | |
| Dict | `superalign-state` | Entries expire after 7 days unread; the tick reads all of them every 5 minutes |
| Secret | `superalign-claude` | The Claude token |
| Secret | `superalign-telegram` | Bot token, chat ID, webhook secret, relay token. Only `tick` and `web` see it. |
| Secret | `superalign-relay` | Relay URL and token, for sandboxes |
| Secrets | `superalign-grant-<var>` | One per granted key |

Dict keys:
- `task:<name>`, `image_id`, `reserve`, `grants`, `last_tick`
- `inbox:<task>:<update_id>` for queued messages
- `sent:<msg id>` so a message is never sent twice
- `explained:…`

The workspace also holds unrelated apps, including `aar`, which shares the same Claude plan.
Don't touch objects without the `superalign` prefix.

### Credit scheduling (`runtime/limits.py`)
`rate_limit_event.rate_limit_info` carries `status` (`allowed`, `allowed_warning` or `rejected`),
`resetsAt` (epoch seconds), `rateLimitType`, `isUsingOverage`, and
`unifiedWindows.{five_hour,seven_day}.{utilization 0..1, resetsAt}`. The runner acts on it as follows:

| Condition | Action |
|---|---|
| A window reaches its pause point | Tell Claude to commit and end its turn (3-minute grace), then `paused` until the *latest* relevant reset |
| `rejected` | `limited` |
| `isUsingOverage` | `paused`, so it never spends money |
| No event, but the turn failed with "You've hit your … limit · resets 3:45pm" | Parse the time; failing that, retry in 30 min |

Usage counts everything on the account: your own chats, and the `aar` app's use too.

### Telegram (`control/web.py`)
- **`POST /telegram`:** requires header `X-Telegram-Bot-Api-Secret-Token` and accepts only the
  stored chat ID. The message goes to the Dict inbox for the current task (the active one, else
  the most recently changed). Then:
  - **running:** written into `/data/inbox` now, reaction 👀
  - **waiting:** the sandbox is launched now, reaction 👀
  - **asleep:** reaction 😴, plus a one-time note with the wake-up time
  - **stopped or finished:** a reply saying `./opt resume` is needed
- **`POST /out`:** requires `Authorization: Bearer <relay token>`, drops duplicates by message
  ID, and sends plain text (split at 4000 characters).
- The runner sends say, ask and notice files from `outbox/` every 3 s. Leftovers are sent by the
  tick once no sandbox is running.
- **Grants:** each key gets its own Modal Secret, attached at launch. Its name is passed in
  `OPT_GRANT_NAMES`, and it's copied into Claude's environment and into `~/.grants.env`. A live
  grant rewrites that file through `sb.exec`, with the value on stdin, and Claude is told to
  `source ~/.grants.env && …`.

---

## The lab (`agentctl lab`, `control/lab.py`)

Experiments outside the task's CPU sandbox, on deployed Modal functions `lab_t4`, `lab_l4` and `lab_cpu`
(2 cores and 12 GiB with each GPU; the CPU kind has 4 cores and 8 GiB). Storage is the volume
`superalign-lab`: `jobs/<task>/<id>/` (`in/`, `out/`, `log.txt`, `result.json`), plus `shared/<task>/`
and `hf/`, which jobs share.

```
agentctl lab submit ... ─▶ /run/lab.sock ─▶ runner (root) ─▶ POST {web}/lab/<task>/submit (relay token)
                                                              └▶ lab.submit: policy + ledger (Dict), spawn lab_<kind>
```
- **Claude never holds Modal credentials.** The runner packs the directory as the agent user and
  relays the request with the relay token, which Claude can't read.
- **The budget is enforced on Modal**, in the Dict `labjob:<id>` records, which the agent can't write.
  - Each job reserves `rate × (timeout + 120 s)` before it starts. The policy (`./opt lab --cap
    --max-job --max-timeout --max-concurrent`) refuses jobs over the per-job cap, over the remaining
    budget, or over the number of jobs at once.
  - When a job ends, its reservation becomes `rate × (measured time + 120 s)`.
  - A job whose function died without a result, or that is still running 15 minutes past its timeout,
    is charged its whole reservation; the tick cancels overdue jobs.
- **Rates are list prices** (`lab.KINDS`): estimates, not Modal's bill.
- **Jobs run as an unprivileged user** with no `MODAL_*` variables, so they can't reach the Modal API
  and get around the budget. The workspace budget in Modal's dashboard is the backstop.
- **Jobs outlive the sandbox:** they keep running while the task is paused.
- **The stall guard** doesn't count turns while lab jobs are running.

## Weekly end (`--final-week`) and `agentctl budget`

With `--final-week`, reaching the weekly pause point ends the task (`done`): Claude gets the usual
3-minute grace to commit. Without it, the task would sleep until the weekly reset.
- Claude is warned once when 10 points of weekly usage are left before the pause point, and again
  at 4.
- Before then, `agentctl done` is refused (up to 3 times) while more than 3 points are left.
- `agentctl budget` prints the last usage report (`/data/state/usage.json`) and the lab budget.

## Things learned the hard way
- **No sudo in Modal sandboxes** (`no-new-privileges`). Debian packages go through
  `agentctl install`, served as root by the runner over `/run/install.sock`, for package names only.
- **Claude Code clears `BASH_ENV`** in its Bash tool, so live grants use a file Claude sources.
- **`--dangerously-skip-permissions` refuses root.** `IS_SANDBOX=1` would bypass that, but it is
  undocumented and isn't used.
- **`claude -p` with a plan token uses the plan's limits.** Anthropic paused the separate Agent SDK
  credit (help article 15036540, updates of June and October 2026). Never set
  `ANTHROPIC_API_KEY` in the sandbox: it takes precedence and bills the API.
- **The built-in wait for usage resets doesn't exist in `-p` mode**, hence the scheduler.
- **`rate_limit_event` is internal and may change.** Before bumping `CLAUDE_VERSION`, check its
  fields with `strings` on the new binary (look for `rate_limit_info`).
- **The conversation file is ~200 KB per short session.** `cleanupPeriodDays` is raised because the
  default deletes conversations after 30 days.
- **Modal:** sandboxes live 24 h at most; named sandboxes need a deployed app; a Volume `reload()`
  fails while files are open; the Starter plan allows 5 crons.
- **Modal volumes ignore `chmod`:** every file reads `-rw-rw-rw-`, so executable bits are lost and
  file permissions don't protect `/data/state` from the agent. Anything that must not be changed by
  the agent lives in the Dict or outside the task's sub-path (e.g. the checkpoint limit is checked by
  the tick too). Run scripts in `work/` with `bash` or `python3`.
- **One mount per volume:** a sandbox can't mount two sub-paths of the same volume.
- **Claude Code removes `CLAUDE_CODE_OAUTH_TOKEN` from its Bash tool's environment.** Hence
  `APART_CLAUDE_TOKEN_FILE`.
- **Telegram:** one bot can't have both a webhook and getUpdates; `./opt telegram` deletes the
  webhook, reads your chat, then sets the webhook again.

## Tests
- **Unit**, free and instant: `.venv/bin/python -m pytest -q tests/unit`
- **Live**, using real Modal, Claude (mostly haiku) and Telegram: `tests/live/*.py`. Each says how
  to run it. They take minutes, or hours for `real_reset.py`, and use a few percent of the 5-hour
  window. Run them one at a time: only one task can be active.

| File | Covers |
|---|---|
| `persistence.py` | 20 steps; stop, kill, short lifetime; 11 checks |
| `lost_conversation.py` | Conversation file emptied between runs |
| `repair.py` | Runner repair code in a throwaway sandbox, no Claude calls |
| `scheduling.py` | Fake pause → tick restart; stop while asleep; second task refused |
| `real_reset.py` | Real pause and real reset. Run with `<task> <pause %>`, or `<task> watch` to re-attach. |
| `endpoint.py` | Webhook and relay access rules; sends one Telegram message |
| `telegram.py` | `grant` (key mid-run) and `asleep` (messages while asleep) |

Checkpoints and their scoring jobs were tested by hand (2026-12-05, tasks `plumb-test`, `plumb-test2`):
seed with executable bits, an evaluation inside the task, the ledger, a refused second checkpoint, the tick
creating the job, and the score written to `_judge-tests/<task>-ckpt-001/`.

## Known gaps and ideas
- **Always on:** the tick runs every 5 minutes even when nothing is active (about a cent a day).
  The user chose to keep it that way.
- **One active task at a time**, by design: parallel tasks would only drain the same window faster.
- **Text only:** no files or photos from Telegram yet.
- **Cost tracking only at checkpoints** (`runtime/ledger.py`); `./opt status` shows none.
- **The deadline and limits in `state/task.json` are writable by the agent** (volume permissions).
  The tick re-checks the checkpoint limit; the deadline isn't protected.
- **Shared usage:** pause points are shared with all other usage of the plan.
