# Offline maturity lab

Use this developer check to find regressions in conversation delivery and recovery. From the repository root, use the Python test environment with the pinned satellites and pytest. The full run also needs Git, Node.js 20 or later, Godot 4 on PATH and Python Playwright with its Chromium browser installed. The runner never downloads these tools.

```powershell
python -B scripts/ops/run_maturity_lab.py
```

Each run creates a fresh directory under `temporary-evidence/` and prints the location of `report.md`. Open `report.json` to compare actual and expected values. The test runner preserves `pytest.log`, `junit.xml` and `result.json` and removes its temporary projects. No model credentials are needed. Use only the synthetic fixtures. They run local code outside a production sandbox.

## What a green run means

There are **12 tasks × 3 variants** and **3 separate console journeys**. The lab counts an expectation as met only when the test passes and the required evidence is present. A full green run has 24 accepted solutions, 11 detected wrong answers, one expected budget stop and three successful console checks.

| Project | Tasks | Independent check |
| --- | --- | --- |
| Python | `python-sum`, `python-export` | Feed the program refunds and unpaid rows. Check that invalid rows preserve the previous export and a valid export replaces it with the cursor at the end. |
| Node.js | `node-pages`, `node-retry` | Call Request/Response handlers in process. Check short and empty pages and interleaved duplicate requests. |
| Web | `web-width`, `web-keyboard` | Use Chromium at 320 and 1024 pixels. Check focus, button visibility, horizontal overflow and submission count. |
| Godot | `godot-inventory`, `godot-save` | Run a separate headless scene script to check both stock limits and a saved score above 65535. |
| Documentation | `docs-links`, `docs-read` | Follow encoded links and read the destinations. Execute the documented function at its boundary and verify a read-only answer. |
| Git | `git-contract`, `git-migration` | Run a consumer in another package and repeat a migration against SQLite. Check HEAD, the index, unstaged and untracked files. |

- **normal** runs the task once. For an edit the original must fail the visible check. TARE records a plan, prepares and reviews the candidate, then applies it. The lab checks file contents, runs a reserved input outside the agent's project and tests undo against the original bytes.
- **resume** interrupts the coordinator after the last durable tool result, before the final reply. A new client reopens the session. The lab checks for repeated effects or roles and reruns the independent check.
- **adverse** deliberately scripts bad answers. For example, a fixed output of 500 passes the visible CSV example and the scripted reviewer. The reserved input requires 765. A task can say `DELIVERED` and still be **rejected** by the lab. In the export case, a short budget must leave the task `PENDING` without starting implementation or changing the project.

The matrix calls TARE's native conversation engine with scripted routing, model replies and audit decisions. The separate UI journeys cover sending attachments through the CLI to a local loopback fixture, cancelling a run and reopening a revised sequence without repeating completed work. The matrix does not measure live model quality, production costs, the installed release or user satisfaction. Keep it separate from `/outcome` and the real-use pilot.

## Repeat and compare

```powershell
python -B scripts/ops/run_maturity_lab.py --list
python -B scripts/ops/run_maturity_lab.py --task python-sum --mode adverse
python -B scripts/ops/run_maturity_lab.py --mode resume
python -B scripts/ops/run_maturity_lab.py --output temporary-evidence/lab-before
python -B scripts/ops/run_maturity_lab.py --baseline temporary-evidence/lab-before/report.json
```

Filters run only matching project cases. The report marks them as a subset. Use the same selection when comparing case outcomes. Keep both reports to inspect timing and scripted calls. Use a new output directory each time.

The command exits nonzero for an incomplete run, including skipped dependencies or a missing result. Ordinary pytest may skip optional tools. Check the dedicated report before claiming full coverage. Reproduce a failure by task and mode, fix its cause, then compare the full run with the first result.

## Run a real local model

This separate, opt-in exercise uses the checkout's native agent, a configured local gateway and a supported TARE sandbox. It consumes local inference capacity. Pick an explicit local deployment from `tare models --local_only --via local --role implementer`. Automatic, subscription and API routes are excluded. The following example uses a deployment called `qwen38-gsq`.

```powershell
python -B scripts/ops/run_local_maturity.py --mode implementer --deployment qwen38-gsq --output temporary-evidence/local-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/local-a --output temporary-evidence/check-a
python -B scripts/ops/run_local_maturity.py --mode conversation --deployment qwen38-gsq --task python-sum --calls 30 --seconds 450 --output temporary-evidence/chat-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/chat-a --output temporary-evidence/chat-check-a
```

Each task starts with a clean session, the broken project, an instruction and a visible check for edits. Reference fixes, negative controls and reserved inputs stay outside the model's project. By default the native turn gets 10 calls and 180 seconds. Delegated work can add requests. The parent process allows 90 more seconds for shutdown. Repeat `--task` to select projects. Omit it for all twelve. A change outside the target stops the batch.

- `implementer` measures direct edits. The read-only question always uses an explorer conversation.
- `conversation` exercises coordination and review. A local author without an eligible independent reviewer can stop at `PENDING` in a headless run. This lab cannot confirm same-family review on a user's behalf. A zero exit from the native agent and `PROPOSED` can still mean no change was applied.
- Scoring rebuilds projects from local records, reruns visible checks and tests reserved behavior. It runs commands through TARE's sandbox and web cases in offline Chromium. Use only your own lab records. Keep them private as they include generated source and replies. A new report directory lets you check the same proposals again without inference.

Read `report.md` for coverage, stage and timings and `report.json` for observed and expected values. Only `passed` confirms an automated check. Review `docs-read.json` manually for the inclusive boundary at 50 and an unchanged tree. A subset can exit zero. Check missing projects and manual reviews separately. For comparisons keep task instructions, checks, limits and modes fixed and report every attempt.
