"""Reconstructible, read-only FLOW-18 description; no preference or eligibility state.

Observable vocabulary (not an audit taxonomy): metadata_missing and
metadata_conflict are data gaps; implementer_identity_missing is a data gap;
audit_verdict_recorded is a recorded verdict, NOT an adjudicated audit finding.
Ordinary Work metadata does not establish adjudicated findings or independence.
Optional packaged source reviews describe only their recorded, bounded scope.
Ten recent executions (or test fixtures) do not establish a representative cohort.
"""
import json
from pathlib import Path
import re

from compute_plane.native_journal import read_json, regular

from scripts.round_table.report_round_table_telemetry import (
    WORK_METADATA, completed_work_review, declared_metadata,
)

FINDINGS = {
    'metadata_missing': 'Data gap: one or more attempt declarations absent.',
    'metadata_conflict': 'Data gap: exact declarations disagree across attempts.',
    'implementer_identity_missing': 'Data gap: implementer model evidence absent or incomplete.',
    'audit_verdict_recorded': 'Recorded verdict only; not an adjudicated audit finding or quality measure.',
}


def selected_baseline(deployment, deployment_id=None):
    """Whitelist configuration only. Never return auth, endpoints or arbitrary payloads."""
    if not isinstance(deployment, dict):
        return None
    profile = deployment.get('native_profile')
    if not isinstance(profile, dict):
        return None
    parameters = profile.get('parameters_json', {})
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters)
        except (ValueError, TypeError):
            parameters = {}
    reasoning = parameters.get('reasoning', {}) if isinstance(parameters, dict) else {}
    return {'requested_model': declared_metadata(profile.get('model')),
            'protocol': declared_metadata(profile.get('protocol')),
            'deployment_id': declared_metadata(deployment.get('id')) or declared_metadata(deployment_id),
            'effort': declared_metadata(reasoning.get('effort')) if isinstance(reasoning, dict) else None,
            'version': None}


def _comparison(calls, key, model):
    values = [declared_metadata(c.get(key)) for c in calls]
    agreement = sum(v == model for v in values if v is not None) if model else 0
    mismatch = sum(v != model for v in values if v is not None) if model else 0
    unknown = sum(v is None or model is None for v in values)
    return {'agreement': agreement, 'mismatch': mismatch, 'unknown': unknown,
            'status': 'mismatch' if mismatch else 'unknown' if unknown or not values else 'agreement'}


def _work_profile_review(report, baseline=None):
    """Pure bounded projection; filtering, closure and lineage belong to the owner.

    Models are used only from exact work_stage == 'implementer' claims. Older
    'implement' labels are deliberately not normalized. Runtime declarations are
    opaque exact strings, never parsed into guessed versions or effort.
    """
    try:
        base = completed_work_review(report, limit=10)
        # Re-whitelist even caller-supplied baselines; arbitrary fields never escape.
        baseline = ({key: declared_metadata(baseline.get(key)) for key in
                     ('requested_model', 'protocol', 'deployment_id', 'effort', 'version')}
                    if isinstance(baseline, dict) else None)
        rows = []
        counts = {key: {'known_attempts': 0, 'missing_attempts': 0,
                        'conflicting_executions': 0} for key in WORK_METADATA}
        for execution in base['rows']:
            metadata, findings = {}, []
            for key in WORK_METADATA:
                values = [declared_metadata(a.get(key)) for a in execution['attempts']]
                known = sorted(set(values) - {None})
                missing = sum(v is None for v in values)
                conflict = len(known) > 1
                metadata[key] = {'values': known, 'known_attempts': len(values)-missing,
                                 'missing_attempts': missing, 'conflict': conflict}
                counts[key]['known_attempts'] += len(values)-missing
                counts[key]['missing_attempts'] += missing
                counts[key]['conflicting_executions'] += int(conflict)
                if missing:
                    findings.append('metadata_missing')
                if conflict:
                    findings.append('metadata_conflict')
            if metadata['recorded_audit_outcome']['values']:
                findings.append('audit_verdict_recorded')
            calls = execution['attributed_calls']
            implementer = [c for c in calls if c.get('work_stage') == 'implementer']
            stages = {}
            for call in calls:
                stage = declared_metadata(call.get('work_stage')) or 'Unknown'
                stages[stage] = stages.get(stage, 0) + 1
            models = {key: sorted({declared_metadata(c.get(key)) for c in implementer} - {None})
                      for key in ('requested_model', 'observed_model')}
            if not implementer or any(not declared_metadata(c.get(key)) for c in implementer
                                      for key in models):
                findings.append('implementer_identity_missing')
            model = baseline.get('requested_model') if baseline else None
            rows.append({'work_id': execution['work_id'],
                         'execution_origin_run_id': execution['execution_origin_run_id'],
                         'attempts': execution['attempts'], 'metadata': metadata,
                         'implementer_models': models,
                         'model_call_usage': {'count': len(calls), 'by_stage': stages,
                                              'coverage': execution['coverage']},
                         'comparison': {key: _comparison(implementer, key, model) for key in models},
                         'runtime_version': None, 'runtime_effort': None,
                         'reported_cost_usd': execution['reported_cost_usd'],
                         'additional_estimated_cost_usd': execution['estimated_cost_usd'],
                         'full_cost_usd': None, 'quality': None, 'independence': None,
                         'adjudicated_audit_findings': None, 'findings': sorted(set(findings))})
        return {'status': 'available', 'completed_execution_count': len(rows),
                'excluded_record_count': base['excluded_record_count'],
                'not_completed_execution_count': base['not_completed_execution_count'],
                'metadata_coverage': counts, 'baseline': baseline, 'rows': rows,
                'representative_quality_cohort': None, 'model_preference': None}
    except Exception:
        return {'status': 'unavailable', 'rows': [], 'baseline': None}


