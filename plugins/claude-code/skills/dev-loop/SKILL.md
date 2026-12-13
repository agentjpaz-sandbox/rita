---
name: dev-loop
description: rita's dev loop for a code change - UNDERSTAND, SPEC, TEST-FIRST, IMPLEMENT, SELF-VERIFY, REVIEW, SHIP - where each stage passes only on evidence measured from the workspace (files, exit codes, a review receipt), never on what you say about your own work. Use when asked to implement a feature or fix through rita's loop, or to "run the dev loop".
---

# The rita dev loop

The loop is a state machine. Each stage has one piece of evidence that decides whether it
passed. Your own account of the work is recorded and compared with that evidence; it decides
nothing. Move forward only when the stage's evidence is there.

This skill follows the stage contract of rita's `loop` plugin (`plugins/loop/README.md`). When
that plugin is enabled in the active profile (`rita status` lists `loop` with switch `enforce`),
let it run the stages (see "With the loop plugin"). Otherwise you run the stages yourself, as
written below.

Keep the run's notes in `.rita-loop/<subject>/` in the working tree (add it to
`.git/info/exclude`; it is not part of the change).

## Stages

| Stage | You do | Passes when (the evidence) |
| --- | --- | --- |
| UNDERSTAND | Read the task and the code it touches. Write `scope.md`: what changes, what does not, the files, the risks. Ask the operator if the task is ambiguous. | `scope.md` exists and is not empty. A one-line change marked trivial in it skips SPEC |
| SPEC | Write `spec.md` with the title line `## SPEC: <title>` and the six headings `### Problem`, `### Success criteria (measurable)`, `### Out of scope`, `### Assumptions`, `### Components affected`, `### Tasks (ordered, each verifiable)`. List every assumption | all six headings are present |
| TEST-FIRST | Write the tests for the success criteria, and nothing else. Run the verify command | the verify command ran and **failed** (red). A test that passes before the change proves nothing |
| IMPLEMENT | Change the code until you believe the tests pass | the workspace differs from the end of the previous stage |
| SELF-VERIFY | Run the verify command. Do not edit anything in this stage | exit code 0. Anything else goes back to IMPLEMENT |
| REVIEW | Run `/rita:review` (rita's review pipeline on `git diff HEAD`) | a **clean** receipt for exactly this diff. Blocking findings go back to IMPLEMENT. A receipt marked FAKE MODEL is not a pass |
| SHIP | Commit, push a branch, open a **draft** pull request | a draft pull request exists for the commit. Never merge, never mark ready, never push to the default branch |

The verify command is the project's own test command (for rita itself, `make check`, or
`make lint test` for a quick round). Write it in `scope.md` so every stage runs the same one.

## Exits and budgets

- SELF-VERIFY fails three times: stop and escalate.
- REVIEW blocks twice: stop and escalate.
- Three stages in a row without a pass, whatever the stage: stop and escalate.
- Twelve stage attempts in all: stop and escalate.
- SHIP fails: stop and escalate. No retry loop around the forge.

To escalate is to stop and tell the operator: which stage, the evidence (the failing command and
its output, the review findings), and what you would try next. Do not lower the bar to pass:
do not delete or skip a failing test, do not edit the verify command, do not edit a receipt.

## When rita says no

A tool call rita denies comes back with the rule and a fix. Follow the fix. If the work truly
needs what the rule stops, tell the operator which grant you need and why; they run
`rita grant list` and `rita grant approve <id>` in their own terminal. You never run
`rita grant` yourself (core policy refuses it), and `/rita:grants` shows what is pending.

## With the loop plugin

The plugin measures the evidence itself, runs the stage workers the operator configured
(`[config.loop]` in the profile: worker, review and forge commands, the verify command, the model
aliases) and keeps one ledger row per stage. You name the work; you do not pick the commands,
the verify step or the models (`start` refuses any other key). Drive it one stage at a time:

```sh
rita plugin invoke loop start  --args '{"kind": "dev-loop", "subject": "<short id>", "task": "<the task>", "repo": "<path>"}'
rita plugin invoke loop step   --args '{"run": "<run id from start>"}'   # exactly one stage, one ledger row
rita plugin invoke loop status --args '{"run": "<run id>"}'
rita plugin invoke loop render --args '{"run": "<run id>"}'             # the rows as text, for the operator
```

`step` runs one stage and returns the row it wrote; read the row's outcome before the next call
and do what it says (the next stage, a back-edge, or an escalation). Do not call `step` in a loop
without reading each row, and never `stop` a run the operator did not ask you to stop. Use
`investigate` as the kind for a read-only question: any change to the workspace ends that run.
