# Isolated Harbor Evaluation Adapter & Regrade (`AQA-07`)

Opt-in, observation-only evaluation adapter over preserved candidate artifacts (`relay/harbor_eval.py`, `tare harbor-eval`).

Harbor provides isolated verifier execution and provenance-bound regrading without ever re-running the agent (`agent_rerun=False`, zero model calls). **Tare retains identity, policy, and admission authority** (`authority_granted=False`, `effects_authorized=False`, `admission_granted=False`, `evidence_only=True`).

## 1. Effective isolation profile & boundaries

- **Isolated mode only (fail-closed):** `resolve_isolation_profile()` requires `mode="isolated"` and `allow_network=False`; legacy `shared` execution is refused (`ISOLATION_PROFILE_UNISOLATED`).
- **Process-tree containment:**
  - **Windows (`windows_job_isolated`):** spawns the verifier inside a dedicated Win32 Job Object (`JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE`) released via a post-assignment bootstrap gate (eliminating spawn races), probes active PIDs after exit (`QueryInformationJobObject`), flags `RESIDUAL_PROCESS_DETECTED`, and terminates the entire job (`cleanup_verified=True`).
  - **Linux / POSIX (`posix_pgrp_isolated`):** spawns the verifier in a new session/process group (`start_new_session=True`), probes `os.killpg(pgid, 0)` after exit, flags `RESIDUAL_PROCESS_DETECTED`, and sends `SIGKILL` to the group.
- **Sanitized staging & stripped environment:**
  - Candidate artifacts (Harbor bundles with `artifact.json` or preserved Tare custody `units/*/receipt.json`) are copied read-only into a fresh disposable staging directory without following symlinks or Windows NTFS junctions (`ISOLATION_BOUNDARY_VIOLATION`).
  - Pre-existing reward files (`reward.json`, `reward.txt`, `score.json`, `verifier_result.json`, `harbor_reward.json`) inside candidate trees are purged and flagged (`STALE_REWARD_DETECTED`).
  - Verifier scripts are staged separately as read-only, checked against optional `--verifier-sha256` before execution, and re-hashed after execution (`GRADER_TAMPERED`).
  - Operator secrets and provider environment variables (`*KEY*`, `*TOKEN*`, `*SECRET*`, `TARE_*`, etc.) are stripped; `TMP`/`HOME`/`USERPROFILE` point strictly inside the disposable staging directory.
- **Declared OS limits:** the standalone Harbor adapter isolates disposable staging, symlinks/junctions at or inside the artifact (and full ancestor link checks on `--out`), stale rewards, read-only verifier digests, pre-run AQA-06 receipt inspection, stripped credential environments, and OS process trees (`windows_job_isolated` / `posix_pgrp_isolated`). It does **not** create a kernel network namespace, AppContainer, or POSIX PID namespace (`os_network_blocked=False`, `os_filesystem_sandbox=False`; on POSIX, children calling `setsid()` can leave the verifier process group), and `MAX_OUTPUT_BYTES` bounds post-execution log reads rather than imposing a live disk-write quota during execution (bounded by the wall timeout); compose with Tare's MXC/bubblewrap confinement before running untrusted adversarial verifier binaries.
- **Honest reward & contract-oracle semantics:**
  - Missing/empty/null rewards emit `UNKNOWN_REWARD`; malformed, non-finite, out-of-range, or exit-code-contradictory rewards emit `INVALID_REWARD`; timeouts/launch errors emit `INFRA_ERROR`. None ever vanish or collapse to `PASS`.
  - Composes `relay.contract_oracles` (`AQA-06`) over staged unit receipts and verifier outputs so a valid numeric reward (`reward=1.0`) still cannot mask `ZERO_TEST_EXECUTION`, `NOOP_APPLIED_CANDIDATE`, or `OUT_OF_SCOPE_MUTATION` (`CONTRACT_VIOLATION`).

## 2. CLI usage (`tare harbor-eval`)

```powershell
# Evaluate one preserved artifact or Tare custody unit directory (0 agent calls)
tare harbor-eval evaluate --artifact path\to\artifact --verifier path\to\verify.py --out obs_v1.json

# Regrade the exact same preserved artifact under a new verifier version (fails closed on artifact drift)
tare harbor-eval regrade --receipt obs_v1.json --verifier path\to\verify_v2.py --verifier-version v2 --out obs_v2.json

# Run the AQA-07 qualification suite (3 development smoke cases or 12 evaluation scenarios + regrade parity)
tare harbor-eval qualify --stage development
tare harbor-eval qualify --stage evaluation --out aqa07_qualification.json
```

## 3. Qualification metrics & rollback

`tare harbor-eval qualify --stage evaluation` compares the isolated Harbor adapter against the native shared baseline across 12 deterministic scenarios (controls, stale reward, pre/in-run grader tamper, incomplete artifact, symlink/junction escape, residual background process, infra timeout, unknown reward, invalid reward, and AQA-06 zero-test false green) plus `v1->v1` and `v1->v2` regrades:

- **`ADOPT_OPT_IN`** requires `verifier_integrity == 1.0`, `evidence_coverage == 1.0`, `false_blocks == 0`, and `regrade_parity == 1.0`.
- **Rollback:** stop invoking `tare harbor-eval` and evaluate preserved artifacts with the native verifier; the main runtime is never modified or coupled.