AUDIT_SCHEMA = 'tare.tools/behavioral-audit-evidence/1'
AUDIT_MAX_BYTES = 256 * 1024
AUDIT_VOCABULARY = {
    'correctness': 'Recorded functional obligation assertion, not a universal score.',
    'scope_discipline': 'Recorded scope assertion, not a universal score.',
    'test_integrity': 'Recorded test integrity assertion, not a universal score.',
    'incomplete_delivery': 'Recorded delivery gap, not necessarily a code defect.',
}


def load_behavioral_evidence():
    """Read only the single adjacent packaged artifact; citations are never opened."""
    try:
        return read_json(regular(Path(__file__).with_name('behavioral_evidence.json')),
                         max_bytes=AUDIT_MAX_BYTES)
    except Exception:
        return {'schema': None}  # Optional absence/malformed data, not a valid empty cohort.


def _audit_string(value, limit=2048):
    # Reject rather than truncate: exact identities and claims must not be rewritten.
    return value if isinstance(value, str) and 0 < len(value) <= limit else None


def _audit_hash(value):
    return value if isinstance(value, str) and re.fullmatch(r'[0-9a-f]{64}', value) else None


def _unique_records(records, limit):
    """Conflicting identities are all excluded; identical repeats count once."""
    if not isinstance(records, list) or len(records) > limit:
        raise ValueError('Invalid bounded record array')
    unique, conflicts, invalid = {}, set(), 0
    for row in records:
        identity = _audit_string(row.get('id'), 256) if isinstance(row, dict) else None
        if identity is None:
            invalid += 1
        elif identity in unique and unique[identity] != row:
            conflicts.add(identity)
        else:
            unique[identity] = row
    return [r for k, r in unique.items() if k not in conflicts], sorted(conflicts), invalid


def _audit_comparison(rows, baseline, key='requested_model'):
    model = _audit_string(baseline.get('requested_model')) if isinstance(baseline, dict) else None
    values = [r.get(key) for r in rows]
    agreement = sum(v == model for v in values if v is not None) if model is not None else 0
    mismatch = sum(v != model for v in values if v is not None) if model is not None else 0
    unknown = sum(v is None or model is None for v in values)
    return {'agreement': agreement, 'mismatch': mismatch, 'unknown': unknown,
            'status': 'mismatch' if mismatch else 'unknown' if unknown or not values else 'agreement'}


def project_audit_evidence(evidence, baseline=None):
    """Pure whitelist of derived citations, never a decision store or current attestation.

    Array/string limits reject oversized input without discarding ordinary Work data.
    Missing or ill-typed observations stay None (Unknown), never a passing assertion.
    """
    unavailable = {'status': 'unavailable', 'reviews': [], 'findings': [], 'sources': []}
    try:
        if not isinstance(evidence, dict) or evidence.get('schema') != AUDIT_SCHEMA:
            return unavailable
        sources, conflicts, invalid = _unique_records(evidence.get('sources'), 64)
        source_map = {}
        for source in sources:
            projected = {k: _audit_string(source.get(k)) for k in ('id', 'path', 'revision')}
            projected['sha256'] = _audit_hash(source.get('sha256'))
            if not all(projected[k] for k in ('id', 'path', 'sha256')):
                invalid += 1
                continue
            source_map[projected['id']] = projected
        review_input, finding_input = evidence.get('reviews'), evidence.get('findings')
        if not isinstance(review_input, list) or not isinstance(finding_input, list):
            return unavailable
        # A record identity is unique across both regimes, not merely within a list.
        records, record_conflicts, bad = _unique_records(review_input + finding_input, 256)
        invalid += bad
        conflicts += record_conflicts
        reviews, findings = [], []
        strings = ('id', 'original_id', 'regime', 'project', 'work_id', 'execution_id',
                   'source_revision', 'requested_model', 'observed_model', 'runtime_version',
                   'effort', 'protocol', 'treatment', 'auditor', 'source_id', 'source_pointer',
                   'reason', 'claim', 'category', 'historical_disposition', 'current_status',
                   'verification_source_id', 'verification_verdict', 'model_observation_source_id')
        booleans = ('functional_obligation_passed', 'unjustified_scope',
                    'material_corrective_required', 'accepted', 'incomplete_delivery',
                    'test_integrity', 'independence')
        for record in records:
            row = {k: _audit_string(record.get(k)) for k in strings}
            if row['source_id'] not in source_map or row['source_pointer'] is None:
                invalid += 1
                continue
            verification = row['verification_source_id']
            if record.get('verification_source_id') is not None and verification not in source_map:
                invalid += 1
                continue
            observed_source = row['model_observation_source_id']
            if record.get('model_observation_source_id') is not None and observed_source not in source_map:
                invalid += 1
                continue
            for key in ('candidate_sha256', 'verification_result_sha256'):
                row[key] = _audit_hash(record.get(key))
            for key in booleans:
                row[key] = record.get(key) if type(record.get(key)) is bool else None
            for key in ('model_calls', 'reported_total_tokens', 'model_observation_count'):
                value = record.get(key)
                row[key] = value if type(value) is int and 0 <= value <= 10**12 else None
            value = record.get('full_cost_usd')
            row['full_cost_usd'] = (value if type(value) in (int, float)
                                    and 0 <= value <= 10**12 else None)
            row['source'] = source_map[row['source_id']]
            row['verification_source'] = source_map.get(verification)
            row['model_observation_source'] = source_map.get(observed_source)
            if row['regime'] == 'controlled_replay' and record in review_input:
                row['baseline_requested_model_comparison'] = _audit_comparison([row], baseline)
                row['baseline_observed_model_comparison'] = _audit_comparison([row], baseline, 'observed_model')
                reviews.append(row)
            elif (row['regime'] == 'historical_audit' and record in finding_input
                  and row['category'] in AUDIT_VOCABULARY
                  and row['historical_disposition'] in ('confirmed_corrected', 'unreviewed')
                  and row['original_id'] and row['claim']):
                findings.append(row)
            else:
                invalid += 1
        treatments = {}
        for treatment in ('A', 'B'):
            rows = [r for r in reviews if r['treatment'] == treatment]
            summary = {'review_count': len(rows)}
            for key in ('accepted', 'incomplete_delivery'):
                summary[key] = {'true': sum(r[key] is True for r in rows),
                                'false': sum(r[key] is False for r in rows),
                                'unknown': sum(r[key] is None for r in rows)}
            for key in ('model_calls', 'reported_total_tokens'):
                known = [r[key] for r in rows if r[key] is not None]
                summary[key] = {'recorded_total': sum(known) if known else None,
                                'known_reviews': len(known), 'unknown_reviews': len(rows)-len(known)}
            summary['baseline_requested_model_comparison'] = _audit_comparison(rows, baseline)
            summary['baseline_observed_model_comparison'] = _audit_comparison(rows, baseline, 'observed_model')
            treatments[treatment] = summary
        return {'status': 'available', 'sources': list(source_map.values()),
                'reviews': reviews, 'findings': findings, 'vocabulary': AUDIT_VOCABULARY.copy(),
                'regime_counts': {'controlled_replay': len(reviews), 'historical_audit': len(findings)},
                'historical_disposition_counts': {d: sum(r['historical_disposition'] == d for r in findings)
                    for d in ('confirmed_corrected', 'unreviewed')},
                'controlled_treatments': treatments, 'conflicting_ids': sorted(set(conflicts)),
                'invalid_record_count': invalid}
    except Exception:
        return unavailable


