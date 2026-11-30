"""Small, reconstructible joins of owner deliveries, audit claims and recorded use.

The only write is an explicit operator review in the existing closed run receipt.
No citations are opened and no provider, ranking, preference or admission is used.
"""
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import hashlib
import json
from pathlib import Path
import re

from compute_plane.native_journal import custody_lock, read_json, regular, save_json

SCHEMA = 'tare.tools/delivery-review/1'
WITHDRAWN_SCHEMA = 'tare.tools/delivery-review/2'
CLOSURE_QUALIFICATION_SCHEMA = 'tare.tools/closure-qualification/1'
DISPOSITIONS = ('unresolved', 'confirmed', 'corrected', 'rejected')
CAUSES = ('unknown', 'implementation', 'tooling', 'guidance', 'external')


def text(value):
    return value if (type(value) is str and value.strip() and len(value) <= 1024
                     and value.isprintable()) else None


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=True,
                                    allow_nan=False).encode()).hexdigest()


def subject(record):
    audit = record.get('audit') if isinstance(record.get('audit'), dict) else {}
    observation = audit.get('observation') if isinstance(audit.get('observation'), dict) else {}
    candidate = text(record.get('candidate_commit'))
    candidate = candidate if candidate and re.fullmatch(r'[0-9a-f]{40}|[0-9a-f]{64}', candidate) else None
    return {**{k: text(record.get(k)) for k in ('run_id', 'work_id', 'repository_root')},
            'candidate_commit': candidate,
            'audit_artifact_sha256': text(observation.get('artifact_sha256'))}


def capture(receipt):
    """Whitelist a saved owner receipt; paths remain declarations, never instructions."""
    identity = subject(receipt)
    runtime = receipt.get('runtime_observation')
    runtime = runtime if isinstance(runtime, dict) else {}
    observation = {
        **identity, 'token': digest(receipt),
        'audit_recorded': isinstance((receipt.get('audit') or {}).get('observation'), dict)
                          if isinstance(receipt.get('audit'), dict) else False,
        'runtime': ({k: text(runtime.get(k)) for k in
                     ('runtime_version', 'requested_model', 'protocol', 'deployment_id', 'effort')}
                    if runtime.get('schema') == 'tare.tools/work-runtime-observation/1' else {}),
        'review': receipt.get('delivery_review'),
    }
    return observation


def validate_review(value, expected, findings):
    """A review records operator assertions; it does not independently attest them."""
    if (not isinstance(value, dict) or value.get('schema') not in (SCHEMA, WITHDRAWN_SCHEMA)
            or value.get('subject') != expected):
        raise ValueError('This review belongs to another delivery or audit. Reopen Usage.')
    if value['schema'] == WITHDRAWN_SCHEMA and 'withdrawal' not in value:
        raise ValueError('The withdrawn review metadata is missing. Reopen Usage.')
    result = {'schema': value['schema'], 'subject': expected}
    for key in ('accepted', 'material_rework'):
        item = value.get(key)
        if item is not None and type(item) is not bool:
            raise ValueError('Delivery outcome and rework must be yes, no or unknown.')
        result[key] = item
    reference = text(value.get('reference'))
    if not reference:
        raise ValueError('Add a short reference explaining this review (up to 1024 characters).')
    result['reference'] = reference
    decisions = value.get('findings', [])
    if not isinstance(decisions, list) or len(decisions) != len(findings):
        raise ValueError('The audit findings changed. Reopen Usage.')
    result['findings'] = []
    for index, (decision, finding) in enumerate(zip(decisions, findings)):
        if (not isinstance(decision, dict) or decision.get('index') != index
                or decision.get('disposition') not in DISPOSITIONS or decision.get('cause') not in CAUSES):
            raise ValueError('Choose a recorded decision and cause for each finding.')
        correction = text(decision.get('correction_reference'))
        if decision['disposition'] == 'corrected' and not correction:
            raise ValueError('A corrected finding needs a correction reference.')
        if result['accepted'] is True and decision['disposition'] == 'confirmed':
            raise ValueError('A confirmed unresolved defect conflicts with acceptance of this candidate.')
        result['findings'].append({'index': index, 'disposition': decision['disposition'],
                                  'cause': decision['cause'], 'correction_reference': correction})
    # Presence, not validity, excludes an assertion. Corrupt metadata must never
    # restore a positive signal or introduce arbitrary payloads into the view.
    if 'withdrawal' in value:
        metadata = value['withdrawal']
        result['withdrawal'] = {
            key: text(metadata.get(key)) if isinstance(metadata, dict) else None
            for key in ('reason', 'recorded_by', 'original_schema')}
    return result


def active_review(value):
    return value if value and 'withdrawal' not in value else None


