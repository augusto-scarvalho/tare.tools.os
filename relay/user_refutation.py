"""Strictly local, display-only indicator of how often the user refutes or corrects a model route.

Definition (established before any counts are shown):
A user refutation on this machine counts three strictly local signals per route:
1. Applied-delivery correction (`delivery_corrected`, 0 model calls):
   A succeeded `demand(relation='correct')` call in a coordinated session's `journal.jsonl` whose
   returned `task['prior_delivery']` has `applied == True`. Attributed to the route that delivered
   the applied change (`prior_delivery['route']`, canonicalized through `native_catalog.LOCAL`) and
   deduplicated per `(session, receipt)`. Explicitly excludes goal/scope changes (`relation='revise'`),
   continuations (`relation='continue'`), and internal pre-apply audit retries (`applied == False`).
2. Confirmed heads-up or explicit `/missed` flag (`heads_up_confirmed`, `heads_up_missed`, 0 extra calls):
   Reads the session's existing local `heads-up.json` joined to the session's route (`native-agent.json`).
   Counts a `noted[]` entry when explicitly labeled `'useful'`, or when sent to the model (`'asked' in entry`)
   and confirmed with verification steps (`steps > 0` and `confirmed >= 0.70`, unless labeled `'not_useful'`),
   plus explicit `/missed` flags (`missed[]`). Deduplicated per `(session, reply_digest)`.
3. Local-judge follow-up turn refutation (`turn_refuted`, strictly local judge only):
   When the resident local judge (`turn_engine.local_judge()`, LitJEV via `compute_plane.ninfer_litjev`)
   is loaded and idle, evaluates candidate follow-up user turns against the prior assistant reply using the
   same binary `turn_engine.judge_request` contract as `turn_engine.unanswered()` (`REFUTATION_AT = 0.85`).
   Deterministic zero-call pre-filtering skips first turns, host/consent messages, `heads_up.ASK_HEAD`
   prompts, and short pure acknowledgments. Persists hash-only records (never raw prompt/reply prose) in
   `<session>/user-refutations.json`.

Hard invariants:
- `STEERS_ROUTING = False`: display-only; never chooses, weights, promotes, or demotes any route.
- `NOTHING_LEAVES_MACHINE = True`: never calls hosted TypeSafe Jev (`jev_choice_worker`) or any external
  HTTP service, even when `TYPESAFE_API_KEY` is configured; all data stays on disk on this machine.
"""
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re

STEERS_ROUTING = False
NOTHING_LEAVES_MACHINE = True

SCHEMA = 'tare.tools/user-refutations/1'
RECORD_FILE = 'user-refutations.json'
CONFIRMED_AT = 0.70  # mirrors heads_up.CONFIRMED_AT
REFUTATION_AT = 0.85  # high-precision threshold for local judge turn classification
PRIOR_REPLY_MAX_CHARS = 3000
FOLLOWUP_MAX_CHARS = 2000

REFUTATION_QUESTION = (
    "Does the user's follow-up message refute, contradict, dispute, or correct a mistake, false claim, "
    "wrong implementation, or missed requirement in the assistant's previous reply?"
)

REFUTATION_OPTIONS = {
    'refuted': (
        'Yes: the user pushes back on, contradicts, or corrects an error, false claim, wrong change, '
        'broken behavior, or missed requirement in the assistant\'s previous reply.'
    ),
    'not_refuted': (
        'No: a new request, ordinary follow-up, scope addition, clarification, consent answer, '
        'or continuation that does not refute or correct the previous reply.'
    ),
}

DEFINITION_SUMMARY = (
    'User refutations count three local signals per route: '
    '(1) applied-delivery corrections (demand relation=correct on an already-applied delivery; '
    'excludes goal revisions and pre-apply audit retries), '
    '(2) heads-up warnings acted on and confirmed with verification steps (or labeled useful) plus /missed flags, and '
    '(3) follow-up turns classified by the configured local judge only (never hosted/cloud APIs) at >= 0.85 confidence. '
    'Shown only; steers no route; stays local to your setup.'
)