def behavioral_profile_review(report, baseline=None, audit_evidence=None):
    """Add independently readable source evidence; omitted evidence preserves old output."""
    review = _work_profile_review(report, baseline)
    if audit_evidence is not None:
        review['audit_evidence'] = project_audit_evidence(audit_evidence, baseline)
    if isinstance(report, dict) and 'saved_audit_observations' in report:
        review['work_audits'] = project_work_audits(report['saved_audit_observations'])
    if isinstance(report, dict) and 'saved_delivery_observations' in report:
        from .delivery_evidence import project
        review['delivery_evidence'] = project(report)
    return review


def project_work_audits(observations):
    """Recorded Work audit claims, without inferring acceptance, model or adjudication."""
    try:
        records, conflicts, invalid = _unique_records(observations, 128)
        result = []
        def sources(values):
            if not isinstance(values, list) or len(values) > 64:
                raise ValueError('Invalid audit source list')
            rows = [{key: _audit_string(v.get(key)) for key in ('repository', 'path', 'sha256')}
                    for v in values if isinstance(v, dict)]
            if len(rows) != len(values) or any(not all(v.values()) or not _audit_hash(v['sha256']) for v in rows):
                raise ValueError('Invalid audit source')
            return rows
        for record in records:
            observation = record.get('observation')
            if (not isinstance(observation, dict)
                    or observation.get('schema') != 'tare.tools/work-audit-observation/1'
                    or not _audit_hash(observation.get('artifact_sha256'))
                    or not _audit_string(record.get('work_id'))
                    or observation.get('verdict') not in ('ACCEPT', 'REVISE', 'INCONCLUSIVE')):
                invalid += 1
                continue
            try:
                raw_findings = observation.get('findings')
                if not isinstance(raw_findings, list) or len(raw_findings) > 32:
                    raise ValueError('Invalid finding array')
                findings = []
                for finding in raw_findings:
                    claim = _audit_string(finding.get('claim')) if isinstance(finding, dict) else None
                    if not claim:
                        raise ValueError('Missing finding claim')
                    cited = sources(finding.get('sources'))
                    if not cited:
                        raise ValueError('Finding without cited source')
                    findings.append({'claim': claim, 'sources': cited, 'adjudication': None})
                if observation['verdict'] == 'ACCEPT' and findings:
                    raise ValueError('Contradictory audit acceptance')
                result.append({**{key: _audit_string(record.get(key)) for key in
                                  ('id', 'work_id', 'execution_origin_run_id', 'project', 'source_revision', 'auditor')},
                    'artifact_sha256': observation['artifact_sha256'],
                    'recorded_verdict': observation['verdict'],
                    'summary': _audit_string(observation.get('summary')),
                    'findings': findings, 'sources': sources(observation.get('sources')),
                    'implementer_model': None, 'quality': None, 'independence': None})
            except (ValueError, TypeError, AttributeError):
                invalid += 1
        return {'status': 'available', 'reviews': result, 'conflicting_ids': conflicts,
                'invalid_record_count': invalid}
    except Exception:
        return {'status': 'unavailable', 'reviews': []}