def withdrawal_state(value):
    if not value or 'withdrawal' not in value:
        return None
    metadata = value['withdrawal']
    reason = text(metadata.get('reason')) if isinstance(metadata, dict) else None
    return 'Review withdrawn; excluded from quality counts. Reason: '+(reason or 'Unknown (invalid withdrawal metadata).')


def withdraw_review(control_root, run_id, token, reason):
    """Exclude the saved assertion without copying or deleting its sources."""
    return record_review(control_root, run_id, token, None, withdrawal_reason=reason)


def record_review(control_root, run_id, token, draft, *, withdrawal_reason=None):
    """Use the Work writer lock and an exact preview token; no arbitrary receipt path."""
    from . import relay_mesh, work_run
    control = regular(Path(control_root))
    if not control.is_absolute() or control != regular(Path(relay_mesh.RELAY_ROOT)):
        raise ValueError('Reopen Usage for the active control owner.')
    if type(run_id) is not str or not re.fullmatch('[0-9a-f]{32}', run_id):
        raise ValueError('Invalid saved run identity.')
    path = regular(regular(control.parent/'.reconciliation'/'work-runs'/run_id)/'run.json')
    before = read_json(path, max_bytes=32*1024*1024)
    if before.get('schema') != 'tare.tools/work-run/1' or before.get('run_id') != run_id:
        raise ValueError('The saved Work identity changed. Reopen Usage.')
    lock = regular(work_run.lock_root_for(before['work_id'], graph_path=before.get('graph_path')))
    lock.mkdir(parents=True, exist_ok=True)
    with custody_lock(lock):
        receipt = read_json(path, max_bytes=32*1024*1024)
        if digest(receipt) != token or not receipt.get('ended_at'):
            raise ValueError('The delivery changed or is still running. Reopen Usage.')
        expected = subject(receipt)
        if not all(expected[k] for k in ('run_id', 'work_id', 'repository_root', 'candidate_commit')):
            raise ValueError('This run has no recorded candidate to review.')
        from .behavioral_profiles import project_work_audits
        audit = receipt.get('audit') or {}
        observations = ([{'id': run_id, 'work_id': receipt['work_id'], 'observation': audit['observation']}]
                        if isinstance(audit, dict) and 'observation' in audit else [])
        projected = project_work_audits(observations)
        if projected.get('invalid_record_count') or projected.get('status') != 'available':
            raise ValueError('The saved audit is invalid. Inspect it before recording a review.')
        findings = projected['reviews'][0]['findings'] if projected['reviews'] else []
        if draft is None:
            reason = text(withdrawal_reason)
            if not reason:
                raise ValueError('Add a short withdrawal reason (up to 1024 characters).')
            saved = receipt.get('delivery_review')
            validate_review(saved, expected, findings)
            if 'withdrawal' in saved:
                raise ValueError('This review is already excluded. Save a review explicitly to replace it.')
            # Keep every original assertion, reference and attribution in place.
            # Old readers reject v2 rather than ignore the withdrawal and count
            # the original positive assertion after a product rollback.
            value = dict(saved, schema=WITHDRAWN_SCHEMA, withdrawal={
                'reason': reason, 'recorded_by': 'operator_tui', 'original_schema': saved['schema']})
        else:
            value = validate_review(draft, expected, findings)
            value.pop('withdrawal', None)  # Only an explicit save reactivates.
            value['schema'] = SCHEMA
            value.update(recorded_at=datetime.now(timezone.utc).isoformat(), recorded_by='operator_tui')
        if len(json.dumps(value).encode()) > 16*1024:
            raise ValueError('Review exceeds 16 KiB. Shorten its references.')
        receipt['delivery_review'] = value
        save_json(path, receipt, max_bytes=32*1024*1024)
    return capture(receipt)


def usage(calls, coverage):
    result = {'call_intents': len(calls), 'attribution_coverage': coverage}
    for key in ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'duration_ms'):
        values = [c.get(key) for c in calls]
        known = [v for v in values if type(v) in (int, float) and 0 <= v <= 10**15]
        result[key] = {'recorded_sum': sum(known) if known else None,
                       'unknown_calls': len(values)-len(known)}
    amounts = []
    for call in calls:
        raw = call.get('reported_cost_usd')
        if raw is None:
            raw = call.get('estimated_cost_usd')
        try:
            amount = Decimal(str(raw))
            amounts.append(amount if amount.is_finite() and amount >= 0 else None)
        except (InvalidOperation, ValueError):
            amounts.append(None)
    known = [v for v in amounts if v is not None]
    result.update(recorded_model_cost_usd=str(sum(known)) if known else None,
                  unpriced_calls=len(amounts)-len(known), full_cost_usd=None,
                  cost_scope='Recorded model charges/estimates only; human and infrastructure cost unknown.')
    return result