DEFINITION = {
    'schema': SCHEMA,
    'steers_routing': STEERS_ROUTING,
    'nothing_leaves_machine': NOTHING_LEAVES_MACHINE,
    'summary': DEFINITION_SUMMARY,
    'sources': {
        'delivery_corrected': 'demand(relation=correct) after an applied delivery (applied=True), deduplicated per receipt',
        'heads_up_confirmed': 'heads-up note labeled useful, or asked and confirmed >= 0.70 with steps > 0 (unless labeled not_useful)',
        'heads_up_missed': 'explicit user /missed flag on a reply in heads-up.json',
        'turn_refuted': 'follow-up user turn classified refuted >= 0.85 by the resident local judge only (never hosted APIs)',
    },
    'excluded': [
        'demand(relation=revise) goal or criteria changes',
        'internal pre-apply audit REVISE / NOT_VERIFIED loops (applied=False)',
        'first turns, host/consent messages, heads-up ASK prompts, and short acknowledgments',
    ],
    'thresholds': {'heads_up_confirmed_at': CONFIRMED_AT, 'turn_refuted_at': REFUTATION_AT},
}

_PURE_ACKS = frozenset({
    's', 'sim', 'y', 'yes', 'ok', 'okay', 'k', 'kk', 'blz', 'beleza', 'valeu', 'vlw',
    'obrigado', 'obrigada', 'obg', 'thanks', 'thank you', 'thx', 'ty', 'bora', 'vai',
    'go', 'proceed', 'continue', 'continua', 'continuar', 'pode', 'pode sim', 'pode ir',
    'pode fazer', 'manda', 'manda ver', 'feito', 'done', 'lgtm', 'perfeito', 'show',
    'legal', 'otimo', 'ótimo', 'boa', 'nice', 'great', 'cool', 'certo', 'certo.', 'entendi',
    'fechado', 'combinado', 'confirmado', 'confirmo', 'allow', 'approve', 'approved',
})

_HOST_PREFIXES = (
    '[tare]',
    '[tare host]',
    'Host dialog choice:',
    'Consent is still pending.',
)


def _sha256(text):
    return hashlib.sha256((text or '').encode('utf-8')).hexdigest()


def _canonical_route(name):
    """Map local fleet/alias names to their catalogue deployment id when known."""
    if not isinstance(name, str) or not name.strip():
        return None
    name = name.strip()
    from .native_catalog import LOCAL
    if name in LOCAL:
        return LOCAL[name]
    if name.startswith('fleet-') and name[6:] in LOCAL:
        return LOCAL[name[6:]]
    return name