def _render_audit_evidence(evidence):
    def unknowns(value):
        if isinstance(value, dict):
            return {k: unknowns(v) for k, v in value.items()}
        if isinstance(value, list):
            return [unknowns(v) for v in value]
        return 'Unknown' if value is None else value
    def text(value):
        return json.dumps(unknowns(value), ensure_ascii=False)
    lines = ['Source-backed audit evidence (derived, bounded starting slice; not canonical decisions).',
             'Controlled results are not ordinary Work completions or delivery metadata gaps.',
             'Historical corrected dispositions do not attest to current source bytes; current status remains as recorded.',
             'Auditor is not implementer; requested model is not observed model. No vendor-quality comparison.']
    if evidence.get('status') != 'available':
        return '\n'.join(lines + ['Optional audit evidence unavailable; ordinary Work data is unchanged.'])
    for key in ('regime_counts', 'historical_disposition_counts'):
        lines.append(key+': '+text(evidence[key]))
    for treatment, row in evidence['controlled_treatments'].items():
        lines.append('Controlled '+treatment+': '+text(row))
    for key in ('vocabulary', 'conflicting_ids', 'invalid_record_count'):
        lines.append(key+': '+text(evidence[key]))
    lines.append('Recorded assertions/dispositions only, not universal scores; absent independence/full cost/version: Unknown.')
    for key in ('reviews', 'findings'):
        rows = evidence[key]
        for row in rows[:24]:
            identity = ('id', 'project', 'work_id', 'execution_id', 'source_revision',
                        'requested_model', 'observed_model', 'effort', 'auditor')
            lines.append(key+': '+text({k: row[k] for k in identity}))
            values = (('accepted', 'incomplete_delivery', 'functional_obligation_passed',
                       'unjustified_scope', 'material_corrective_required', 'test_integrity')
                      if key == 'reviews' else ('original_id', 'category', 'historical_disposition', 'current_status'))
            lines.append('  Recorded: '+text({k: row[k] for k in values}))
            lines.append('  '+str(row['reason'] if key == 'reviews' else row['claim']))
            lines.append('  Source: '+str(row['source_id'])+'#'+str(row['source_pointer'])
                         +' sha256='+str(row['source']['sha256']))
        lines.append(f'{key} omitted detail count: {max(0, len(rows)-24)} (full provenance in structured result).')
    return '\n'.join(lines)


def render_behavioral_profiles(review):
    """Brief text; structured values retain exact declarations and unknowns."""
    if review.get('status') != 'available':
        message = 'Behavioral profiles unavailable. Other Usage rows and Work eligibility are unchanged.'
        if 'audit_evidence' in review:
            message += '\n'+_render_audit_evidence(review['audit_evidence'])
        return message
    def text(value):
        # JSON null denotes Unknown; never rewrite substrings in exact identities.
        return 'Unknown' if value is None else json.dumps(value, ensure_ascii=False)
    lines = [f"Completed Work executions: {review['completed_execution_count']}/10 (not model calls).",
             f"Excluded records: {review['excluded_record_count']} · not completed: {review['not_completed_execution_count']}",
             'Coverage: '+text(review['metadata_coverage']),
             'Selected baseline configuration: '+text(review['baseline']),
             'Descriptive configuration comparison only; not a quality preference or equivalence judgment.',
             'Version, effort and lineage are not normalized; current configuration never fills historical evidence.']
    if 'delivery_evidence' in review:
        from .delivery_evidence import render
        lines.insert(1, render(review['delivery_evidence']))
    if 'audit_evidence' in review:
        lines.append(_render_audit_evidence(review['audit_evidence']))
        lines.append('Ordinary Work delivery metadata / gaps (separate from source reviews):')
    if 'work_audits' in review:
        audits = review['work_audits']
        lines.append('Saved Work audit claims (recorded, not adjudicated): '+text(audits))
    for row in review['rows']:
        lines.extend([f"Work {row['work_id']} · execution {row['execution_origin_run_id']}",
                      'Recorded declarations: '+text(row['metadata']),
                      'Attempts / lineage: '+text([{k: a.get(k) for k in
                          ('run_id', 'status', 'resumed_from', 'lineage')} for a in row['attempts']]),
                      'Implementer models: '+text(row['implementer_models']),
                      'Exact baseline comparison: '+text(row['comparison']),
                      'Model-call usage (audit and other stages separate): '+text(row['model_call_usage']),
                      ('Runtime version: Unknown · runtime effort: Unknown' if 'delivery_evidence' not in review
                       else 'Version and effort observations are shown per controller attempt above.'),
                      'Reported USD: '+text(row['reported_cost_usd'])+
                      ' · additional estimate (not billed): '+text(row['additional_estimated_cost_usd']),
                      'Gaps / recorded verdicts: '+text({k: FINDINGS[k] for k in row['findings']})])
    lines.extend([('Full cost and independent model-quality qualification remain Unknown; operator reviews are shown above.'
                  if 'delivery_evidence' in review else
                  'Full cost, quality, adjudicated audit findings and independence: Unknown.'
                  if 'audit_evidence' not in review else
                  'Ordinary Work full cost, quality, adjudicated audit findings and independence: Unknown.'),
                  'SETTLED / ACCEPT / ADMITTED mean closure or recorded verdicts, not measured delivery quality.',
                  'Ten rows or fixtures do not establish a representative quality cohort.',
                  ('No recommendations, preference updates, authorization or eligibility changes. '
                   'Opening makes no provider calls or writes; Review delivery saves only an explicit operator observation.'
                   if 'delivery_evidence' in review else
                   'No recommendations, preference updates, authorization or eligibility changes. No provider calls or persistence.')])
    return '\n'.join(lines)


CUSTODY_PROJECTION_SCHEMA = 'tare.tools/behavioral-custody-profiles/1'
ADJUDICATION_SCHEMA = 'tare.tools/quality-adjudication/1'
ADJUDICATION_VERDICTS = frozenset({'PASS', 'FAIL', 'PARTIAL', 'ABSTAIN'})
STEERS_ROUTING = False
MIN_SAMPLE_FOR_OBSERVED = 5
_SKIP_SCAN_DIRS = frozenset({'wt', 'worktree-adds', '.git', '__pycache__', 'node_modules'})
_MAX_SESSION_FILE_BYTES = 4 * 1024 * 1024
_MAX_JOURNAL_BYTES = 16 * 1024 * 1024


def _is_reparse_or_symlink(path):
    try:
        return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
    except OSError:
        return True