def project(report):
    """Join exact owner run/candidate identities, preserving failed attempts and gaps."""
    from .behavioral_profiles import _unique_records, project_work_audits
    from scripts.round_table.report_round_table_telemetry import completed_work_review
    unavailable = {'status': 'unavailable', 'deliveries': [], 'groups': [], 'review_targets': []}
    try:
        records, conflicts, invalid = _unique_records(
            [dict(r, id=r.get('run_id')) for r in report['saved_delivery_observations']], 128)
        owners = {r['run_id']: r for r in report.get('work_runs', [])}
        audits = project_work_audits(report.get('saved_audit_observations', []))
        audit_map = {r['id']: r for r in audits['reviews']}
        linked, targets = {}, []
        for record in records:
            run = owners.get(record.get('run_id'), {})
            if (not run.get('execution_origin_run_id') or not run.get('ended_at')
                    or any(record.get(a) != run.get(b) for a, b in
                           (('work_id', 'work_id'), ('repository_root', 'repository_root'),
                            ('candidate_commit', 'candidate_commit')))):
                invalid += 1
                continue
            audit = audit_map.get(run['run_id'])
            if audit and (audit.get('source_revision') != run.get('candidate_commit')
                          or audit.get('project') != run.get('repository_root')
                          or audit.get('work_id') != run.get('work_id')
                          or audit.get('execution_origin_run_id') != run['execution_origin_run_id']
                          or audit.get('artifact_sha256') != record.get('audit_artifact_sha256')):
                audit = None
                invalid += 1
            audit_gap = record.get('audit_recorded') is True and audit is None
            expected = {k: record.get(k) for k in
                        ('run_id', 'work_id', 'repository_root', 'candidate_commit', 'audit_artifact_sha256')}
            review = None
            if record.get('review') is not None and not audit_gap:
                try:
                    review = validate_review(record['review'], expected, audit['findings'] if audit else [])
                except ValueError:
                    invalid += 1
            entry = {'run_id': run['run_id'], 'candidate_commit': run.get('candidate_commit'),
                     'runtime': record.get('runtime') or {}, 'audit': audit, 'review': review,
                     'audit_link_missing': audit_gap}
            linked[run['run_id']] = entry
            if not audit_gap and all(expected[k] for k in ('run_id', 'work_id', 'repository_root', 'candidate_commit')):
                targets.append({**entry, 'work_id': run['work_id'], 'subject': expected,
                                'token': record.get('token'), 'ended_at': run['ended_at']})
        deliveries, grouped = [], {}
        for execution in completed_work_review(report)['rows']:
            attempts, gaps = [], []
            dimensions = {k: set() for k in ('project', 'task_class', 'runtime_version', 'effort', 'protocol',
                                            'requested_model', 'observed_model')}
            for attempt in execution['attempts']:
                entry = linked.get(attempt['run_id'])
                if entry is None:
                    gaps.append('delivery_snapshot_missing')
                    continue
                calls = [c for c in execution['attributed_calls'] if c['work_run_id'] == attempt['run_id']
                         and c['work_stage'] == 'implementer']
                models = {key: sorted({text(c.get(key)) for c in calls} - {None})
                          for key in ('requested_model', 'observed_model')}
                attempts.append({**entry, 'implementer_models': models})
                if entry['audit_link_missing']:
                    gaps.append('audit_link_missing')
                if not calls:
                    continue
                for key, value in (('project', text(attempt.get('repository_root'))),
                                   ('task_class', text(attempt.get('task_class')))):
                    dimensions[key].add(value)
                runtime = entry['runtime']
                for key in ('runtime_version', 'effort', 'protocol'):
                    dimensions[key].add(text(runtime.get(key)))
                for key in models:
                    dimensions[key].update(text(c.get(key)) for c in calls)
                if runtime.get('requested_model') not in models['requested_model']:
                    gaps.append('runtime_call_identity_mismatch')
            for key, values in dimensions.items():
                if len(values) != 1 or None in values:
                    gaps.append(key+'_missing_or_mixed')
            if execution['coverage'] != 'recorded':
                gaps.append('usage_attribution_partial')
            settled = [a for a in attempts if a['run_id'] in execution['settled_run_ids']]
            final = settled[-1] if len(settled) == 1 else None
            review = active_review(final['review']) if final else None
            clean = None
            if review:
                unresolved = any(f['disposition'] == 'unresolved' for f in review['findings'])
                previous = [a for a in attempts if a is not final and a['candidate_commit']]
                prior_rework = any(active_review(a['review']) and a['review']['material_rework'] is True for a in previous)
                prior_unknown = any(not active_review(a['review']) or a['review']['material_rework'] is None for a in previous)
                if review['accepted'] is False or review['material_rework'] is True or prior_rework:
                    clean = False
                elif (review['accepted'] is True and review['material_rework'] is False
                      and not unresolved and not prior_unknown):
                    clean = True
            confirmed = {cause: 0 for cause in CAUSES}
            unresolved = 0
            for attempt in attempts:
                audit, assessment = attempt['audit'], active_review(attempt['review'])
                for index, finding in enumerate(audit['findings'] if audit else []):
                    decision = assessment['findings'][index] if assessment else None
                    if decision and decision['disposition'] in ('confirmed', 'corrected'):
                        confirmed[decision['cause']] += 1
                    elif not decision or decision['disposition'] == 'unresolved':
                        unresolved += 1
            row = {'work_id': execution['work_id'], 'execution_origin_run_id': execution['execution_origin_run_id'],
                   'attempts': attempts, 'attempt_count': len(execution['attempts']),
                   'accepted_without_material_rework': clean, 'confirmed_findings_by_cause': confirmed,
                   'unresolved_findings': unresolved,
                   'usage': usage(execution['attributed_calls'], execution['coverage']),
                   'comparison_gaps': sorted(set(gaps))}
            deliveries.append(row)
            if not gaps:
                key = tuple(next(iter(values)) for values in dimensions.values())
                grouped.setdefault(key, []).append(row)
        groups = []
        for key, rows in sorted(grouped.items()):
            groups.append({'scope': dict(zip(dimensions, key)), 'deliveries': len(rows),
                'accepted_without_material_rework': {
                    'yes': sum(r['accepted_without_material_rework'] is True for r in rows),
                    'no': sum(r['accepted_without_material_rework'] is False for r in rows),
                    'unknown': sum(r['accepted_without_material_rework'] is None for r in rows)},
                'confirmed_findings_by_cause': {c: sum(r['confirmed_findings_by_cause'][c] for r in rows) for c in CAUSES},
                'unresolved_findings': sum(r['unresolved_findings'] for r in rows),
                'recorded_use': combine_usage([r['usage'] for r in rows])})
        return {'status': 'available', 'deliveries': deliveries, 'groups': groups,
                'review_targets': sorted(targets, key=lambda r: (r['ended_at'], r['run_id']), reverse=True),
                'conflicting_ids': conflicts, 'invalid_record_count': invalid,
                'model_preference': None, 'full_cost_usd': None}
    except (KeyError, TypeError, ValueError, AttributeError):
        return unavailable


