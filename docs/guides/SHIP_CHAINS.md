# Cross-Repository Ship Chains (`ship-chained-repos-20261104`)

`relay/ship_chain.py` coordinates an ordered, acyclic chain of pull requests across federated repositories (such as `tare.tools.kernel` -> `tare.tools.os` or `tare.tools.specgraph` -> `tare.tools.os`) through `tare ship chain`.

## Safety & Idempotency Guarantees

1. **Fail-closed DAG validation (`tare.tools/ship-chain/1`, `<= 8` steps):**
   - Rejects duplicate step IDs, unknown dependencies, dependency cycles (`SHIP_CHAIN_CYCLE`), invalid satellite names, or `satellite_bump.from_step` missing from `depends_on`.
2. **Strict upstream merge gate:**
   - Downstream steps remain `PENDING` until every dependency in `depends_on` is `MERGED` with a verified 40-character hex `merge_commit_sha`.
   - Any upstream `GONE`, `GIVEN_UP`, `PREFLIGHT_REFUSED`, or `FAILED` state halts downstream steps immediately (`BLOCKED_UPSTREAM_FAILED`).
3. **Exact SHA-pinned satellite bump:**
   - When a step declares `satellite_bump: {"satellite": "<name>", "from_step": "<upstream>"}`, `advance_chain()` runs `scripts/ops/bump_satellite.py bump <name> --ref <merge_commit_sha>` and verifies `git ls-files --stage satellites/<name>` matches the exact upstream SHA (`SHIP_CHAIN_BUMP_SHA_MISMATCH`).
4. **Crash-safe idempotent persistence (`ship-chains.json`):**
   - Persisted atomically beside `ships.json` under `ci_watch.update()` lock; restarting `tare ship chain advance` never bumps, pushes, or opens a step's PR twice.

## CLI Usage

```bash
# Read-only verification of an existing cross-repo PR chain & submodule pin
tare ship chain verify --plan chain.json --format json

# Create, inspect, dry-run, and advance a tracked chain
tare ship chain create --plan chain.json
tare ship chain status --chain-id kernel-to-os
tare ship chain advance --chain-id kernel-to-os --dry-run
tare ship chain advance --chain-id kernel-to-os
tare ship chain list
```