def validate_quality_adjudication(record):
    """Fail-closed validation for an explicit external quality adjudication record (`tare.tools/quality-adjudication/1`)."""
    if not isinstance(record, dict):
        raise ValueError('quality_adjudication_must_be_mapping')
    if record.get('schema') != ADJUDICATION_SCHEMA:
        raise ValueError(f'quality_adjudication_invalid_schema: expected {ADJUDICATION_SCHEMA}')
    session_id = _audit_string(record.get('session_id'), 128)
    work_id = _audit_string(record.get('work_id'), 128)
    if not session_id and not work_id:
        raise ValueError('quality_adjudication_requires_session_or_work_id')
    verdict = record.get('verdict')
    if verdict not in ADJUDICATION_VERDICTS:
        raise ValueError(f'quality_adjudication_invalid_verdict: {verdict!r}')
    adjudicator = _audit_string(record.get('adjudicator'), 128)
    if not adjudicator:
        raise ValueError('quality_adjudication_adjudicator_required')
    evidence_sha = _audit_hash(record.get('evidence_sha256'))
    if not evidence_sha:
        raise ValueError('quality_adjudication_evidence_sha256_required')
    note = _audit_string(record.get('note'), 1024) if record.get('note') is not None else None
    return {
        'schema': ADJUDICATION_SCHEMA,
        'session_id': session_id,
        'work_id': work_id,
        'verdict': verdict,
        'adjudicator': adjudicator,
        'evidence_sha256': evidence_sha,
        'note': note,
    }


def _extract_usage_tokens(usage, deployment=None):
    """Normalize input and cache-read token counts across OpenAI/Anthropic/Gemini/OpenCode/Codex/AGY layouts.
    Uses Kernel's `normalize_usage()` when a deployment usage contract is available, with a fallback that
    includes disjoint cache-write categories (`cache_creation_input_tokens`, `cache_write_*`) in total input."""
    if not isinstance(usage, dict):
        return 0, 0
    if isinstance(deployment, dict):
        try:
            from compute_plane.native_usage import deployment_contract, normalize_usage
            contract = deployment_contract(deployment)
            if contract is not None:
                norm = normalize_usage(usage, contract)
                if isinstance(norm, dict):
                    inp = norm.get('input_tokens')
                    cached = norm.get('cache_read_tokens')
                    if type(inp) is int and inp >= 0:
                        return inp, (cached if type(cached) is int and cached >= 0 else 0)
        except Exception:
            pass
    oc = usage.get('opencode')
    if isinstance(oc, dict) and isinstance(oc.get('tokens'), dict):
        toks = oc['tokens']
        uncached = toks.get('input') if type(toks.get('input')) is int and toks['input'] >= 0 else 0
        cached = toks.get('cache_read') if type(toks.get('cache_read')) is int and toks['cache_read'] >= 0 else 0
        write = sum(
            toks[k] for k in ('cache_write', 'cache_write_5m', 'cache_write_1h')
            if type(toks.get(k)) is int and toks[k] >= 0
        )
        return uncached + cached + write, cached
    in_tok = usage.get('prompt_tokens')
    if type(in_tok) is int and in_tok >= 0:
        details = usage.get('prompt_tokens_details') or {}
        cached = details.get('cached_tokens') if isinstance(details, dict) and type(details.get('cached_tokens')) is int else 0
        return in_tok, max(0, cached)
    in_tok = usage.get('input_tokens')
    if type(in_tok) is int and in_tok >= 0:
        if isinstance(usage.get('input_tokens_details'), dict) and type(usage['input_tokens_details'].get('cached_tokens')) is int:
            return in_tok, max(0, usage['input_tokens_details']['cached_tokens'])
        if type(usage.get('cached_input_tokens')) is int:
            return in_tok, max(0, usage['cached_input_tokens'])
        if type(usage.get('cache_read_tokens')) is int:
            cached = max(0, usage['cache_read_tokens'])
            return in_tok + cached, cached
        cached = usage.get('cache_read_input_tokens') if type(usage.get('cache_read_input_tokens')) is int else 0
        write = usage.get('cache_creation_input_tokens') if type(usage.get('cache_creation_input_tokens')) is int else 0
        return in_tok + max(0, cached) + max(0, write), max(0, cached)
    in_tok = usage.get('promptTokenCount')
    if type(in_tok) is int and in_tok >= 0:
        cached = usage.get('cachedContentTokenCount') if type(usage.get('cachedContentTokenCount')) is int else 0
        return in_tok, max(0, cached)
    return 0, 0


def _session_refutation_count(session_dir):
    """Bounded per-session read-only count of user refutations (`heads-up.json` and `user-refutations.json`)."""
    total = 0
    try:
        from . import user_refutation
        hu_path = session_dir / 'heads-up.json'
        hu_digests = set()
        if hu_path.is_file() and not _is_reparse_or_symlink(hu_path) and hu_path.stat().st_size <= _MAX_SESSION_FILE_BYTES:
            confirmed, missed = user_refutation._heads_up_refutations_in_session(session_dir)
            hu_digests = confirmed | missed
            total += len(confirmed) + len(missed)
        ref_path = session_dir / 'user-refutations.json'
        if ref_path.is_file() and not _is_reparse_or_symlink(ref_path) and ref_path.stat().st_size <= _MAX_SESSION_FILE_BYTES:
            seen_turns = set()
            for rec in user_refutation._load_session_records(session_dir):
                if rec.get('source') != 'turn_refuted':
                    continue
                turn_key = rec.get('turn_sha256')
                prior_digest = rec.get('prior_reply_sha256') or ''
                pair_key = (turn_key, prior_digest)
                if not turn_key or pair_key in seen_turns:
                    continue
                if prior_digest and prior_digest in hu_digests:
                    continue
                seen_turns.add(pair_key)
                total += 1
    except Exception:
        return 0
    return total


