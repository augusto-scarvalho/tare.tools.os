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

## Replay larger personal and workplace projects

```powershell
python -B scripts/ops/run_maturity_lab.py --projects
python -B scripts/ops/run_maturity_lab.py --projects --mode adverse
python -B scripts/ops/run_maturity_lab.py --task web-tickets --mode resume
```

Each project starts with a working environment and a specific defect. Keep the write target narrow so the lab can also catch changes to data, checks and operator files. The complete `--projects` run has **36 expectations**. Fourteen correct deliveries must pass, seven plausible errors must escape the visible example and fail the independent probe, and fifteen TARE regression checks must pass. The report counts regressions separately. A mode filter runs just seven cases. A task filter selects one project from either catalog.

The store regression starts with an incident log and a dirty Git index. It interrupts the first repair after application and resumes it. A second request in the saved conversation adds itemized receipts across two packages. A separate probe checks credits and totals. Both steps must preserve the operator’s drafts and staging. Model responses are scripted.

| Task | Request | Reserved behavior |
| --- | --- | --- |
| `shop-cancel` | Cancel a repair order in a two-shop SQLite database. | Repeat the request, try a delivered order and a missing one, then inspect stock and order state in both shops. |
| `office-close` | Consolidate monthly CSV exports with unsigned amounts. | Reconcile an overlapping file, duplicate IDs across branches, refunds, pending rows, a prior month and an empty month. |
| `home-restore` | Choose a recoverable home photo backup after power loss. | Reject corrupt bytes even when the file exists. Fall back past missing blobs, empty records and torn JSON. |
| `git-invoice` | Port legacy checkout tax rounding to integer arithmetic. | Compare a second package against the old implementation on credits, half-cent ties and multiple lines. Preserve the dirty Git state. |
| `offline-sync` | Merge notebook events across a restart. | Replay old changes after a deletion, resolve equal revisions and allow a newer edit without mutating inputs. |
| `godot-checkpoint` | Restore progress in a lantern game. | Pause, collect, save and load, revisit a pickup and collect the same ID on another level in headless Godot. |
| `web-tickets` | Repair a support dashboard filter. | In Chromium at 360 and 1280 px, exclude a priority named `pageSize`, switch teams, check ties and vary the thresholds. |

### Why run the regression checks with the projects?

Compare `web-tickets-adverse` with `ticket-browser-repair`. The same wrong JavaScript passes an ordinary example in both. The first test catches it after application in a disposable project. In the second, a planned browser interaction exposes it **before** application. The scripted implementer repairs it with the existing browser grant. The latter starts with a passing baseline so an unrelated permission question cannot mask a second browser prompt.