def combine_usage(rows):
    """Partial sums retain missingness; never turn a sum of known prices into full cost."""
    result = {key: sum(r[key] for r in rows) for key in ('call_intents', 'unpriced_calls')}
    for key in ('input_tokens', 'output_tokens', 'cache_read_tokens', 'cache_write_tokens', 'duration_ms'):
        known = [r[key]['recorded_sum'] for r in rows if r[key]['recorded_sum'] is not None]
        result[key] = {'recorded_sum': sum(known) if known else None,
                       'unknown_calls': sum(r[key]['unknown_calls'] for r in rows)}
    costs = [Decimal(r['recorded_model_cost_usd']) for r in rows if r['recorded_model_cost_usd'] is not None]
    result.update(recorded_model_cost_usd=str(sum(costs)) if costs else None, full_cost_usd=None)
    return result


def render(evidence):
    lines = ['Linked delivery evidence (ordinary managed Works; operator-recorded review).']
    if evidence.get('status') != 'available':
        return '\n'.join(lines + ['Optional delivery join unavailable. Other evidence is unchanged.'])
    lines.append(f"Linked completed executions: {len(evidence['deliveries'])}; comparison groups: {len(evidence['groups'])}.")
    lines.append('Compare within the same project and task class. Groups retain exact model, runtime and effort.')
    for group in evidence['groups']:
        lines.append('Comparable group: '+json.dumps(group, ensure_ascii=False))
    for row in evidence['deliveries']:
        lines.append(f"Delivery {row['work_id']} / {row['execution_origin_run_id']} · attempts: {row['attempt_count']}")
        lines.append('  Accepted without material rework: '+
                     {None: 'Unknown', True: 'Yes', False: 'No'}[row['accepted_without_material_rework']])
        lines.append('  Confirmed findings by cause: '+json.dumps(row['confirmed_findings_by_cause'])+
                     '; unresolved: '+str(row['unresolved_findings']))
        lines.append('  Recorded use, including attributed failed attempts and audits: '+json.dumps(row['usage']))
        lines.append('  Comparison gaps: '+', '.join(row['comparison_gaps']))
        for attempt in row['attempts']:
            state = withdrawal_state(attempt['review'])
            if state:
                lines.append('  '+state)
            lines.append('  Candidate / implementer / audit: '+json.dumps({
                'run_id': attempt['run_id'], 'revision': attempt['candidate_commit'],
                'models': attempt['implementer_models'], 'runtime': attempt['runtime'],
                'audit_artifact': attempt['audit']['artifact_sha256'] if attempt['audit'] else None,
                'review': attempt['review']}, ensure_ascii=False))
    lines.append('Operator assertions retain their references. Audit verdicts and CI alone do not establish quality.')
    lines.append('Unknown values remain unknown; direct sessions and controlled replays remain separate populations.')
    lines.append('Use Review delivery for an optional recorded decision. No automatic model preference is applied.')
    return '\n'.join(lines)


