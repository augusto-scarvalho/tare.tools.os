# User refutation indicator (`tare models` & `/routes`)

Alongside each route's raw implementer record (`As implementer on this machine`), tare keeps a strictly local, display-only indicator of how often the user has refuted or corrected a route on this machine.

## Hard invariants

- **Display only (`steers_routing = False`):** this indicator never chooses, weights, promotes, or demotes any route. Automatic routing (`tare auto`, `work_units.routes()`, `mixed_plan`) does not read it.
- **Stays local (`nothing_leaves_machine = True`):** every count is derived from local session files on disk, persisted using SHA-256 digests (never raw prompt or reply prose), never uploaded, and turn classification calls **only** the owner's configured local gateway (`turn_engine.local_judge()` via `compute_plane.ninfer_litjev`, which follows `docs/guides/SETUP.md`'s local-model boundary: loopback or the owner's configured local GPU host) — never hosted TypeSafe Jev or any third-party cloud API, even when `TYPESAFE_API_KEY` is configured. Setting `local=False` or `TARE_JEV_SHADOW=off` skips the local judge completely (zero network calls).

## Definition (what counts and what does not)

Before showing any numbers, `tare models` prints the definition below. A route's count is the sum of three deduplicated local signals across `<storage>/agent-sessions/*`:

1. **Applied-delivery corrections (`delivery_corrected`, 0 model calls):**
   - A succeeded `demand(relation='correct')` call in a coordinated session's `journal.jsonl` whose returned `task['prior_delivery']` has `applied == True`.
   - Attributed to the route that delivered the applied change (`prior_delivery['route']`), deduplicated per `(session, receipt)` so later retries on the same task never double-count it.
   - **Excluded:** goal/criteria revisions (`demand(relation='revise')`), continuations (`relation='continue'`), and internal pre-apply audit retries (`applied == False`, which are already counted under `As implementer on this machine`).
2. **Confirmed heads-ups and `/missed` flags (`heads_up_confirmed`, `heads_up_missed`, 0 extra calls):**
   - Reads the session's existing local `heads-up.json` joined to the session's route (`native-agent.json`).
   - Counts a `noted[]` warning when the user labeled it `useful`, **or** when the user sent it back to the model (`asked`) and the model confirmed it after running verification steps (`steps > 0` and `confirmed >= 0.70`, unless explicitly labeled `not_useful`).
   - Counts explicit `/missed` flags (`missed[]`) filed by the user on a reply.
   - Deduplicated per `(session, reply_sha256)`.
3. **Local-judge follow-up turn refutations (`turn_refuted`, strictly local judge only):**
   - After a finished multi-turn exchange in `tare console`, `relay.user_refutation.observe_turn()` runs off the UI thread (independently of whether heads-up notes are enabled).
   - A deterministic zero-call pre-filter skips first turns, host/consent messages, `heads-up` ASK prompts (already tracked by Source 2), and short pure acknowledgments (`ok`, `sim`, `yes`, `continua`, etc.).
   - When the resident local judge is loaded and idle (and `TARE_JEV_SHADOW != 'off'`), it classifies the follow-up turn against the prior assistant reply using the same binary `turn_engine.judge_request` contract as `turn_engine.unanswered()`. Only `refuted` verdicts at `>= 0.85` confidence are recorded.
   - Records are stored in `<session>/user-refutations.json` (`schema: "tare.tools/user-refutations/1"`) with hashes and metadata only (no raw text) and deduplicated against `heads-up.json` reply digests. When no local judge is loaded/idle, Source 3 fails open cleanly with zero calls while Sources 1 and 2 remain active.

## Where it appears

- **`tare models`:** prints the definition before the model list whenever any shown route has refutations, then prints `User refutations on this machine: ...` right below `As implementer on this machine: ...`.
- **`tare models --json`:** adds `user_refutation_record` on routes with local activity and top-level `user_refutation_definition`.
- **`/routes` in `tare console`:** shows `(user refutations here: ...)` in the cell status line beside `(as implementer here: ...)`.
- **CLI inspection / optional local-judge backfill:**

```bash
python -m relay.user_refutation
python -m relay.user_refutation --json
python -m relay.user_refutation --storage /path/to/storage --judge
```