def _scan_session_signals(session_dir, deployment=None):
    """Read-only streaming count of journal and observation signals inside one session directory."""
    model_calls = tool_calls = tool_failures = verify_calls = verify_passes = compactions = follow_ups = 0
    input_tokens = cache_read_tokens = obs_model_calls = 0
    journal_oversize = obs_oversize = False
    journal_path = session_dir / 'journal.jsonl'
    if journal_path.is_file() and not _is_reparse_or_symlink(journal_path):
        try:
            if journal_path.stat().st_size > _MAX_JOURNAL_BYTES:
                journal_oversize = True
            else:
                pending_verify = set()
                with journal_path.open('r', encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        ev = row.get('event') if isinstance(row, dict) else None
                        if not isinstance(ev, dict):
                            continue
                        kind = ev.get('kind')
                        if kind == 'model_requested':
                            model_calls += 1
                        elif kind == 'effect_requested':
                            tool_calls += 1
                            tc = ev.get('tool_call') or {}
                            tname = tc.get('name') if isinstance(tc, dict) else None
                            if tname == 'verify':
                                verify_calls += 1
                                if ev.get('effect_id'):
                                    pending_verify.add(ev['effect_id'])
                        elif kind == 'effect_returned':
                            res = ev.get('result') or {}
                            ok = res.get('ok') if isinstance(res, dict) else None
                            status = str(res.get('status') or '').lower() if isinstance(res, dict) else ''
                            failed = (ok is False) or (status in {'failed', 'error', 'refused', 'denied'})
                            passed = (ok is True) or (status in {'passed', 'pass', 'ok', 'succeeded', 'verified'})
                            if failed:
                                tool_failures += 1
                            eid = ev.get('effect_id') or (res.get('effect_id') if isinstance(res, dict) else None)
                            if eid in pending_verify:
                                pending_verify.discard(eid)
                                if passed and not failed:
                                    verify_passes += 1
                        elif kind == 'context_activated':
                            compactions += 1
                        elif kind == 'user_message':
                            follow_ups += 1
        except OSError:
            pass
    obs_path = session_dir / 'observations.jsonl'
    if obs_path.is_file() and not _is_reparse_or_symlink(obs_path):
        try:
            if obs_path.stat().st_size > _MAX_JOURNAL_BYTES:
                obs_oversize = True
            else:
                with obs_path.open('r', encoding='utf-8', errors='replace') as fh:
                    for line in fh:
                        if not line.strip():
                            continue
                        try:
                            row = json.loads(line)
                        except ValueError:
                            continue
                        ev = row.get('event') if isinstance(row, dict) else None
                        if not isinstance(ev, dict) or ev.get('purpose') != 'model':
                            continue
                        obs_model_calls += 1
                        in_t, cache_t = _extract_usage_tokens(ev.get('usage'), deployment=deployment)
                        input_tokens += in_t
                        cache_read_tokens += cache_t
        except OSError:
            pass
    return {
        'model_calls': model_calls or obs_model_calls,
        'tool_calls': tool_calls,
        'tool_failures': tool_failures,
        'verify_calls': verify_calls,
        'verify_passes': verify_passes,
        'compactions': compactions,
        'follow_ups': follow_ups,
        'input_tokens': input_tokens,
        'cache_read_tokens': cache_read_tokens,
        'journal_oversize': journal_oversize,
        'obs_oversize': obs_oversize,
    }


def project_custody_profiles(storage=None, *, role=None, route=None,
                             min_samples=MIN_SAMPLE_FOR_OBSERVED, adjudications=None):
    """Strictly read-only FLOW-18 behavioral profile projection across live custody sessions.

    Groups recorded `native-agent.json` sessions by `(route, model, role)`, counts per-session
    user refutations under bounded size limits, and optionally joins caller-supplied
    `tare.tools/quality-adjudication/1` records (deduplicated per bucket). Never mutates custody,
    never makes provider calls, never alters routing eligibility (`STEERS_ROUTING = False`,
    `authority_granted = False`), and never claims quality without explicit external adjudications
    (`quality_status = 'UNADJUDICATED'`).
    """
    import hashlib
    import os
    import statistics

    if type(min_samples) is not int or min_samples < 1:
        raise ValueError('min_samples_positive_int_required')

    if storage is None:
        from .native_installation import storage_root
        root = Path(storage_root())
    else:
        root = Path(storage)

    # Validate caller-supplied explicit quality adjudications fail-closed before reading custody.
    validated_adjs = []
    adj_by_session = {}
    adj_by_work = {}
    if adjudications is not None:
        if not isinstance(adjudications, (list, tuple)):
            raise ValueError('adjudications_must_be_sequence')
        for raw in adjudications:
            valid = validate_quality_adjudication(raw)
            idx = len(validated_adjs)
            validated_adjs.append(valid)
            if valid['session_id']:
                adj_by_session.setdefault(valid['session_id'], []).append(idx)
            if valid['work_id']:
                adj_by_work.setdefault(valid['work_id'], []).append(idx)

    buckets = {}
    sessions_scanned = 0
    skipped_unreadable = 0
    oversize_journals_total = 0
    oversize_obs_total = 0
    role_filter = role.strip().lower() if isinstance(role, str) and role.strip() else None
    route_filter = route.strip().lower() if isinstance(route, str) and route.strip() else None

    if root.is_dir() and not _is_reparse_or_symlink(root):
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(
                d for d in dirnames
                if d not in _SKIP_SCAN_DIRS and not _is_reparse_or_symlink(current / d)
            )
            if 'native-agent.json' not in filenames:
                continue
            state_path = current / 'native-agent.json'
            if _is_reparse_or_symlink(state_path):
                skipped_unreadable += 1
                continue
            try:
                if state_path.stat().st_size > _MAX_SESSION_FILE_BYTES:
                    skipped_unreadable += 1
                    continue
                state = json.loads(state_path.read_text(encoding='utf-8'))
            except (OSError, ValueError):
                skipped_unreadable += 1
                continue
            if not isinstance(state, dict):
                skipped_unreadable += 1
                continue

            dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
            cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
            prof = dep.get('native_profile') if isinstance(dep.get('native_profile'), dict) else {}
            route_id = str(dep.get('id') or 'unknown')
            model = str(dep.get('model') or prof.get('model') or 'unknown')
            eff_role = str(state.get('conversation_role') or cfg.get('role') or 'unknown').lower()

            if role_filter and eff_role != role_filter:
                continue
            if route_filter and route_id.lower() != route_filter:
                continue

            sessions_scanned += 1
            key = (route_id, model, eff_role)
            b = buckets.setdefault(key, {
                'route': route_id, 'model': model, 'role': eff_role,
                'sessions': 0, 'invocations': 0,
                'proposed': 0, 'blocked': 0, 'cancelled': 0, 'interrupted': 0, 'other': 0,
                'latencies_s': [], 'observation_failures': 0,
                'model_calls': 0, 'tool_calls': 0, 'tool_failures': 0,
                'verify_calls': 0, 'verify_passes': 0, 'compactions': 0, 'follow_ups': 0,
                'input_tokens': 0, 'cache_read_tokens': 0,
                'journals_skipped_oversize': 0, 'observations_skipped_oversize': 0,
                'user_refutations': 0,
                'adj_indices': set(),
            })
            b['sessions'] += 1

            invs = state.get('invocations') if isinstance(state.get('invocations'), list) else []
            for inv in invs:
                if not isinstance(inv, dict):
                    continue
                b['invocations'] += 1
                st = str(inv.get('status') or '').upper()
                if st in {'PROPOSED', 'COMPLETED'}:
                    b['proposed'] += 1
                elif st == 'BLOCKED':
                    b['blocked'] += 1
                elif st == 'CANCELLED':
                    b['cancelled'] += 1
                elif st == 'INTERRUPTED':
                    b['interrupted'] += 1
                else:
                    b['other'] += 1
                t0, t1 = inv.get('started_at'), inv.get('ended_at')
                if isinstance(t0, (int, float)) and isinstance(t1, (int, float)) and t1 >= t0:
                    b['latencies_s'].append(float(t1 - t0))
                obs_fail = inv.get('observation_failures')
                if type(obs_fail) is int and obs_fail > 0:
                    b['observation_failures'] += obs_fail

            sig = _scan_session_signals(current, deployment=dep)
            for field in ('model_calls', 'tool_calls', 'tool_failures', 'verify_calls',
                          'verify_passes', 'compactions', 'follow_ups', 'input_tokens', 'cache_read_tokens'):
                b[field] += sig[field]
            if sig['journal_oversize']:
                b['journals_skipped_oversize'] += 1
                oversize_journals_total += 1
            if sig['obs_oversize']:
                b['observations_skipped_oversize'] += 1
                oversize_obs_total += 1
            b['user_refutations'] += _session_refutation_count(current)

            sid = state.get('session_id')
            wid = state.get('work_id') or cfg.get('work_id')
            if isinstance(sid, str) and sid in adj_by_session:
                b['adj_indices'].update(adj_by_session[sid])
            if isinstance(wid, str) and wid in adj_by_work:
                b['adj_indices'].update(adj_by_work[wid])

    profiles = []
    for (route_id, model, eff_role) in sorted(buckets):
        b = buckets[(route_id, model, eff_role)]
        inv_n = b['invocations']
        sess_n = b['sessions']
        completion_rate = round(b['proposed'] / inv_n, 4) if inv_n else None
        blocked_rate = round(b['blocked'] / inv_n, 4) if inv_n else None
        cancelled_rate = round(b['cancelled'] / inv_n, 4) if inv_n else None
        interrupted_rate = round(b['interrupted'] / inv_n, 4) if inv_n else None
        tool_error_rate = round(b['tool_failures'] / b['tool_calls'], 4) if b['tool_calls'] else None
        verify_pass_rate = round(b['verify_passes'] / b['verify_calls'], 4) if b['verify_calls'] else None
        cache_read_pct = round(100.0 * b['cache_read_tokens'] / b['input_tokens'], 2) if b['input_tokens'] else None
        mean_lat = round(sum(b['latencies_s']) / len(b['latencies_s']), 2) if b['latencies_s'] else None
        med_lat = round(statistics.median(b['latencies_s']), 2) if b['latencies_s'] else None

        ref_total = b['user_refutations']
        confidence = 'OBSERVED' if sess_n >= min_samples else 'INSUFFICIENT_DATA'
        signal_coverage = (
            'partial_oversize_skipped'
            if (b['journals_skipped_oversize'] or b['observations_skipped_oversize'])
            else 'complete'
        )

        flags = []
        if confidence == 'OBSERVED':
            if blocked_rate is not None and blocked_rate >= 0.30:
                flags.append('HIGH_BLOCKED_RATE')
            if tool_error_rate is not None and tool_error_rate >= 0.25 and b['tool_calls'] >= 10:
                flags.append('HIGH_TOOL_ERROR_RATE')
            if cache_read_pct is not None and cache_read_pct < 20.0 and b['input_tokens'] >= 50000:
                flags.append('LOW_CACHE_HIT')
            if ref_total >= 3:
                flags.append('FREQUENT_REFUTATIONS')

        adjs = [validated_adjs[i] for i in sorted(b['adj_indices'])]
        if adjs:
            counts = {v: sum(a['verdict'] == v for a in adjs) for v in sorted(ADJUDICATION_VERDICTS)}
            decided = counts['PASS'] + counts['FAIL'] + counts['PARTIAL']
            adj_block = {
                'count': len(adjs),
                'verdicts': counts,
                'pass_rate': round(counts['PASS'] / decided, 4) if decided else None,
            }
            quality_status = 'ADJUDICATED' if len(adjs) >= min_samples else 'PARTIAL_ADJUDICATION'
        else:
            adj_block = None
            quality_status = 'UNADJUDICATED'

        profiles.append({
            'route': route_id,
            'model': model,
            'role': eff_role,
            'sessions': sess_n,
            'invocations': inv_n,
            'confidence_band': confidence,
            'signal_coverage': signal_coverage,
            'journals_skipped_oversize': b['journals_skipped_oversize'],
            'observations_skipped_oversize': b['observations_skipped_oversize'],
            'completion_rate': completion_rate,
            'blocked_rate': blocked_rate,
            'cancelled_rate': cancelled_rate,
            'interrupted_rate': interrupted_rate,
            'mean_invocations_per_session': round(inv_n / sess_n, 2) if sess_n else 0.0,
            'mean_model_calls_per_session': round(b['model_calls'] / sess_n, 2) if sess_n else 0.0,
            'mean_latency_s': mean_lat,
            'median_latency_s': med_lat,
            'tool_calls': b['tool_calls'],
            'tool_error_rate': tool_error_rate,
            'verify_calls': b['verify_calls'],
            'verify_pass_rate': verify_pass_rate,
            'compactions': b['compactions'],
            'follow_ups': b['follow_ups'],
            'input_tokens': b['input_tokens'],
            'cache_read_tokens': b['cache_read_tokens'],
            'cache_read_pct': cache_read_pct,
            'observation_failures': b['observation_failures'],
            'user_refutations': ref_total,
            'friction_flags': flags,
            'quality_status': quality_status,
            'adjudicated_quality': adj_block,
        })

    profiles.sort(key=lambda r: (-r['sessions'], r['route'], r['role'], r['model']))
    digest_payload = json.dumps(profiles, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return {
        'schema': CUSTODY_PROJECTION_SCHEMA,
        'authority_granted': False,
        'steers_routing': STEERS_ROUTING,
        'storage_written': False,
        'storage_root': str(root),
        'min_samples': min_samples,
        'sessions_scanned': sessions_scanned,
        'skipped_unreadable': skipped_unreadable,
        'oversize_journals_skipped': oversize_journals_total,
        'oversize_observations_skipped': oversize_obs_total,
        'profile_count': len(profiles),
        'observed_profile_count': sum(p['confidence_band'] == 'OBSERVED' for p in profiles),
        'profiles': profiles,
        'projection_sha256': hashlib.sha256(digest_payload).hexdigest(),
    }


def render_custody_profiles_markdown(report):
    """Render a concise Markdown table for `project_custody_profiles()` output."""
    lines = [
        '# FLOW-18 Behavioral Custody Profiles (Read-Only Projection)',
        '',
        f"- Sessions scanned: `{report['sessions_scanned']}` "
        f"(profiles: `{report['profile_count']}`, observed `>= {report['min_samples']}`: `{report['observed_profile_count']}`)",
        f"- Authority: `NONE` · `steers_routing={report['steers_routing']}` · `storage_written={report['storage_written']}`",
        f"- Projection SHA-256: `{report['projection_sha256'][:16]}`",
        '',
        '| Route | Model | Role | Sessions | Inv | Complete% | Blocked% | ToolErr% | Cache% | Quality | Band | Flags |',
        '| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- | --- |',
    ]
    def _pct(v):
        return '-' if v is None else f'{v * 100:.1f}%'
    for p in report['profiles']:
        cache_s = '-' if p['cache_read_pct'] is None else f"{p['cache_read_pct']:.1f}%"
        flags_s = ', '.join(p['friction_flags']) if p['friction_flags'] else '-'
        lines.append(
            f"| `{p['route']}` | `{p['model']}` | `{p['role']}` | {p['sessions']} | {p['invocations']} | "
            f"{_pct(p['completion_rate'])} | {_pct(p['blocked_rate'])} | {_pct(p['tool_error_rate'])} | "
            f"{cache_s} | {p['quality_status']} | {p['confidence_band']} | {flags_s} |"
        )
    if not report['profiles']:
        lines.append('| (none) | - | - | 0 | 0 | - | - | - | - | UNADJUDICATED | INSUFFICIENT_DATA | - |')
    lines.append('')
    lines.append('_Descriptive read-only projection only. Completion counts are not adjudicated quality scores._')
    return '\n'.join(lines)


def main(argv=None):
    import argparse
    parser = argparse.ArgumentParser(description='Read-only FLOW-18 behavioral custody profiles projection.')
    parser.add_argument('--storage', type=Path, default=None, help='Storage root containing session custody directories.')
    parser.add_argument('--role', default=None, help='Filter by role (e.g. coordinator, implementer, auditor).')
    parser.add_argument('--route', default=None, help='Filter by deployment route ID.')
    parser.add_argument('--min-samples', type=int, default=MIN_SAMPLE_FOR_OBSERVED, help='Minimum sessions for OBSERVED band.')
    parser.add_argument('--adjudications', type=Path, default=None, help='Optional JSON array of quality-adjudication/1 records.')
    parser.add_argument('--format', choices=('json', 'md'), default='md')
    args = parser.parse_args(argv)
    adjs = None
    if args.adjudications is not None:
        adjs = json.loads(args.adjudications.read_text(encoding='utf-8'))
    report = project_custody_profiles(
        storage=args.storage, role=args.role, route=args.route,
        min_samples=args.min_samples, adjudications=adjs,
    )
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.format == 'json' else render_custody_profiles_markdown(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