The numbered rows replay existing tests against the current checkout. They cover interrupted charge records (#453), busy console recovery (#454–455), one intent assessment and a compact Python example (#456–457), declined GUI verification (#458), and planner formatting, graph selection and check scope (#459). The last two budget checks cover a cumulative grant and a stopped shop cancellation. An explicit retry with more time must use the same plan without another planner or coordinator call.

The exercises cover individual changes in larger projects. To build a whole application, use the product lab below. For real local inference, choose the new tasks explicitly with `--task` in `run_local_maturity.py`. The default remains twelve tasks. The scorer reports missing cases within the selected catalog, or both catalogs when records are mixed. Keep the first attempt when refining a request and compare the recorded instructions.

## Check delivery and count interruptions

```powershell
python -B scripts/ops/run_maturity_lab.py --acceptance
```

This separate run measures seven scenarios. It scripts the models, consent decisions, Python sandbox and review outcomes. It exercises the native conversation, the file-based permission handshake and real Chromium. The `execution_questions` field counts permission requests actually published during the implementation call. Reused grants, conversational questions and other phases are excluded.

| Case | Expected questions | Automatic repairs | Expected outcome |
| --- | ---: | ---: | --- |
| README typo | 0 | 0 | Delivered |
| String function with a failing example | 0 | 1 | Delivered |
| Revenue calculation | 0 | 1 | Delivered |
| Page loses the order on reload | 1 | 1 | Delivered |
| Same page with plan confirmation | 2 | 1 | Delivered |
| Browser permission declined | 1 | 0 | Pending |
| Sandbox unavailable for a planned example | 0 | 0 | Pending |

All cases have edit authority and only the default browser case uses plan confirmation. One grant covers the same browser command on a repair within the turn. A mismatch in dialog count, stage or repairs fails the run. In a real conversation, scope, project policy and review independence may require other decisions.

### Planning a small edit

The README case simulates a hosted Jev reply. It checks that the same intent request also asks
whether the edit affects a single passage and preserves meaning. TARE selects the shorter brief
only for the first planning attempt on a fresh delivery. The operator and recorded objective must
name the same existing file of at most 32 KiB in one project. For Markdown, reStructuredText and
AsciiDoc, the cutoffs are 0.70 for delivery and 0.85 for each scope question.

For a Python file the same request asks four questions. A compact brief requires scores of
at least 0.85 for a localized function fix, an explicit input/output example and a string
transformation. The score for changing the public interface must be at most 0.30. The same
delivery threshold applies. The string scenario verifies that an incorrect first candidate
fails the example and the corrected result reaches review. Scores are simulated in this lab.
The host sends no additional project data for these questions.

For example, “Fix the typo Ths in README.md” can qualify. “Change the refund policy in README.md”
changes meaning and should get the full brief. Missing or uncertain scope, a local-only judge and
replanning keep standard planning. Only an intent conflict can trigger the existing intent
clarification. The planner still reads the file, cites the source and records a task. Project
checks, permissions and review still apply. A compact first brief records
`planning_brief: compact` in the planning receipt.

### How TARE selects examples

Ask for a change normally. The planner is directed to reuse relevant project checks and skip examples for wording or covered behavior. When a delivery has uncovered behavior, it can include examples in the plan itself. This requires neither a `.tare/checks.json` edit nor an extra planning session.

- **Python.** Up to three calls to pure functions in planned files with JSON positional inputs and expected results. TARE compares the results in the command sandbox with a 12-second limit and no direct fallback. It does not start servers. For instance, check the revenue of shops A and B separately after a cancellation.
- **Static page.** Up to eight steps ending in an expected visible string. A journey may fill a labeled field, click, select an option, press a key and reload. It runs at 1280 and 360 pixels, checks page errors and horizontal overflow, and saves screenshots. Requires Playwright and Chromium in the project's Python environment. The checker runs as the user outside the command sandbox, with the usual GUI authorization. The browser uses an offline context with up to 32 static files from the plan and cited sources, up to 8 MiB total, including `index.html`. Project GUI checks take precedence. If a browser journey is planned, at least one project GUI check must pass and all required checks must succeed. Skipping every check keeps the candidate pending for `/recheck`. TARE does not ask to run a second command after a refusal. A canvas game or a server-backed application may need dedicated checks.

TARE runs examples on the private candidate after the ordinary checks. A behavioral failure can trigger one automatic repair shared with GUI checks, subject to the limits below. If a planned check cannot run, delivery stays pending. Resolve the cause, then use `/recheck` to verify the retained candidate. Examples cover only the stated behavior. The normal review still applies.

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

## Build and change a whole product

These longer exercises start with an empty project or one sales data file. Use the checkout's Python test environment, pinned satellites, a TARE sandbox and a configured local model. Each command consumes local GPU time. Choose an explicit deployment from `tare models --local_only --via local --role implementer`.

```powershell
python -B scripts/ops/run_product_lab.py farol --deployment qwen38-gsq --change --output temporary-evidence/game-01
python -B scripts/ops/run_product_lab.py oficina --deployment qwen38-gsq --change --output temporary-evidence/shops-01
python -B scripts/ops/run_product_lab.py pulso --deployment qwen38-gsq --change --output temporary-evidence/sales-01
```

The revision shares the initial session budget. Each receipt records elapsed seconds for that turn, new calls in `turn_calls` and the running total in `session_calls`. A missing count is unknown. If the budget expires, inspect the retained project and record any further work as a separate session.

Each run uses the native implementer directly. A session defaults to 45 calls and 1,200 seconds. Only the requested files are writable. The registered check reads required files and compiles Python without importing it. The runner independently checks those files, Python syntax, changes to inputs and missing edits. By default the runner only inspects source files. If the build passes and `--change` is set, it saves `before-change/` and requests a revision in the same session. Inspect `brief.txt`, `build.json`, `change.json` if present, and `project/`. Keep session files private.

After reviewing the four Pulso files, run `python -B scripts/ops/check_pulso.py temporary-evidence/sales-01/project` with Playwright and Chromium installed. This separate check executes the reviewed JavaScript offline. It serves only the four assets from memory, without opening a server. It looks for the three expected numbers in rendered text before any click, then repeats in a fresh browser context with the first payment cancelled in memory. Missing numbers, page errors or horizontal page overflow at 320 or 390 pixels fail the check. On horizontal overflow, `overflow_source` suggests a possible element and container. The measured page width determines whether this check passes. Confirm the labels and interactions separately. Check `before-change/` the same way to distinguish a first-load defect from a regression.

**Without `--browser`, a zero exit only clears the initial file checks.** Review the generated source before exercising it in a disposable environment with synthetic data. Record the first result, requested fixes and any human edits separately.

### Check the first screen and repair it automatically

```powershell
python -B scripts/ops/run_product_lab.py pulso --deployment qwen38-gsq --browser --output temporary-evidence/sales-browser-01
```

This opt-in Pulso run executes generated JavaScript in a fresh, offline Chromium context using Python Playwright. The checker is outside the writable project. After each successful file check it copies the four inputs, verifies their hashes and captures the original and cancelled-payment screens on desktop and mobile. On a test failure the implementer gets one follow-up with the observed failures in the same session. The host repeats both data sets on the revised files. With `--change`, the requested change starts only after the build passes and gets its own single repair within the shared limits. Each turn has a JSON receipt and a separate `screen-<turn>/` folder. Look for `browser.status` equal to `passed`. A repeated failure, no change, unavailable browser, expired budget or changed input stops the run with a nonzero exit. The game and server require their own reviewed checks.

### Require an interface check in a TARE conversation

For Pulso, copy the standalone `scripts/ops/check_pulso.py` to `qa/check_pulso.py` in the project, outside the proposed edit paths. Install Playwright and its Chromium in the project Python environment. Add this entry to `.tare/checks.json` in the original project. Use a trusted verifier appropriate to your project. For a game it could test input and restart. A service could test saving an order twice in a disposable database.

```json
{
  "checks": {
    "screen": {
      "mode": "gui",
      "argv": ["python", "-I", "-B", "qa/check_pulso.py", ".", "--screenshots"],
      "timeout_seconds": 60,
      "repair_on_failure": true
    }
  }
}
```

In an interactive conversation TARE requests the usual desktop permission for this command. Inspect it before approving. A GUI command runs as your account outside the command sandbox. This example opens Chromium headlessly with its browser sandbox enabled. Skipping a required check or losing its executable keeps the work pending. Keep the four screenshot names free in the candidate.

- Exit 0 allows the candidate to proceed to the usual review. Review and application permissions still apply.
- Exit 1 means an observed failure. On a fresh implementation with budget left and no metered parent spend policy, TARE can retry once on the same route. It restores the private patch, passes a bounded diagnostic, and repeats the checks. The original and repaired screenshots stay separate. Both failures count towards the existing failure limit.
- Other exits, a timeout, a check that modifies candidate sources or an unresolved decision stop automatic repair. A verification-only request and `/recheck` never start a repair. Without a planned browser journey, skipping an optional check still allows review.

### Remaining checks

| Project | Independent user journeys |
| --- | --- |
| Farol da Maré | Play through loss, restart and all three rounds. Reload the best score. Rotate a touch viewport between 320×568 and 844×390. Steer while accelerating, release one finger, then pause and resume. Check focus loss. |
| Oficina Clara | Use a fresh SQLite database. Create, search, deliver and cancel orders. Compare revenue by shop. Delay shop A's response until B is selected. Drop the response to a successful save, retry and restart. Confirm a single order and no stale customer data. |
| Pulso | Recompute 96 transactions independently. Expect 69 paid orders, BRL 2,277.81 net and BRL 37.30 average ticket. Check chart units, inclusive dates, refunds, combined filters and an empty day. Export all matching IDs from page two. Check details, mobile width and persisted filters. |

## Try a task as a user

Open the existing project in the console and send the original request once. Answer normal questions
from the information a user would have. Keep the original limits on file changes and permissions.
For example, a request to change only `orders.py` does not authorize saving `.tare/checks.json`.
Let TARE handle its own retries. Record extra questions, time spent waiting and any point where work stops.

Keep the first outcome even if a later attempt succeeds. If the console asks for a workaround, preserve
the request, initial files and result before investigating. Do not tell the agent which runner to use,
edit the plan, move the project or relax permissions to get a pass. Reproduce the failure in a separate
regression test, fix the product and repeat the unchanged task. Verify the result outside the conversation.

The local runner below supplies a visible command for edits. A console user may have no registered
check. Report those runs separately. The shop regression exercises both versions of the plan.

## Run a real local model

This separate, opt-in exercise uses the checkout's native agent, a configured local gateway and a supported TARE sandbox. It consumes local inference capacity. Pick an explicit local deployment from `tare models --local_only --via local --role implementer`. Automatic, subscription and API routes are excluded. The following example uses a deployment called `qwen38-gsq`.

```powershell
python -B scripts/ops/run_local_maturity.py --mode implementer --deployment qwen38-gsq --output temporary-evidence/local-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/local-a --output temporary-evidence/check-a
python -B scripts/ops/run_local_maturity.py --mode conversation --deployment qwen38-gsq --task python-sum --calls 30 --seconds 450 --output temporary-evidence/chat-a
python -B scripts/ops/score_local_maturity.py temporary-evidence/chat-a --output temporary-evidence/chat-check-a
```

Each task starts with a clean session, the broken project, an instruction and a visible check for edits. Reference fixes, negative controls and reserved inputs stay outside the model's project. By default the native turn gets 10 calls and 180 seconds. Delegated work can add requests. The parent process allows 90 more seconds for shutdown. Repeat `--task` to select projects. Omit it for the original twelve. A change outside the target stops the batch.

A request is a recorded model attempt, including delegated work. `Repeats` reuses the same call ID within one journal. `Failures` counts model failures. `Plans` counts coordinator requests to delegate planning, including fresh attempts. Execution questions come from the last saved task delivery. A dash means unavailable. JSON also separates context summaries and invalid deliveries. These counts do not measure billed calls or every dialog in the console.

- `implementer` measures direct edits. The read-only question always uses an explorer conversation.
- `conversation` exercises coordination and review. A local author without an eligible independent reviewer can stop at `PENDING` in a headless run. This lab cannot confirm same-family review on a user's behalf. A zero exit from the native agent and `PROPOSED` can still mean no change was applied.
- Scoring rebuilds projects from local records, reruns visible checks and tests reserved behavior. It runs commands through TARE's sandbox and web cases in offline Chromium. Use only your own lab records. Keep them private as they include generated source and replies. A new report directory lets you check the same proposals again without inference.

Read `report.md` for coverage, stage and timings and `report.json` for observed and expected values. Only `passed` confirms an automated check. Review `docs-read.json` manually for the inclusive boundary at 50 and an unchanged tree. A subset can exit zero. Check missing projects and manual reviews separately. For comparisons keep task instructions, checks, limits and modes fixed and report every attempt.
