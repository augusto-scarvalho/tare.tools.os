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