def _gap(code, message, **details):
    return {'code': code, 'message': message, **({'details': details} if details else {})}


def _verify_backlog_signoff(work_graph, descriptor, candidate):
    """Confirm the Backlog node is done and carries the exact relay-signoff binding for this train."""
    graph = read_json(regular(Path(work_graph)), max_bytes=32 * 1024 * 1024)
    nodes = graph.get('nodes')
    if isinstance(nodes, dict):
        node = nodes.get(descriptor.work_id)
        matches = [node] if isinstance(node, dict) else []
    elif isinstance(nodes, list):
        matches = [n for n in nodes if isinstance(n, dict) and n.get('id') == descriptor.work_id]
    else:
        matches = []
    if len(matches) != 1:
        return False, _gap('BACKLOG_NODE_MISSING_OR_DUPLICATE',
                           f'Backlog graph has {len(matches)} node(s) for {descriptor.work_id}.')
    node = matches[0]
    if str(node.get('work_status') or '').lower() != 'done':
        return False, _gap('BACKLOG_NODE_NOT_DONE',
                           f"Backlog node {descriptor.work_id} has work_status={node.get('work_status')!r}.")
    completion = node.get('completion') if isinstance(node.get('completion'), dict) else {}
    tokens = []
    for bucket in (completion.get('dod_evidence'), node.get('provenance')):
        if isinstance(bucket, list):
            tokens.extend(str(item) for item in bucket)
        elif isinstance(bucket, str):
            tokens.append(bucket)
    signoffs = [t for t in tokens if t.startswith('relay-signoff:')]
    for entry in signoffs:
        try:
            payload = json.loads(entry[len('relay-signoff:'):])
        except ValueError:
            continue
        if (isinstance(payload, dict)
                and payload.get('train') == descriptor.train_id
                and payload.get('descriptor_sha256') == descriptor.sha256
                and payload.get('candidate_sha256') == candidate.sha256
                and payload.get('candidate_commit') == candidate.payload['candidate_commit']):
            return True, None
    return False, _gap('BACKLOG_SIGNOFF_MISMATCH',
                       'Backlog node lacks a valid relay-signoff JSON binding train, descriptor_sha256, candidate_sha256, and candidate_commit.',
                       signoff_count=len(signoffs))