def session_route(session_dir):
    """Resolve the concrete route id for a session from `native-agent.json`, or None."""
    try:
        state = json.loads((Path(session_dir) / 'native-agent.json').read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return None
    if not isinstance(state, dict):
        return None
    deployment = state.get('deployment')
    if not isinstance(deployment, dict):
        return None
    auto = deployment.get('native_auto_selection')
    if isinstance(auto, dict) and auto.get('route'):
        return _canonical_route(auto['route'])
    choice = deployment.get('native_model_choice')
    if isinstance(choice, dict) and choice.get('connection'):
        resolved = _canonical_route(choice['connection'])
        if resolved and resolved != 'tare-auto':
            return resolved
    return _canonical_route(deployment.get('id'))


def extract_human_text(raw):
    """Extract the human's own message from a raw journal user message, or None if host-generated."""
    if not isinstance(raw, str):
        return None
    from .native_refresh import user_words
    text = user_words(raw)
    if text is None:
        return None
    stripped = text.strip()
    if not stripped:
        return None
    if any(stripped.startswith(prefix) for prefix in _HOST_PREFIXES):
        return None
    # Strip appended host consent annotations (e.g. "sim\n\n[tare] The user granted...").
    if '\n\n[tare] ' in stripped:
        stripped = stripped.split('\n\n[tare] ', 1)[0].strip()
    if not stripped:
        return None
    return stripped


def is_candidate_followup(text):
    """Deterministic zero-call pre-filter: True only when `text` could plausibly be a human refutation."""
    human = extract_human_text(text)
    if not human:
        return False
    from .heads_up import ASK_HEAD
    if ASK_HEAD in human:
        return False  # Already tracked under Source 2 (`heads_up_confirmed`), never double-count.
    norm = re.sub(r'[\s.!?,;:]+', ' ', human.casefold()).strip()
    if not norm or norm in _PURE_ACKS:
        return False
    if len(norm) < 4:
        return False
    return True


def _load_session_records(session_dir):
    path = Path(session_dir) / RECORD_FILE
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if isinstance(value, dict) and isinstance(value.get('records'), list):
            return [r for r in value['records'] if isinstance(r, dict)]
    except (OSError, ValueError, TypeError):
        pass
    return []


def _save_session_records(session_dir, records):
    path = Path(session_dir) / RECORD_FILE
    payload = {
        'schema': SCHEMA,
        'steers_routing': STEERS_ROUTING,
        'nothing_leaves_machine': NOTHING_LEAVES_MACHINE,
        'records': records,
    }
    temporary = path.with_name(path.name + f'.{os.getpid()}.tmp')
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    os.replace(temporary, path)


def _local_judge_assess(request, *, local=True, timeout=5):
    """Ask ONLY the resident local judge (`turn_engine.local_judge()`). NEVER calls hosted TypeSafe Jev."""
    if not local:
        return None
    if os.environ.get('TARE_JEV_SHADOW', '').lower() == 'off':
        return None
    from . import turn_engine
    url = turn_engine.local_judge()
    if not url:
        return None
    from compute_plane.choice_assessment import validate_request
    from compute_plane.ninfer_litjev import assess as local_assess

    def ask():
        validate_request(request)
        return local_assess(request, url=url, model=turn_engine.LOCAL_JUDGE, timeout=timeout)

    return turn_engine.judged(ask)


def classify_turn_local(prior_reply, user_followup, *, local=True, timeout=5):
    """Classify a single follow-up turn against the prior assistant reply using ONLY the local judge.
    Returns `{'refuted': bool, 'confidence': float, 'choice': str, 'model': str, 'verdict': dict}` or
    `None` when no local judge is available or the judge failed (fail-open, nothing leaves the machine)."""
    prior = (prior_reply or '').strip()
    followup = extract_human_text(user_followup)
    if not prior or not followup or not is_candidate_followup(followup):
        return None
    from .turn_engine import judge_request
    subject = json.dumps({
        'prior_assistant_reply': prior[:PRIOR_REPLY_MAX_CHARS],
        'user_followup': followup[:FOLLOWUP_MAX_CHARS],
    }, ensure_ascii=False)
    verdict = _local_judge_assess(judge_request(REFUTATION_QUESTION, REFUTATION_OPTIONS, subject),
                                  local=local, timeout=timeout)
    if not verdict or 'choice' not in verdict:
        return None
    probs = verdict.get('probabilities') or {}
    conf = float(probs.get('refuted', 0.0))
    refuted = verdict['choice'] == 'refuted' and conf >= REFUTATION_AT
    return {
        'refuted': refuted,
        'confidence': round(conf, 4),
        'choice': verdict['choice'],
        'model': verdict.get('model') or '',
        'verdict': verdict,
    }


def _session_exchanges(session_dir):
    """Full list of completed `{'user', 'assistant'}` turns in `journal.jsonl`, oldest first (uncapped)."""
    path = Path(session_dir) / 'journal.jsonl'
    if not path.exists():
        return []
    found, user = [], ''
    try:
        lines = path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return []
    for line in lines:
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError:
            continue
        event = row.get('event') if isinstance(row, dict) else None
        if not isinstance(event, dict):
            continue
        kind = event.get('kind')
        if kind in ('user_message', 'session_started'):
            user = event.get('text') or event.get('instruction') or user
        elif kind == 'terminal' and event.get('output'):
            found.append({'user': user, 'assistant': event['output']})
            user = ''
    return found


def observe_turn(session_dir, request=None, *, local=True, source='tui', timeout=5):
    """After a finished turn: check whether the latest human follow-up refuted the prior assistant reply.
    Strictly local (never calls hosted APIs), idempotent per `turn_sha256`, persists hash-only records
    (never raw text), and never raises into callers. Returns the saved record dict if refuted, else None."""
    session_path = Path(session_dir)
    route = session_route(session_path)
    if not route:
        return None
    exchanges = _session_exchanges(session_path)
    if len(exchanges) < 2:
        return None
    raw_prior = exchanges[-2].get('assistant') or ''
    prior_reply = raw_prior.strip()
    latest_user = request if isinstance(request, str) and request.strip() else exchanges[-1].get('user')
    human = extract_human_text(latest_user)
    if not prior_reply or not human or not is_candidate_followup(human):
        return None
    turn_hash = _sha256(human)
    prior_hash = _sha256(raw_prior)
    existing = _load_session_records(session_path)
    if any(r.get('turn_sha256') == turn_hash and r.get('prior_reply_sha256') == prior_hash for r in existing):
        return None
    result = classify_turn_local(prior_reply, human, local=local, timeout=timeout)
    if result is None:
        return None
    ts = datetime.now(timezone.utc).isoformat(timespec='seconds')
    from .turn_engine import judge_log
    judge_log('user-refutations', {
        'ts': ts,
        'source': source,
        'session': session_path.name,
        'route': route,
        'turn_sha256': turn_hash,
        'prior_reply_sha256': prior_hash,
        'choice': result['choice'],
        'confidence': result['confidence'],
        'refuted': result['refuted'],
        'model': result['model'],
        'ms': result['verdict'].get('ms'),
    })
    if not result['refuted']:
        return None
    record = {
        'ts': ts,
        'route': route,
        'turn_sha256': turn_hash,
        'prior_reply_sha256': prior_hash,
        'source': 'turn_refuted',
        'confidence': result['confidence'],
        'model': result['model'],
    }
    existing.append(record)
    try:
        _save_session_records(session_path, existing)
    except OSError:
        return None
    return record


def _delivery_corrections_in_journal(journal_path):
    """Extract deduplicated applied-delivery corrections from a session's `journal.jsonl`:
    list of `(receipt_key, canonical_route)` tuples for succeeded `demand(relation='correct')` calls
    whose returned `task['prior_delivery']` has `applied == True`."""
    reqs = {}
    found = []
    seen = set()
    try:
        lines = journal_path.read_text(encoding='utf-8').splitlines()
    except OSError:
        return found
    for line in lines:
        if not line.strip():
            continue
        try:
            ev = (json.loads(line) or {}).get('event') or {}
        except ValueError:
            continue
        kind = ev.get('kind')
        if kind == 'effect_requested':
            tc = ev.get('tool_call') or {}
            if tc.get('name') == 'demand':
                try:
                    args = json.loads(tc.get('arguments_json') or '{}')
                except ValueError:
                    args = {}
                if isinstance(args, dict):
                    reqs[ev.get('effect_id')] = args
        elif kind == 'effect_returned':
            res = ev.get('result') or {}
            eid = res.get('effect_id')
            if eid not in reqs or res.get('status') != 'succeeded':
                continue
            args = reqs[eid]
            if args.get('relation') != 'correct':
                continue
            try:
                out = json.loads(res.get('output_json') or '{}')
            except ValueError:
                continue
            if not isinstance(out, dict):
                continue
            task = out.get('task') if isinstance(out.get('task'), dict) else {}
            pd = task.get('prior_delivery') if isinstance(task.get('prior_delivery'), dict) else {}
            if pd.get('applied') is not True:
                continue
            route = _canonical_route(pd.get('route'))
            if not route:
                continue
            receipt_key = str(pd.get('receipt') or f"{task.get('id') or eid}:{route}")
            if receipt_key in seen:
                continue
            seen.add(receipt_key)
            found.append((receipt_key, route))
    return found


def _heads_up_refutations_in_session(session_dir):
    """Extract deduplicated `(confirmed_reply_digests, missed_reply_digests)` from `heads-up.json`."""
    path = Path(session_dir) / 'heads-up.json'
    if not path.exists():
        return set(), set()
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError, TypeError):
        return set(), set()
    if not isinstance(data, dict):
        return set(), set()
    confirmed = set()
    for idx, entry in enumerate(data.get('noted') or ()):
        if not isinstance(entry, dict):
            continue
        lbl = entry.get('label')
        if lbl == 'not_useful':
            continue
        is_useful = lbl == 'useful'
        steps = int(entry.get('steps') or 0) if isinstance(entry.get('steps'), (int, float)) else 0
        conf_raw = entry.get('confirmed')
        conf_val = float(conf_raw) if isinstance(conf_raw, (int, float)) else None
        is_confirmed = ('asked' in entry and steps > 0 and conf_val is not None and conf_val >= CONFIRMED_AT)
        if is_useful or is_confirmed:
            key = str(entry.get('turn') or f'noted:{idx}')
            confirmed.add(key)
    missed = set()
    for idx, entry in enumerate(data.get('missed') or ()):
        if not isinstance(entry, dict):
            continue
        key = str(entry.get('turn') or f'missed:{idx}')
        if key not in confirmed:
            missed.add(key)
    return confirmed, missed


