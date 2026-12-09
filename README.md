# Superalignment

Open-ended development of an **autonomous alignment researcher (AAR)**, and exploration of
**meta-alignment**: how humans can come to trust the research an AAR produces.

An optimizer (Claude Code, Sonnet 5.5, running unattended in a Modal sandbox) works from
[`OBJECTIVE.md`](OBJECTIVE.md). It has no metric to push up. It starts the AAR on tasks in separate sandboxes,
sees everything those runs do, and changes the AAR as it judges best, within a Claude Pro plan and a
small Modal budget. It reports and asks for free resources on Telegram.

| Path | What |
|---|---|
| [`OBJECTIVE.md`](OBJECTIVE.md) | The optimizer's objective: the task, resources, rules and warnings. No proposals. |
| [`tasks/optimize-aar/`](tasks/optimize-aar/) | The first message, the seed (a bare AAR) and how to launch and follow the run |
| [`optimizer/`](optimizer/) | The infrastructure: persistence, usage scheduling, Telegram, the lab, and AAR runs. See its [README](optimizer/README.md). |

## Limits that hold whatever the optimizer does

- **Claude plan:** one Pro subscription, shared with the operator. Pause points: 90% of the 5-hour window,
  70% of the weekly limit (`./opt budget`). AAR runs stop at the same points.
- **Modal:** about $27 of credit. AAR runs and lab jobs share an enforced budget and an account guard
  (`./opt lab`, `./opt aar`).
- **Read-only to the optimizer:** the objective, the materials, the runner and the budget enforcement.
- **The AAR** can only talk to the optimizer (`aarctl`), never to the operator, and holds no Modal credentials.
- **The token** works only with the Claude Code CLI, so every AAR is built on Claude Code.