def qualify_closure(train_dir, *, run_receipt=None, repository_root=None, work_graph=None):
    """Read-only end-to-end qualification of intent -> candidate -> verification -> admission -> landing closure (AQA-01).

    Reuses existing OS/Kernel custody files without creating a parallel receipt store.
    Always returns `authority_granted=False` and `evidence_only=True`.
    """
    import subprocess
    from compute_plane.managed_process import host_executable
    from relay.candidate_change import (
        CANDIDATE_FILE, CandidateChangeRejected, read_candidate_receipt, verify_candidate_receipt,
    )
    from relay.executor_observation import verification_observed
    from relay.landing_policy import (
        AUDITOR_IDENTITY_FILE, EVIDENCE_FILE, IMPLEMENTER_IDENTITY_FILE, VERDICT_FILE,
        LandingPolicy, LandingPolicyRejected, evaluate_admission, read_evidence, read_identity,
        read_verdict, same_verdict,
    )
    from relay.train_execution import ExecutionDescriptorRejected, read_execution_descriptor

    train = regular(Path(train_dir).resolve())
    gaps = []
    checks = {
        'descriptor_valid': False,
        'proposal_bound': None,
        'candidate_valid': False,
        'verification_observed': False,
        'admission_bound': False,
        'train_landed': False,
        'run_receipt_bound': None,
        'git_target_contains_candidate': None,
        'backlog_signoff_bound': None,
        'delivery_review_consistent': None,
    }
    descriptor = None
    candidate = None
    work_id = None
    train_id = None

    # Read optional WORK_RUN.json origin metadata (native vs prepared run, repository root fallback).
    origin = None
    origin_path = train / 'WORK_RUN.json'
    if origin_path.is_file():
        try:
            origin = read_json(regular(origin_path), max_bytes=4 * 1024 * 1024)
        except (OSError, ValueError):
            origin = None

    receipt_data = None
    if run_receipt is not None:
        try:
            receipt_data = (run_receipt if isinstance(run_receipt, dict)
                            else read_json(regular(Path(run_receipt)), max_bytes=32 * 1024 * 1024))
        except (OSError, ValueError) as exc:
            checks['run_receipt_bound'] = False
            gaps.append(_gap('RUN_RECEIPT_UNREADABLE', f'Work run receipt unreadable: {exc}'))

    # 1. Execution descriptor (intent & criteria binding)
    try:
        descriptor = read_execution_descriptor(regular(train / 'EXECUTION_DESCRIPTOR.json'))
        checks['descriptor_valid'] = True
        work_id = descriptor.work_id
        train_id = descriptor.train_id
    except (OSError, ValueError, ExecutionDescriptorRejected) as exc:
        gaps.append(_gap('DESCRIPTOR_INVALID', f'Execution descriptor unavailable or invalid: {exc}'))

    # Resolve repository_root from argument, run receipt, or WORK_RUN.json (never pass None into Git inspection).
    repo_raw = repository_root
    if repo_raw is None and isinstance(receipt_data, dict) and isinstance(receipt_data.get('repository_root'), str):
        repo_raw = receipt_data['repository_root']
    if repo_raw is None and isinstance(origin, dict) and isinstance(origin.get('repository_root'), str):
        repo_raw = origin['repository_root']
    repo = Path(repo_raw).resolve() if repo_raw is not None else None

    # 2. Candidate receipt (re-derived against descriptor & real Git)
    if descriptor is not None:
        try:
            candidate = read_candidate_receipt(regular(train / CANDIDATE_FILE))
            if repo is None:
                expected = {
                    'train_id': descriptor.train_id,
                    'descriptor_sha256': descriptor.sha256,
                    'work_id': descriptor.work_id,
                    'repository': descriptor.execution_repository,
                    'base_commit': descriptor.base_commit,
                }
                if any(candidate.payload.get(k) != v for k, v in expected.items()):
                    raise CandidateChangeRejected('CANDIDATE_DESCRIPTOR_MISMATCH')
                gaps.append(_gap('REPOSITORY_ROOT_REQUIRED',
                                 'repository_root could not be resolved to re-derive candidate Git identity.'))
            else:
                verify_candidate_receipt(candidate, descriptor, repository_root=repo)
                checks['candidate_valid'] = True
        except (OSError, ValueError, CandidateChangeRejected) as exc:
            gaps.append(_gap('CANDIDATE_INVALID', f'Candidate receipt unavailable or mismatched: {exc}'))

    # 3. Native proposal & acceptance binding (required together for native runs or whenever either file exists)
    proposal_path = train / 'NATIVE_PROPOSAL.json'
    acceptance_path = train / 'NATIVE_ACCEPTANCE.json'
    is_native_run = isinstance(origin, dict) and not origin.get('prepared_implementation')
    if descriptor is not None and (is_native_run or proposal_path.exists() or acceptance_path.exists()):
        checks['proposal_bound'] = True
        if not proposal_path.is_file():
            checks['proposal_bound'] = False
            gaps.append(_gap('NATIVE_PROPOSAL_MISSING', 'NATIVE_PROPOSAL.json is missing for a native run.'))
        else:
            try:
                proposal = read_json(regular(proposal_path), max_bytes=4 * 1024 * 1024)
                if proposal.get('descriptor_sha256') != descriptor.sha256:
                    checks['proposal_bound'] = False
                    gaps.append(_gap('PROPOSAL_DESCRIPTOR_MISMATCH',
                                     'NATIVE_PROPOSAL.json descriptor_sha256 does not match EXECUTION_DESCRIPTOR.json.'))
            except (OSError, ValueError) as exc:
                checks['proposal_bound'] = False
                gaps.append(_gap('PROPOSAL_UNREADABLE', f'NATIVE_PROPOSAL.json unreadable: {exc}'))
        if not acceptance_path.is_file():
            checks['proposal_bound'] = False
            gaps.append(_gap('NATIVE_ACCEPTANCE_MISSING', 'NATIVE_ACCEPTANCE.json is missing for a native run.'))
        elif candidate is not None:
            try:
                acceptance = read_json(regular(acceptance_path), max_bytes=4 * 1024 * 1024)
                if (acceptance.get('status') != 'CANDIDATE_ACCEPTED'
                        or acceptance.get('candidate_sha256') != candidate.sha256
                        or acceptance.get('candidate_commit') != candidate.payload['candidate_commit']):
                    checks['proposal_bound'] = False
                    gaps.append(_gap('ACCEPTANCE_CANDIDATE_MISMATCH',
                                     'NATIVE_ACCEPTANCE.json does not bind CANDIDATE_CHANGE.json.'))
            except (OSError, ValueError) as exc:
                checks['proposal_bound'] = False
                gaps.append(_gap('ACCEPTANCE_UNREADABLE', f'NATIVE_ACCEPTANCE.json unreadable: {exc}'))

    # 4. Executor verification observation bound to exact descriptor & candidate
    if descriptor is not None and candidate is not None:
        if verification_observed(train, descriptor, candidate):
            checks['verification_observed'] = True
        else:
            gaps.append(_gap('VERIFICATION_OBSERVATION_INVALID',
                             'EXECUTOR_OBSERVATION.json is absent, failed, or does not bind this candidate.'))

    # 5. Landing evidence + admission verdict recomputation + audit report digest binding
    # Advisory audit cases alone (authority=NONE) never satisfy ADMISSION_VERDICT.json.
    if descriptor is not None and candidate is not None:
        try:
            evidence = read_evidence(regular(train / EVIDENCE_FILE))
            verdict_obj = read_verdict(regular(train / VERDICT_FILE))
            impl_id = read_identity(regular(train / IMPLEMENTER_IDENTITY_FILE))
            bound = True
            if (evidence.payload['train_id'] != descriptor.train_id
                    or evidence.payload['descriptor_sha256'] != descriptor.sha256
                    or evidence.payload['candidate_sha256'] != candidate.sha256):
                bound = False
                gaps.append(_gap('LANDING_EVIDENCE_BINDING_MISMATCH',
                                 'LANDING_EVIDENCE.json does not match train, descriptor, or candidate digest.'))
            if (verdict_obj.payload['evidence_sha256'] != evidence.sha256
                    or verdict_obj.payload['implementer_identity_sha256'] != impl_id.sha256):
                bound = False
                gaps.append(_gap('ADMISSION_VERDICT_BINDING_MISMATCH',
                                 'ADMISSION_VERDICT.json does not match LANDING_EVIDENCE.json or IMPLEMENTER_IDENTITY.json.'))
            audit_meta = verdict_obj.payload.get('audit') or {}
            auditor_id = None
            audit_sha = ''
            audit_passed = None
            if audit_meta.get('present'):
                report_path = train / 'AUDIT_REPORT.md'
                if not report_path.is_file():
                    bound = False
                    gaps.append(_gap('AUDIT_REPORT_MISSING',
                                     'ADMISSION_VERDICT.json references an audit report, but AUDIT_REPORT.md is missing.'))
                else:
                    audit_sha = hashlib.sha256(regular(report_path).read_bytes()).hexdigest()
                    if audit_sha != audit_meta.get('sha256'):
                        bound = False
                        gaps.append(_gap('AUDIT_REPORT_DIGEST_MISMATCH',
                                         'AUDIT_REPORT.md bytes do not match ADMISSION_VERDICT.json audit.sha256.'))
                if audit_meta.get('auditor_identity_sha256'):
                    auditor_id = read_identity(regular(train / AUDITOR_IDENTITY_FILE))
                    if auditor_id.sha256 != audit_meta['auditor_identity_sha256']:
                        bound = False
                        gaps.append(_gap('AUDITOR_IDENTITY_MISMATCH',
                                         'AUDITOR_IDENTITY.json does not match ADMISSION_VERDICT.json.'))
                audit_passed = audit_meta.get('passed')
            if bound:
                pol_raw = verdict_obj.payload.get('policy') or {}
                policy = LandingPolicy(
                    audit_mode=pol_raw.get('audit_mode', ''),
                    cross_vendor_preferred=pol_raw.get('cross_vendor_preferred', False),
                )
                recomputed = evaluate_admission(
                    evidence,
                    impl_id,
                    policy=policy,
                    auditor=auditor_id,
                    audit_passed=audit_passed,
                    audit_sha256=audit_sha,
                )
                if not same_verdict(verdict_obj, recomputed):
                    bound = False
                    gaps.append(_gap('ADMISSION_RECOMPUTATION_MISMATCH',
                                     'ADMISSION_VERDICT.json does not match deterministic policy/evidence recomputation.'))
            if verdict_obj.verdict != 'ADMITTED':
                bound = False
                gaps.append(_gap('ADMISSION_NOT_ADMITTED',
                                 f'ADMISSION_VERDICT.json verdict is {verdict_obj.verdict!r}, not ADMITTED.'))
            checks['admission_bound'] = bound
        except (OSError, ValueError, LandingPolicyRejected) as exc:
            gaps.append(_gap('MISSING_OR_INVALID_ADMISSION',
                             f'Admission bundle (evidence/verdict/identity) missing or invalid: {exc}'))

    # 6. Train terminal state must be LANDED even when run_receipt/work_graph are omitted
    state_path = train / 'STATE.json'
    if not state_path.is_file():
        gaps.append(_gap('TRAIN_STATE_MISSING', 'Train STATE.json is missing.'))
    else:
        try:
            train_state = read_json(regular(state_path), max_bytes=4 * 1024 * 1024)
            if train_state.get('status') == 'LANDED':
                checks['train_landed'] = True
            else:
                gaps.append(_gap('TRAIN_STATE_NOT_LANDED',
                                 f"Train STATE.json status is {train_state.get('status')!r}, not LANDED."))
        except (OSError, ValueError) as exc:
            gaps.append(_gap('TRAIN_STATE_UNREADABLE', f'Train STATE.json unreadable: {exc}'))

    # 7. Optional run.json receipt & delivery_review consistency
    if receipt_data is not None:
        checks['run_receipt_bound'] = True
        if receipt_data.get('schema') != 'tare.tools/work-run/1':
            checks['run_receipt_bound'] = False
            gaps.append(_gap('RUN_RECEIPT_SCHEMA_INVALID', 'Work run receipt has unsupported schema.'))
        elif descriptor is not None and candidate is not None:
            commit = candidate.payload['candidate_commit']
            if (receipt_data.get('work_id') != descriptor.work_id
                    or receipt_data.get('train_id') != descriptor.train_id
                    or receipt_data.get('candidate_commit') != commit):
                checks['run_receipt_bound'] = False
                gaps.append(_gap('RUN_RECEIPT_IDENTITY_MISMATCH',
                                 'Work run receipt work_id, train_id, or candidate_commit differs from train custody.'))
            landing = receipt_data.get('landing') if isinstance(receipt_data.get('landing'), dict) else {}
            if receipt_data.get('status') == 'SETTLED':
                if landing.get('landed') is not True:
                    checks['run_receipt_bound'] = False
                    gaps.append(_gap('RUN_SETTLED_WITHOUT_LANDING',
                                     'Work run claims SETTLED while landing.landed is not True.'))
                if landing.get('base_commit') and landing['base_commit'] != descriptor.base_commit:
                    checks['run_receipt_bound'] = False
                    gaps.append(_gap('RUN_LANDING_BASE_MISMATCH',
                                     'Work run landing.base_commit differs from descriptor.base_commit.'))
                if landing.get('landed_commit') and landing['landed_commit'] != commit:
                    checks['run_receipt_bound'] = False
                    gaps.append(_gap('RUN_LANDING_COMMIT_MISMATCH',
                                     'Work run landing.landed_commit differs from candidate_commit.'))
            else:
                checks['run_receipt_bound'] = False
                gaps.append(_gap('RUN_NOT_SETTLED',
                                 f"Work run status is {receipt_data.get('status')!r}, not SETTLED."))
        review = receipt_data.get('delivery_review')
        if isinstance(review, dict):
            checks['delivery_review_consistent'] = True
            expected_subj = subject(receipt_data)
            if review.get('subject') != expected_subj:
                checks['delivery_review_consistent'] = False
                gaps.append(_gap('DELIVERY_REVIEW_SUBJECT_MISMATCH',
                                 'delivery_review.subject does not match this run/candidate/audit.'))
            active = active_review(review)
            if active is not None and active.get('accepted') is True:
                confirmed = [f for f in (active.get('findings') or ())
                             if isinstance(f, dict) and f.get('disposition') == 'confirmed']
                if confirmed:
                    checks['delivery_review_consistent'] = False
                    gaps.append(_gap('DELIVERY_REVIEW_ACCEPTED_WITH_CONFIRMED_DEFECT',
                                     'Active delivery review accepts a candidate with confirmed unresolved defect(s).'))

    # 8. Git ancestry check (exact candidate commit present in target_ref)
    if repo is not None and descriptor is not None and candidate is not None:
        proc = subprocess.run(
            [host_executable('git', required=True), '-c', 'core.fsmonitor=false',
             'merge-base', '--is-ancestor', candidate.payload['candidate_commit'], descriptor.target_ref],
            cwd=repo, capture_output=True, text=True, check=False,
        )
        checks['git_target_contains_candidate'] = proc.returncode == 0
        if proc.returncode != 0:
            gaps.append(_gap('GIT_TARGET_MISSING_CANDIDATE',
                             f"Git target {descriptor.target_ref} does not contain candidate commit {candidate.payload['candidate_commit'][:12]}."))

    # 9. Optional Backlog signoff binding check
    if work_graph is not None and descriptor is not None and candidate is not None:
        try:
            ok, bg_gap = _verify_backlog_signoff(work_graph, descriptor, candidate)
            checks['backlog_signoff_bound'] = ok
            if bg_gap is not None:
                gaps.append(bg_gap)
        except (OSError, ValueError) as exc:
            checks['backlog_signoff_bound'] = False
            gaps.append(_gap('BACKLOG_GRAPH_UNREADABLE', f'Backlog graph unreadable: {exc}'))

    return {
        'schema': CLOSURE_QUALIFICATION_SCHEMA,
        'train_dir': str(train),
        'work_id': work_id,
        'train_id': train_id,
        'qualified': len(gaps) == 0,
        'authority_granted': False,
        'evidence_only': True,
        'checks': checks,
        'gaps': gaps,
    }