def _empty_tally():
    return {
        'total': 0,
        'delivery_corrected': 0,
        'heads_up_confirmed': 0,
        'heads_up_missed': 0,
        'turn_refuted': 0,
        'followed_turns': 0,
        'sessions': 0,
    }


def own_refutations(storage=None):
    """Aggregate strictly local user refutation counts per route across `storage/agent-sessions/*`.
    Returns `{route: {'total', 'delivery_corrected', 'heads_up_confirmed', 'heads_up_missed',
    'turn_refuted', 'followed_turns', 'sessions'}}`. Display-only; never steers routing."""
    if storage is None:
        from .native_installation import storage_root
        storage = storage_root()
    sessions_root = Path(storage) / 'agent-sessions'
    if not sessions_root.is_dir():
        return {}
    tallies = {}

    def bucket(route_id):
        if route_id not in tallies:
            tallies[route_id] = _empty_tally()
        return tallies[route_id]

    for session_dir in sorted(sessions_root.iterdir()):
        if not session_dir.is_dir():
            continue
        s_route = session_route(session_dir)
        journal_path = session_dir / 'journal.jsonl'
        # Source 1: applied-delivery corrections from journal.jsonl (attributed to the delivering route).
        if journal_path.exists():
            for _, d_route in _delivery_corrections_in_journal(journal_path):
                b = bucket(d_route)
                b['delivery_corrected'] += 1
                b['total'] += 1
        # Denominator: follow-up human turns observed in this session (attributed to session route).
        if s_route:
            exchanges = _session_exchanges(session_dir) if journal_path.exists() else []
            followups = sum(1 for ex in exchanges[1:] if extract_human_text(ex.get('user')))
            if exchanges:
                b = bucket(s_route)
                b['sessions'] += 1
                b['followed_turns'] += followups
        # Source 2: heads-up confirmed / useful notes and /missed flags (attributed to session route).
        hu_reply_digests = set()
        if s_route:
            confirmed, missed = _heads_up_refutations_in_session(session_dir)
            hu_reply_digests = confirmed | missed
            if confirmed:
                b = bucket(s_route)
                b['heads_up_confirmed'] += len(confirmed)
                b['total'] += len(confirmed)
            if missed:
                b = bucket(s_route)
                b['heads_up_missed'] += len(missed)
                b['total'] += len(missed)
        # Source 3: local-judge turn refutations saved in user-refutations.json.
        seen_turns = set()
        for rec in _load_session_records(session_dir):
            if rec.get('source') != 'turn_refuted':
                continue
            r_route = _canonical_route(rec.get('route')) or s_route
            turn_key = rec.get('turn_sha256')
            prior_digest = rec.get('prior_reply_sha256') or ''
            pair_key = (turn_key, prior_digest)
            if not r_route or not turn_key or pair_key in seen_turns:
                continue
            if prior_digest and prior_digest in hu_reply_digests:
                continue  # Already counted under heads-up for this reply; avoid double-counting.
            seen_turns.add(pair_key)
            b = bucket(r_route)
            b['turn_refuted'] += 1
            b['total'] += 1
    return {k: v for k, v in tallies.items() if v['total'] > 0 or v['followed_turns'] > 0}


