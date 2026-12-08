"""I2I-01 / I2I-02 / I2I-03 / I2I-05 scoped incumbent N -> N+1 rotation contract, CAS/freeze/replay/rollback
ledger, capability-aware paired shadow/canary qualification, and isolated multi-scope registry.

Composes existing custody primitives (`compute_plane.native_journal.custody_lock`) without creating
any autonomous promotion daemon or bypassing explicit operator confirmation (`auto_adopt` is forbidden).
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import math
import os
from pathlib import Path
import re
import threading
import time

from compute_plane.native_journal import custody_lock

SPEC_SCHEMA = 'tare.tools/i2i-transition-spec/1'
STATE_SCHEMA = 'tare.tools/i2i-rotation-state/1'
SHADOW_SCHEMA = 'tare.tools/i2i-shadow-canary/1'
ROLLBACK_SCHEMA = 'tare.tools/i2i-rollback-receipt/1'
_HEX64 = re.compile(r'^[0-9a-f]{64}$')
_SAFE_ID = re.compile(r'^[A-Za-z0-9._:/-]{1,128}$')


_PATH_LOCKS_GUARD = threading.Lock()
_PATH_LOCKS: dict[Path, threading.Lock] = {}


@contextlib.contextmanager
def _ledger_lock(root: Path):
    key = Path(root).resolve()
    with _PATH_LOCKS_GUARD:
        tlock = _PATH_LOCKS.get(key)
        if tlock is None:
            tlock = threading.Lock()
            _PATH_LOCKS[key] = tlock
    with tlock, custody_lock(root):
        yield


def _sha256(obj) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def _atomic_write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f'.{os.getpid()}.{threading.get_ident()}.{time.monotonic_ns()}.tmp')
    payload = json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False, allow_nan=False).encode('utf-8')
    try:
        with tmp.open('wb') as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    if hasattr(os, 'O_DIRECTORY'):
        try:
            dir_fd = os.open(str(path.parent), os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass


def _check_id(value, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.match(value):
        raise ValueError(f'I2I_INVALID_{label.upper()}: {value!r}')
    return value


def _check_sha(value, label: str) -> str:
    if not isinstance(value, str) or not _HEX64.match(value):
        raise ValueError(f'I2I_INVALID_{label.upper()}: expected 64-hex sha256')
    return value


def _normalize_capabilities(value, label: str) -> list[str]:
    if not isinstance(value, (list, tuple, set, frozenset)):
        raise ValueError(f'I2I_INVALID_{label.upper()}: expected sequence of capability names')
    cleaned: list[str] = []
    for item in value:
        cleaned.append(_check_id(item, label))
    return sorted(set(cleaned))


def build_transition_spec(
    *,
    transition_id: str,
    scope: str,
    incumbent_id: str,
    incumbent_sha256: str,
    candidate_id: str,
    candidate_sha256: str,
    expected_generation: int,
    canary_percent: int = 10,
    auto_adopt: bool = False,
    required_capabilities: list[str] | tuple[str, ...] | None = None,
) -> dict:
    """I2I-01 / I2I-05: Build and validate an immutable N -> N+1 transition specification (zero auto-adoption)."""
    if auto_adopt is not False:
        raise ValueError('I2I_AUTO_ADOPT_FORBIDDEN: transitions require explicit operator confirmation')
    tid = _check_id(transition_id, 'transition_id')
    sc = _check_id(scope, 'scope')
    inc_id = _check_id(incumbent_id, 'incumbent_id')
    inc_sha = _check_sha(incumbent_sha256, 'incumbent_sha256')
    cand_id = _check_id(candidate_id, 'candidate_id')
    cand_sha = _check_sha(candidate_sha256, 'candidate_sha256')
    if inc_id == cand_id and inc_sha == cand_sha:
        raise ValueError('I2I_NOOP_TRANSITION: candidate must differ from incumbent by id or sha256')
    if type(expected_generation) is not int or expected_generation < 1:
        raise ValueError('I2I_INVALID_EXPECTED_GENERATION')
    if type(canary_percent) is not int or not (1 <= canary_percent <= 50):
        raise ValueError('I2I_INVALID_CANARY_PERCENT: must be integer in 1..50')
    req_caps = _normalize_capabilities(required_capabilities, 'required_capabilities') if required_capabilities is not None else None
    spec = {
        'schema': SPEC_SCHEMA,
        'transition_id': tid,
        'scope': sc,
        'incumbent_id': inc_id,
        'incumbent_sha256': inc_sha,
        'candidate_id': cand_id,
        'candidate_sha256': cand_sha,
        'expected_generation': expected_generation,
        'canary_percent': canary_percent,
        'auto_adopt': False,
    }
    if req_caps:
        spec['required_capabilities'] = req_caps
    spec['spec_sha256'] = _sha256({k: v for k, v in spec.items() if k != 'spec_sha256'})
    return spec


def validate_transition_spec(spec: dict) -> dict:
    if not isinstance(spec, dict) or spec.get('schema') != SPEC_SCHEMA:
        raise ValueError('I2I_INVALID_SPEC_SCHEMA')
    rebuilt = build_transition_spec(
        transition_id=spec.get('transition_id'),
        scope=spec.get('scope'),
        incumbent_id=spec.get('incumbent_id'),
        incumbent_sha256=spec.get('incumbent_sha256'),
        candidate_id=spec.get('candidate_id'),
        candidate_sha256=spec.get('candidate_sha256'),
        expected_generation=spec.get('expected_generation'),
        canary_percent=spec.get('canary_percent', 10),
        auto_adopt=spec.get('auto_adopt', False),
        required_capabilities=spec.get('required_capabilities'),
    )
    if spec.get('spec_sha256') != rebuilt['spec_sha256']:
        raise ValueError('I2I_SPEC_DIGEST_MISMATCH')
    return rebuilt


def evaluate_shadow_canary(
    spec: dict,
    paired_observations: list[dict],
    *,
    min_pairs: int = 10,
    max_error_delta: float = 0.02,
    max_latency_ratio: float = 1.50,
    min_quality_delta: float = 0.0,
    candidate_capabilities: list[str] | tuple[str, ...] | set[str] | None = None,
) -> dict:
    """I2I-03: Read-only paired shadow qualification producing a bounded canary/rollback verdict.

    Never mutates state or grants promotion authority (`authority_granted = False`, `auto_adopted = False`).
    Each observation must supply paired `incumbent` and `candidate` dicts (`ok: bool`, `latency_ms: float >= 0`,
    optional `score: float`, optional `hard_veto: bool`).
    """
    valid_spec = validate_transition_spec(spec)
    if type(min_pairs) is not int or min_pairs < 1:
        raise ValueError('I2I_INVALID_MIN_PAIRS')
    for label, val, floor in (
        ('max_error_delta', max_error_delta, 0.0),
        ('max_latency_ratio', max_latency_ratio, 0.0),
    ):
        if type(val) not in (int, float) or not math.isfinite(float(val)) or float(val) < floor:
            raise ValueError(f'I2I_INVALID_{label.upper()}')
    if type(min_quality_delta) not in (int, float) or not math.isfinite(float(min_quality_delta)):
        raise ValueError('I2I_INVALID_MIN_QUALITY_DELTA')
    if not isinstance(paired_observations, (list, tuple)):
        raise ValueError('I2I_PAIRED_OBSERVATIONS_INVALID')

    n = len(paired_observations)
    inc_err = cand_err = cand_vetoes = 0
    inc_lat: list[float] = []
    cand_lat: list[float] = []
    inc_scores: list[float] = []
    cand_scores: list[float] = []

    for i, pair in enumerate(paired_observations):
        if not isinstance(pair, dict) or not isinstance(pair.get('incumbent'), dict) or not isinstance(pair.get('candidate'), dict):
            raise ValueError(f'I2I_PAIR_INVALID[{i}]')
        inc, cand = pair['incumbent'], pair['candidate']
        if type(inc.get('ok')) is not bool or type(cand.get('ok')) is not bool:
            raise ValueError(f'I2I_PAIR_OK_BOOLEAN_REQUIRED[{i}]')
        if not inc['ok']:
            inc_err += 1
        if not cand['ok']:
            cand_err += 1
        if 'hard_veto' in cand:
            if type(cand['hard_veto']) is not bool:
                raise ValueError(f'I2I_PAIR_HARD_VETO_BOOLEAN_REQUIRED[{i}]')
            if cand['hard_veto'] is True:
                cand_vetoes += 1
        for side, bucket in ((inc, inc_lat), (cand, cand_lat)):
            lat = side.get('latency_ms', 0.0)
            if type(lat) not in (int, float) or not math.isfinite(float(lat)) or float(lat) < 0.0:
                raise ValueError(f'I2I_PAIR_LATENCY_INVALID[{i}]')
            bucket.append(float(lat))
        if 'score' in inc or 'score' in cand:
            if (type(inc.get('score')) not in (int, float) or type(cand.get('score')) not in (int, float)
                    or not math.isfinite(float(inc['score'])) or not math.isfinite(float(cand['score']))):
                raise ValueError(f'I2I_PAIR_SCORE_INVALID[{i}]')
            inc_scores.append(float(inc['score']))
            cand_scores.append(float(cand['score']))

    raw_inc_err = (inc_err / n) if n else None
    raw_cand_err = (cand_err / n) if n else None
    raw_err_delta = (raw_cand_err - raw_inc_err) if n else None
    raw_inc_lat = (sum(inc_lat) / n) if n else None
    raw_cand_lat = (sum(cand_lat) / n) if n else None
    if raw_inc_lat is not None and raw_cand_lat is not None:
        if not math.isfinite(raw_inc_lat) or not math.isfinite(raw_cand_lat):
            raise ValueError('I2I_PAIR_LATENCY_OVERFLOW')
        if raw_inc_lat > 0.0:
            raw_lat_ratio = raw_cand_lat / raw_inc_lat
        elif raw_cand_lat > 0.0:
            raw_lat_ratio = float('inf')
        else:
            raw_lat_ratio = 1.0
    else:
        raw_lat_ratio = None

    raw_qual_delta = ((sum(cand_scores) - sum(inc_scores)) / len(inc_scores)) if inc_scores else None
    if raw_qual_delta is not None and not math.isfinite(raw_qual_delta):
        raise ValueError('I2I_PAIR_SCORE_OVERFLOW')

    inc_err_rate = round(raw_inc_err, 4) if raw_inc_err is not None else None
    cand_err_rate = round(raw_cand_err, 4) if raw_cand_err is not None else None
    err_delta = round(raw_err_delta, 4) if raw_err_delta is not None else None
    inc_lat_mean = round(raw_inc_lat, 4) if raw_inc_lat is not None else None
    cand_lat_mean = round(raw_cand_lat, 4) if raw_cand_lat is not None else None
    lat_ratio = (
        round(raw_lat_ratio, 4)
        if (raw_lat_ratio is not None and math.isfinite(raw_lat_ratio))
        else None
    )
    qual_delta = round(raw_qual_delta, 4) if raw_qual_delta is not None else None

    req_caps = list(valid_spec.get('required_capabilities') or [])
    missing_caps: list[str] = []
    if req_caps:
        if candidate_capabilities is None:
            missing_caps = list(req_caps)
        else:
            cand_caps = set(_normalize_capabilities(candidate_capabilities, 'candidate_capabilities'))
            missing_caps = [cap for cap in req_caps if cap not in cand_caps]
    elif candidate_capabilities is not None:
        _normalize_capabilities(candidate_capabilities, 'candidate_capabilities')

    reasons: list[str] = []
    if missing_caps:
        verdict = 'ROLLBACK'
        reasons.append(f"missing_capabilities={','.join(missing_caps)}")
    elif cand_vetoes > 0:
        verdict = 'ROLLBACK'
        reasons.append(f'candidate_hard_vetoes={cand_vetoes}')
    elif n < min_pairs:
        verdict = 'SHADOW_ONLY'
        reasons.append(f'insufficient_pairs={n}<{min_pairs}')
    elif raw_err_delta is not None and raw_err_delta > float(max_error_delta):
        verdict = 'ROLLBACK'
        reasons.append(f'error_rate_regression={err_delta:+.4f}>{max_error_delta}')
    elif raw_lat_ratio is not None and raw_lat_ratio > float(max_latency_ratio):
        verdict = 'KEEP_INCUMBENT'
        reasons.append(
            f'latency_ratio={"inf" if not math.isfinite(raw_lat_ratio) else f"{raw_lat_ratio:.2f}"}x>{max_latency_ratio:.2f}x'
        )
    elif raw_qual_delta is not None and raw_qual_delta < float(min_quality_delta):
        verdict = 'KEEP_INCUMBENT'
        reasons.append(f'quality_delta={qual_delta:+.4f}<{min_quality_delta}')
    else:
        verdict = 'CANARY_READY'
        reasons.append('paired_shadow_gates_passed')

    report = {
        'schema': SHADOW_SCHEMA,
        'authority_granted': False,
        'auto_adopted': False,
        'promotion_requires_explicit_operator_action': True,
        'transition_id': valid_spec['transition_id'],
        'spec_sha256': valid_spec['spec_sha256'],
        'scope': valid_spec['scope'],
        'pairs_evaluated': n,
        'min_pairs_required': min_pairs,
        'candidate_hard_vetoes': cand_vetoes,
        'incumbent_error_rate': inc_err_rate,
        'candidate_error_rate': cand_err_rate,
        'error_rate_delta': err_delta,
        'incumbent_mean_latency_ms': inc_lat_mean,
        'candidate_mean_latency_ms': cand_lat_mean,
        'latency_ratio': lat_ratio,
        'quality_delta': qual_delta,
        'verdict': verdict,
        'reasons': reasons,
    }
    if req_caps:
        report['required_capabilities'] = req_caps
        report['missing_capabilities'] = missing_caps
    report['qualification_sha256'] = _sha256({k: v for k, v in report.items() if k != 'qualification_sha256'})
    return report


class RotationLedger:
    """I2I-02: Durable atomic CAS / freeze / idempotent-replay / rollback controller for one scoped incumbent."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.state_path = self.root / 'rotation-state.json'

    def _load_unlocked(self) -> dict:
        if not self.state_path.is_file():
            raise ValueError('I2I_LEDGER_UNINITIALIZED')
        try:
            data = json.loads(self.state_path.read_text(encoding='utf-8'))
        except (OSError, ValueError) as exc:
            raise ValueError(f'I2I_STATE_CORRUPT: {exc}') from exc
        if (not isinstance(data, dict) or data.get('schema') != STATE_SCHEMA
                or type(data.get('generation')) is not int or data['generation'] < 1
                or data.get('phase') not in ('INCUMBENT', 'CANARY')
                or type(data.get('frozen')) is not bool
                or not isinstance(data.get('applied_transitions'), dict)
                or not isinstance(data.get('applied_promotions'), dict)
                or not isinstance(data.get('history'), list)):
            raise ValueError('I2I_STATE_SCHEMA_INVALID')
        _check_id(data.get('scope'), 'scope')
        _check_id(data.get('active_id'), 'active_id')
        _check_sha(data.get('active_sha256'), 'active_sha256')
        prev_id, prev_sha = data.get('previous_id'), data.get('previous_sha256')
        if (prev_id is None) != (prev_sha is None):
            raise ValueError('I2I_STATE_SCHEMA_INVALID')
        if prev_id is not None:
            _check_id(prev_id, 'previous_id')
            _check_sha(prev_sha, 'previous_sha256')
        if data['phase'] == 'CANARY':
            canary = data.get('canary')
            if not isinstance(canary, dict):
                raise ValueError('I2I_STATE_SCHEMA_INVALID')
            _check_id(canary.get('transition_id'), 'canary_transition_id')
            _check_sha(canary.get('spec_sha256'), 'canary_spec_sha256')
            _check_id(canary.get('candidate_id'), 'canary_candidate_id')
            _check_sha(canary.get('candidate_sha256'), 'canary_candidate_sha256')
        elif data.get('canary') is not None:
            raise ValueError('I2I_STATE_SCHEMA_INVALID')
        return data

    def initialize(self, *, scope: str, incumbent_id: str, incumbent_sha256: str) -> dict:
        sc = _check_id(scope, 'scope')
        inc_id = _check_id(incumbent_id, 'incumbent_id')
        inc_sha = _check_sha(incumbent_sha256, 'incumbent_sha256')
        self.root.mkdir(parents=True, exist_ok=True)
        with _ledger_lock(self.root):
            if self.state_path.is_file():
                existing = self._load_unlocked()
                if (existing['scope'] == sc and existing['active_id'] == inc_id
                        and existing['active_sha256'] == inc_sha and existing['generation'] == 1):
                    return existing
                raise ValueError('I2I_LEDGER_ALREADY_INITIALIZED')
            state = {
                'schema': STATE_SCHEMA,
                'scope': sc,
                'generation': 1,
                'phase': 'INCUMBENT',
                'frozen': False,
                'freeze_reason': None,
                'active_id': inc_id,
                'active_sha256': inc_sha,
                'previous_id': None,
                'previous_sha256': None,
                'canary': None,
                'applied_transitions': {},
                'applied_promotions': {},
                'history': [{
                    'generation': 1,
                    'action': 'INITIALIZE',
                    'active_id': inc_id,
                    'active_sha256': inc_sha,
                    'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                }],
            }
            _atomic_write_json(self.state_path, state)
            return state

    def state(self) -> dict:
        with _ledger_lock(self.root):
            return self._load_unlocked()

    def freeze(self, *, reason: str, expected_generation: int) -> dict:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('I2I_FREEZE_REASON_REQUIRED')
        with _ledger_lock(self.root):
            st = self._load_unlocked()
            if st['generation'] != expected_generation:
                raise ValueError(f"I2I_CAS_CONFLICT: expected generation {expected_generation}, found {st['generation']}")
            st['frozen'] = True
            st['freeze_reason'] = reason.strip()[:300]
            st['generation'] += 1
            st['history'].append({
                'generation': st['generation'],
                'action': 'FREEZE',
                'reason': st['freeze_reason'],
                'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            })
            _atomic_write_json(self.state_path, st)
            return st

    def unfreeze(self, *, reason: str, expected_generation: int, operator_confirmed: bool = False) -> dict:
        if operator_confirmed is not True:
            raise ValueError('I2I_OPERATOR_CONFIRMATION_REQUIRED')
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('I2I_UNFREEZE_REASON_REQUIRED')
        with _ledger_lock(self.root):
            st = self._load_unlocked()
            if st['generation'] != expected_generation:
                raise ValueError(f"I2I_CAS_CONFLICT: expected generation {expected_generation}, found {st['generation']}")
            st['frozen'] = False
            st['freeze_reason'] = None
            st['generation'] += 1
            st['history'].append({
                'generation': st['generation'],
                'action': 'UNFREEZE',
                'reason': reason.strip()[:300],
                'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            })
            _atomic_write_json(self.state_path, st)
            return st

    def start_canary(self, spec: dict, qualification: dict, *, operator_confirmed: bool = False) -> dict:
        """Promote a qualified transition into bounded canary mode under CAS + freeze + idempotent replay checks."""
        if operator_confirmed is not True:
            raise ValueError('I2I_OPERATOR_CONFIRMATION_REQUIRED')
        valid = validate_transition_spec(spec)
        if not isinstance(qualification, dict) or qualification.get('schema') != SHADOW_SCHEMA:
            raise ValueError('I2I_QUALIFICATION_SCHEMA_INVALID')
        expected_qsha = _sha256({k: v for k, v in qualification.items() if k != 'qualification_sha256'})
        if qualification.get('qualification_sha256') != expected_qsha:
            raise ValueError('I2I_QUALIFICATION_DIGEST_MISMATCH')
        if qualification.get('spec_sha256') != valid['spec_sha256']:
            raise ValueError('I2I_QUALIFICATION_SPEC_MISMATCH')
        if qualification.get('scope') != valid['scope'] or qualification.get('transition_id') != valid['transition_id']:
            raise ValueError('I2I_QUALIFICATION_IDENTITY_MISMATCH')
        if qualification.get('verdict') != 'CANARY_READY':
            raise ValueError(f"I2I_QUALIFICATION_NOT_READY: {qualification.get('verdict')}")
        q_pairs = qualification.get('pairs_evaluated')
        q_min = qualification.get('min_pairs_required')
        if (type(q_pairs) is not int or type(q_min) is not int or q_min < 1 or q_pairs < q_min
                or qualification.get('candidate_hard_vetoes') != 0
                or qualification.get('authority_granted') is not False
                or qualification.get('auto_adopted') is not False):
            raise ValueError('I2I_QUALIFICATION_INCONSISTENT_INVARIANTS')

        with _ledger_lock(self.root):
            st = self._load_unlocked()
            # Idempotent replay check before CAS/freeze checks so identical retries return the recorded receipt.
            prev_rec = st['applied_transitions'].get(valid['transition_id'])
            if prev_rec is not None:
                if prev_rec['spec_sha256'] != valid['spec_sha256']:
                    raise ValueError(f"I2I_REPLAY_CONFLICT: transition {valid['transition_id']} already bound to another spec")
                return {**prev_rec, 'replayed': True}
            if st['frozen']:
                raise ValueError(f"I2I_FROZEN: {st['freeze_reason']}")
            if st['phase'] != 'INCUMBENT' or st.get('canary') is not None:
                raise ValueError('I2I_CANARY_ALREADY_ACTIVE')
            if st['scope'] != valid['scope']:
                raise ValueError('I2I_SCOPE_MISMATCH')
            if st['generation'] != valid['expected_generation']:
                raise ValueError(f"I2I_CAS_CONFLICT: expected generation {valid['expected_generation']}, found {st['generation']}")
            if st['active_id'] != valid['incumbent_id'] or st['active_sha256'] != valid['incumbent_sha256']:
                raise ValueError('I2I_INCUMBENT_MISMATCH')

            # Preserve st['previous_id']/st['previous_sha256'] untouched until promote_active so aborting
            # a B->C canary never erases the A rollback path.
            st['generation'] += 1
            st['phase'] = 'CANARY'
            st['canary'] = {
                'transition_id': valid['transition_id'],
                'spec_sha256': valid['spec_sha256'],
                'candidate_id': valid['candidate_id'],
                'candidate_sha256': valid['candidate_sha256'],
                'canary_percent': valid['canary_percent'],
                'qualification_sha256': qualification['qualification_sha256'],
            }
            receipt = {
                'transition_id': valid['transition_id'],
                'spec_sha256': valid['spec_sha256'],
                'action': 'START_CANARY',
                'generation': st['generation'],
                'phase': 'CANARY',
                'active_id': st['active_id'],
                'candidate_id': valid['candidate_id'],
                'canary_percent': valid['canary_percent'],
                'replayed': False,
                'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
            st['applied_transitions'][valid['transition_id']] = receipt
            st['history'].append(receipt)
            _atomic_write_json(self.state_path, st)
            return receipt

    def promote_active(self, *, transition_id: str, expected_generation: int, operator_confirmed: bool = False) -> dict:
        """Complete an active CANARY -> INCUMBENT N+1 promotion under CAS + freeze + explicit operator consent."""
        if operator_confirmed is not True:
            raise ValueError('I2I_OPERATOR_CONFIRMATION_REQUIRED')
        tid = _check_id(transition_id, 'transition_id')
        with _ledger_lock(self.root):
            st = self._load_unlocked()
            promotions = st.setdefault('applied_promotions', {})
            if tid in promotions:
                return {**promotions[tid], 'replayed': True}
            if st['frozen']:
                raise ValueError(f"I2I_FROZEN: {st['freeze_reason']}")
            if st['phase'] != 'CANARY' or not isinstance(st.get('canary'), dict) or st['canary']['transition_id'] != tid:
                raise ValueError('I2I_NO_MATCHING_CANARY')
            if st['generation'] != expected_generation:
                raise ValueError(f"I2I_CAS_CONFLICT: expected generation {expected_generation}, found {st['generation']}")

            canary = st['canary']
            st['previous_id'] = st['active_id']
            st['previous_sha256'] = st['active_sha256']
            st['active_id'] = canary['candidate_id']
            st['active_sha256'] = canary['candidate_sha256']
            st['phase'] = 'INCUMBENT'
            st['canary'] = None
            st['generation'] += 1
            receipt = {
                'transition_id': tid,
                'spec_sha256': canary['spec_sha256'],
                'action': 'PROMOTE_ACTIVE',
                'generation': st['generation'],
                'active_id': st['active_id'],
                'active_sha256': st['active_sha256'],
                'previous_id': st['previous_id'],
                'previous_sha256': st['previous_sha256'],
                'replayed': False,
                'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
            promotions[tid] = receipt
            st['history'].append(receipt)
            _atomic_write_json(self.state_path, st)
            return receipt

    def rollback(self, *, reason: str, expected_generation: int, freeze_on_rollback: bool = True) -> dict:
        """I2I-02: Emergency rollback allowed EVEN WHEN FROZEN. Restores prior pinned incumbent atomically."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('I2I_ROLLBACK_REASON_REQUIRED')
        with _ledger_lock(self.root):
            st = self._load_unlocked()
            if st['generation'] != expected_generation:
                raise ValueError(f"I2I_CAS_CONFLICT: expected generation {expected_generation}, found {st['generation']}")
            if st['phase'] == 'CANARY' and isinstance(st.get('canary'), dict):
                restored_id = st['active_id']
                restored_sha = st['active_sha256']
                reverted_id = st['canary']['candidate_id']
                reverted_sha = st['canary']['candidate_sha256']
            elif st.get('previous_id') and st.get('previous_sha256'):
                reverted_id, reverted_sha = st['active_id'], st['active_sha256']
                restored_id, restored_sha = st['previous_id'], st['previous_sha256']
                st['active_id'], st['active_sha256'] = restored_id, restored_sha
            else:
                raise ValueError('I2I_NOTHING_TO_ROLLBACK')

            st['phase'] = 'INCUMBENT'
            st['canary'] = None
            if freeze_on_rollback:
                st['frozen'] = True
                st['freeze_reason'] = f'rollback: {reason.strip()[:240]}'
            st['generation'] += 1
            receipt = {
                'schema': ROLLBACK_SCHEMA,
                'scope': st['scope'],
                'generation': st['generation'],
                'action': 'ROLLBACK',
                'reason': reason.strip()[:300],
                'reverted_id': reverted_id,
                'reverted_sha256': reverted_sha,
                'restored_id': restored_id,
                'restored_sha256': restored_sha,
                'frozen': st['frozen'],
                'at_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            }
            receipt['rollback_sha256'] = _sha256({k: v for k, v in receipt.items() if k != 'rollback_sha256'})
            st['history'].append(receipt)
            _atomic_write_json(self.state_path, st)
            return receipt


class ScopedRotationRegistry:
    """I2I-05: Manage independent RotationLedger instances across multiple scopes under one root directory.

    Each scope gets a collision-free isolated directory (`<slug>-<sha256(scope)[:12]>`) with its own
    custody lock and durable state file. Corrupting or freezing one scope never blocks other scopes.
    """

    def __init__(self, root: Path):
        self.root = Path(root)
        self.scopes_root = self.root / 'scopes'

    def scope_dir(self, scope: str) -> Path:
        sc = _check_id(scope, 'scope')
        if '..' in sc.split('/'):
            raise ValueError(f'I2I_INVALID_SCOPE: {scope!r}')
        slug = re.sub(r'[^A-Za-z0-9._-]+', '_', sc).strip('._-')[:48] or 'scope'
        digest = hashlib.sha256(sc.encode('utf-8')).hexdigest()[:12]
        return self.scopes_root / f'{slug}-{digest}'

    def ledger(self, scope: str) -> RotationLedger:
        return RotationLedger(self.scope_dir(scope))

    def inspect_scopes(self) -> dict:
        """Read-only snapshot of every scope directory under `scopes_root`, surfacing any corrupt ledgers explicitly."""
        scopes: list[dict] = []
        corrupt: list[dict] = []
        if not self.scopes_root.is_dir():
            return {'scopes': scopes, 'corrupt': corrupt}
        for entry in sorted(self.scopes_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            led = RotationLedger(entry)
            if not led.state_path.is_file():
                continue
            try:
                st = led.state()
            except (ValueError, OSError) as exc:
                corrupt.append({'dir': entry.name, 'error': str(exc)})
                continue
            canary = st.get('canary') if isinstance(st.get('canary'), dict) else None
            scopes.append({
                'scope': st['scope'],
                'generation': st['generation'],
                'phase': st['phase'],
                'frozen': st['frozen'],
                'freeze_reason': st.get('freeze_reason'),
                'active_id': st['active_id'],
                'active_sha256': st['active_sha256'],
                'canary_candidate_id': canary.get('candidate_id') if canary else None,
            })
        scopes.sort(key=lambda row: row['scope'])
        return {'scopes': scopes, 'corrupt': corrupt}

    def list_scopes(self) -> list[dict]:
        return self.inspect_scopes()['scopes']

    def freeze_all(self, *, reason: str) -> dict:
        """Emergency operator circuit-breaker freezing every initialized scope independently."""
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError('I2I_FREEZE_REASON_REQUIRED')
        frozen: list[dict] = []
        errors: list[dict] = []
        if not self.scopes_root.is_dir():
            return {'frozen': frozen, 'errors': errors}
        for entry in sorted(self.scopes_root.iterdir(), key=lambda p: p.name):
            if not entry.is_dir():
                continue
            led = RotationLedger(entry)
            if not led.state_path.is_file():
                continue
            try:
                st = led.state()
                updated = led.freeze(reason=reason, expected_generation=st['generation'])
                frozen.append({'scope': updated['scope'], 'generation': updated['generation'], 'frozen': updated['frozen']})
            except (ValueError, OSError) as exc:
                errors.append({'dir': entry.name, 'error': str(exc)})
        return {'frozen': frozen, 'errors': errors}