def _plural(count, singular, plural=None):
    noun = singular if count == 1 else (plural or singular + 's')
    return f'{count} {noun}'


def describe_refutations(tally):
    """Concise one-line display for `tare models` and `/routes`, or `None` when total == 0."""
    if not tally or not tally.get('total'):
        return None
    parts = []
    if tally.get('delivery_corrected'):
        parts.append(_plural(tally['delivery_corrected'], 'applied-delivery correction'))
    if tally.get('heads_up_confirmed'):
        parts.append(_plural(tally['heads_up_confirmed'], 'confirmed heads-up'))
    if tally.get('heads_up_missed'):
        parts.append(_plural(tally['heads_up_missed'], 'missed-warning flag'))
    if tally.get('turn_refuted'):
        parts.append(_plural(tally['turn_refuted'], 'turn refutation'))
    detail = ', '.join(parts)
    if tally.get('followed_turns'):
        detail += f"; {_plural(tally['followed_turns'], 'follow-up turn')} observed"
    return f"{tally['total']} total ({detail})"


def backfill_local(storage=None, *, judge=False, timeout=5):
    """Inspect all sessions under `storage`; with `judge=True`, also evaluate unjudged follow-up turns
    using ONLY the resident local judge (never hosted APIs). Returns `(tallies, judge_stats)`."""
    if storage is None:
        from .native_installation import storage_root
        storage = storage_root()
    sessions_root = Path(storage) / 'agent-sessions'
    stats = {'sessions_scanned': 0, 'candidates': 0, 'judged': 0, 'refuted': 0, 'skipped_no_local_judge': 0}
    if judge and sessions_root.is_dir():
        for session_dir in sorted(sessions_root.iterdir()):
            if not session_dir.is_dir():
                continue
            route = session_route(session_dir)
            if not route:
                continue
            exchanges = _session_exchanges(session_dir)
            if len(exchanges) < 2:
                continue
            stats['sessions_scanned'] += 1
            existing = _load_session_records(session_dir)
            seen = {(r.get('turn_sha256'), r.get('prior_reply_sha256') or '') for r in existing}
            changed = False
            for idx in range(1, len(exchanges)):
                raw_prior = exchanges[idx - 1].get('assistant') or ''
                prior_reply = raw_prior.strip()
                human = extract_human_text(exchanges[idx].get('user'))
                if not prior_reply or not human or not is_candidate_followup(human):
                    continue
                turn_hash = _sha256(human)
                prior_hash = _sha256(raw_prior)
                if (turn_hash, prior_hash) in seen:
                    continue
                stats['candidates'] += 1
                res = classify_turn_local(prior_reply, human, local=True, timeout=timeout)
                if res is None:
                    stats['skipped_no_local_judge'] += 1
                    continue
                stats['judged'] += 1
                seen.add((turn_hash, prior_hash))
                if res['refuted']:
                    stats['refuted'] += 1
                    existing.append({
                        'ts': datetime.now(timezone.utc).isoformat(timespec='seconds'),
                        'route': route,
                        'turn_sha256': turn_hash,
                        'prior_reply_sha256': prior_hash,
                        'source': 'turn_refuted',
                        'confidence': res['confidence'],
                        'model': res['model'],
                    })
                    changed = True
            if changed:
                _save_session_records(session_dir, existing)
    return own_refutations(storage), stats


def main(argv=None):
    import argparse
    import sys
    parser = argparse.ArgumentParser(
        prog='python -m relay.user_refutation',
        description='Strictly local, display-only per-route user refutation summary (nothing leaves this machine).',
    )
    parser.add_argument('--storage', help='Storage root containing agent-sessions/ (defaults to active storage_root)')
    parser.add_argument('--judge', action='store_true',
                        help='Also run the resident local judge (never hosted APIs) over unjudged follow-up turns')
    parser.add_argument('--json', action='store_true', help='Output JSON')
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    storage = Path(args.storage) if args.storage else None
    tallies, stats = backfill_local(storage, judge=args.judge)
    if args.json:
        print(json.dumps({
            'definition': DEFINITION,
            'routes': tallies,
            **({'local_judge_backfill': stats} if args.judge else {}),
        }, indent=2))
        return 0
    print(DEFINITION_SUMMARY)
    shown = [(route, describe_refutations(tally)) for route, tally in sorted(tallies.items())]
    shown = [(route, line) for route, line in shown if line]
    if not shown:
        print('No user refutations recorded on this machine yet.')
    else:
        for route, line in shown:
            print(f'  {route}: {line}')
    if args.judge:
        print(f"Local judge backfill: {stats['judged']} judged, {stats['refuted']} refuted, "
              f"{stats['skipped_no_local_judge']} skipped (no resident local judge).")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
