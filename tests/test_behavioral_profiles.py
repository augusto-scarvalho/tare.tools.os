"""Offline FLOW-18 descriptive projection and additive fail-open UI contracts."""
from copy import deepcopy
import asyncio
import json

import pytest

from relay import behavioral_profiles as profiles, flow_usage
from scripts.round_table import report_round_table_telemetry as telemetry
from test_completed_work_review import settled
from test_completed_work_usage import owner, saved_work_rows
from test_inference_telemetry import save
from test_native_work_telemetry import native_call, usage, work
from test_work_call_attribution_report import claim


def evidence(tmp_path):
    save(tmp_path/'origin/run.json', work('origin', repository_root='project-a',
         runtime_identity='runtime/1 effort=low', task_class='change',
         inference_calls=[claim(stage='implementer')]))
    save(tmp_path/'resume/run.json', settled('resume', 22, resumed_from='origin',
         repository_root='project-b', runtime_identity='runtime/2 effort=high',
         recorded_audit_outcome='ACCEPT',
         inference_calls=[claim('session/model/2', 'code-audit'),
                          claim('session/model/3', 'implement')]))
    save(tmp_path/'copy/run.json', settled('resume', 22, resumed_from='origin',
         repository_root='project-b', runtime_identity='runtime/2 effort=high',
         recorded_audit_outcome='ACCEPT',
         inference_calls=[claim('session/model/2', 'code-audit'),
                          claim('session/model/3', 'implement')]))
    save(tmp_path/'usage.json', usage(native_call(),
         native_call('session/model/2', observation={'requested_model': 'audit-only',
                     'observed_model': 'auditor', 'status': 'complete'}),
         native_call('session/model/3')))
    return telemetry.collect([tmp_path], include_work_metadata=True)


def test_resume_failed_attempts_work_not_calls_and_stage_separation(tmp_path):
    report = evidence(tmp_path)
    before = deepcopy(report)
    result = profiles.behavioral_profile_review(report, {'requested_model': 'requested'})
    assert report == before
    assert result['completed_execution_count'] == 1
    row, = result['rows']
    assert {a['status'] for a in row['attempts']} == {'FAILED', 'SETTLED'}
    assert len(row['attempts']) == 2
    assert row['model_call_usage']['count'] == 3
    assert row['model_call_usage']['by_stage'] == {'implementer': 1, 'code-audit': 1, 'implement': 1}
    assert row['implementer_models'] == {'requested_model': ['requested'], 'observed_model': ['observed']}
    assert row['comparison']['requested_model']['status'] == 'agreement'
    assert row['comparison']['observed_model']['status'] == 'mismatch'
    metadata = row['metadata']
    assert metadata['repository_root']['values'] == ['project-a', 'project-b']
    assert metadata['repository_root']['conflict']
    assert metadata['runtime_identity']['values'] == ['runtime/1 effort=low', 'runtime/2 effort=high']
    assert metadata['task_class']['missing_attempts'] == 1
    assert result['metadata_coverage']['repository_root']['conflicting_executions'] == 1
    assert {'metadata_conflict', 'metadata_missing', 'audit_verdict_recorded'} <= set(row['findings'])
    for key in ('quality', 'independence', 'adjudicated_audit_findings', 'full_cost_usd',
                'runtime_version', 'runtime_effort'):
        assert row[key] is None
    text = profiles.render_behavioral_profiles(result)
    for phrase in ('not model calls', 'not measured delivery quality', 'not an adjudicated audit finding',
                   'not a quality preference or equivalence judgment', 'runtime/1 effort=low'):
        assert phrase in text


@pytest.mark.parametrize('model,status', [('requested', 'agreement'), ('Requested', 'mismatch'),
                                          ('requested-v2', 'mismatch'), (None, 'unknown')])
def test_exact_baseline_unknown_effort_version_and_whitelist(tmp_path, model, status):
    baseline = profiles.selected_baseline({'id': 'selected-id', 'auth': 'PRIVATE',
        'native_profile': {'model': model, 'protocol': 'responses', 'endpoint': 'PRIVATE',
                           'parameters_json': '{"reasoning":{"effort":"high"},"secret":"PRIVATE"}'}})
    assert 'PRIVATE' not in json.dumps(baseline)
    assert baseline['effort'] == 'high' and baseline['version'] is None
    row, = profiles.behavioral_profile_review(evidence(tmp_path), baseline)['rows']
    assert row['comparison']['requested_model']['status'] == status
    assert row['runtime_version'] is row['runtime_effort'] is None


@pytest.mark.parametrize('data', [None, [], {'work_runs': [None]}, {'work_runs': 'bad'}])
def test_malformed_optional_projection_is_unavailable(data):
    result = profiles.behavioral_profile_review(data)
    assert result['status'] == 'unavailable'
    assert 'unavailable' in profiles.render_behavioral_profiles(result)


def test_empty_legacy_and_administrative_verdicts_stay_unknown(tmp_path):
    empty = profiles.behavioral_profile_review({})
    assert empty['rows'] == [] and empty['completed_execution_count'] == 0
    for day, verdict in enumerate(('SETTLED', 'ACCEPT', 'ADMITTED'), 1):
        save(tmp_path/str(day)/'run.json', settled(str(day), day, recorded_audit_outcome=verdict))
    result = profiles.behavioral_profile_review(telemetry.collect([tmp_path], include_work_metadata=True),
                                               {'requested_model': 'current', 'effort': 'high'})
    assert result['representative_quality_cohort'] is result['model_preference'] is None
    for row in result['rows']:
        assert row['implementer_models']['requested_model'] == []
        assert row['comparison']['requested_model']['status'] == 'unknown'
        assert row['metadata']['runtime_identity']['values'] == []
        assert row['quality'] is row['adjudicated_audit_findings'] is None


def test_bounded_projection(tmp_path):
    for day in range(1, 12):
        save(tmp_path/str(day)/'run.json', settled(str(day), day))
    result = profiles.behavioral_profile_review(telemetry.collect([tmp_path]))
    assert len(result['rows']) == result['completed_execution_count'] == 10
    assert result['representative_quality_cohort'] is None


def test_additive_projection_reuses_report_and_failure_keeps_existing_rows(tmp_path, monkeypatch):
    monkeypatch.setattr(flow_usage, 'completed_work_usage_rows', saved_work_rows)
    control, custody = owner(tmp_path)
    save(custody/'done/run.json', settled('done'))
    calls = []
    collect = telemetry.collect
    def counted(*args, **kwargs):
        report = collect(*args, **kwargs)
        calls.append(report)
        return report
    monkeypatch.setattr(telemetry, 'collect', counted)
    seen = []
    project = profiles.behavioral_profile_review
    def capture(report, baseline=None, audit_evidence=None):
        seen.append(report)
        return project(report, baseline, audit_evidence=audit_evidence)
    monkeypatch.setattr(profiles, 'behavioral_profile_review', capture)
    rows = flow_usage.completed_work_usage_rows(control, include_provider_pilot=True,
                                                include_behavioral_profiles=True)
    assert len(calls) == 1 and seen[0] is calls[0]
    assert [r['id'] for r in rows] == ['completed-work-review', 'provider-pilot-review', 'behavioral-profiles']
    original = rows[:2]
    def broken(*args, **kwargs):
        raise ValueError('PRIVATE')
    monkeypatch.setattr(profiles, 'render_behavioral_profiles', broken)
    failed = flow_usage.completed_work_usage_rows(control, include_provider_pilot=True,
                                                  include_behavioral_profiles=True)
    assert failed[:2] == original
    assert 'unavailable' in failed[-1]['label'] and 'PRIVATE' not in json.dumps(failed)
    assert len(flow_usage.completed_work_usage_rows(control)) == 1


def test_baseline_loading_failure_does_not_hide_usage(tmp_path, monkeypatch):
    from relay.console_workbench import WorkbenchPanel
    from relay.native_console import WorkConsole
    from test_native_console import FakeBackend
    from dataclasses import replace
    monkeypatch.setattr(flow_usage, 'completed_work_usage_rows', saved_work_rows)
    control, custody = owner(tmp_path)
    save(custody/'done/run.json', settled('done'))
    monkeypatch.setattr('relay.relay_mesh.RELAY_ROOT', control)
    monkeypatch.setattr(flow_usage, 'flow_usage_rows', lambda *a, **k: [])
    def broken(*args):
        raise ValueError('PRIVATE baseline')
    monkeypatch.setattr('relay.native_generation.load_deployment', broken)
    async def scenario():
        backend = FakeBackend()
        app = WorkConsole(tmp_path, backend=backend, initial_mode='assistant')
        async with app.run_test() as pilot:
            await app.workers.wait_for_complete()
            selection = replace(app.selection(), profile='explicit.json', deployment='selected')
            monkeypatch.setattr(app, 'selection', lambda: selection)
            app.action_usage(); await pilot.pause()
            assert isinstance(app.screen, WorkbenchPanel)
            ids = [r['id'] for r in app.screen.rows]
            assert all(key in ids for key in ('completed-work-review', 'provider-pilot-review', 'behavioral-profiles'))
            assert 'PRIVATE' not in json.dumps(app.screen.rows)
            assert not backend.launches
    asyncio.run(scenario())


def test_empty_owner_still_exposes_selected_baseline_without_creating_custody(tmp_path):
    control, custody = owner(tmp_path)
    before = set(tmp_path.rglob('*'))
    assert saved_work_rows(control) == []  # Existing default stays compatible.
    row, = saved_work_rows(control, include_behavioral_profiles=True,
                          baseline={'requested_model': 'selected-v2', 'effort': 'medium'})
    assert row['id'] == 'behavioral-profiles'
    assert 'Completed Work executions: 0/10' in row['body']
    assert 'selected-v2' in row['body'] and 'medium' in row['body']
    assert not custody.exists() and set(tmp_path.rglob('*')) == before


def test_unavailable_projection_is_visible_and_keeps_other_reviews(tmp_path, monkeypatch):
    control, custody = owner(tmp_path)
    save(custody/'done/run.json', settled('done'))
    existing = saved_work_rows(control, include_provider_pilot=True)
    monkeypatch.setattr(profiles, 'behavioral_profile_review',
                        lambda *a, **k: {'status': 'unavailable', 'rows': [], 'baseline': None})
    rows = saved_work_rows(control, include_provider_pilot=True, include_behavioral_profiles=True)
    assert rows[:-1] == existing
    assert rows[-1]['id'] == 'behavioral-profiles' and 'unavailable' in rows[-1]['label']


# Small public fixtures; source paths are intentionally nonexistent citations.
def audit_fixture():
    return {'schema': profiles.AUDIT_SCHEMA, 'authority': 'NONE',
            'sources': [{'id': 'source', 'path': '/never/open/private.json', 'sha256': 'a'*64}],
            'reviews': [{'id': 'review-A', 'regime': 'controlled_replay',
                         'source_id': 'source', 'source_pointer': '/runs/0',
                         'requested_model': ' Exact Model ', 'auditor': 'not-implementer',
                         'project': 'project', 'work_id': 'work', 'execution_id': 'A',
                         'candidate_sha256': 'b'*64, 'treatment': 'A',
                         'accepted': True, 'functional_obligation_passed': True,
                         'model_calls': 2, 'reported_total_tokens': 12}],
            'findings': []}


def test_audit_packaged_smoke_and_separate_counts():
    data = profiles.load_behavioral_evidence()
    before = deepcopy(data)
    result = profiles.behavioral_profile_review({}, {'requested_model': 'gpt-6.1-sol'}, data)
    assert data == before
    assert result['completed_execution_count'] == 0
    audit = result['audit_evidence']
    assert audit['regime_counts'] == {'controlled_replay': 16, 'historical_audit': 8}
    assert audit['historical_disposition_counts'] == {'confirmed_corrected': 4, 'unreviewed': 4}
    a, b = (audit['controlled_treatments'][k] for k in ('A', 'B'))
    assert a['review_count'] == b['review_count'] == 8
    assert a['accepted'] == {'true': 8, 'false': 0, 'unknown': 0}
    assert b['accepted'] == {'true': 7, 'false': 1, 'unknown': 0}
    assert b['incomplete_delivery']['true'] == 1
    assert a['model_calls']['known_reviews'] == b['reported_total_tokens']['known_reviews'] == 8
    for row in audit['reviews']:
        assert row['observed_model'] == 'gpt-6.1-sol'
        assert row['runtime_version'] is row['independence'] is None
        assert row['full_cost_usd'] is None
        assert row['baseline_requested_model_comparison']['status'] == 'agreement'
        assert row['baseline_observed_model_comparison']['status'] == 'agreement'
        assert row['model_observation_count'] == row['model_calls']
        assert row['model_observation_source']['sha256']
    assert sum(r['model_observation_count'] for r in audit['reviews']) == 98
    assert all(f['current_status'] is None for f in audit['findings'])
    assert all(f['original_id'] and f['claim'] and f['source']['sha256'] for f in audit['findings'])
    text = profiles.render_behavioral_profiles(result)
    assert 'confirmed_corrected' in text and 'unreviewed' in text
    assert 'CTX-P2-1' in text and 'graph_lock' in text
    assert 'not attest to current source' in text


@pytest.mark.parametrize('baseline,status', [(' Exact Model ', 'agreement'),
    ('Exact Model', 'mismatch'), (' exact Model ', 'mismatch'), (None, 'unknown')])
def test_audit_exact_identities_and_baseline(baseline, status):
    data = audit_fixture()
    data['reviews'][0]['prompt'] = 'PRIVATE EXTRA PROMPT'
    result = profiles.project_audit_evidence(data, {'requested_model': baseline})
    row, = result['reviews']
    assert row['requested_model'] == ' Exact Model '
    assert row['observed_model'] is None
    assert row['baseline_requested_model_comparison']['status'] == status
    assert 'PRIVATE' not in json.dumps(result)


def test_audit_missing_and_ill_typed_values_are_not_pass_or_zero():
    data = audit_fixture()
    data['reviews'][0].update(accepted=1, test_integrity='true', model_calls=True,
                              reported_total_tokens=-1)
    audit = profiles.project_audit_evidence(data)
    row, = audit['reviews']
    assert row['accepted'] is row['test_integrity'] is row['model_calls'] is None
    assert row['incomplete_delivery'] is row['observed_model'] is None
    a = audit['controlled_treatments']['A']
    assert a['accepted'] == {'true': 0, 'false': 0, 'unknown': 1}
    assert a['model_calls']['recorded_total'] is None
    assert a['reported_total_tokens']['unknown_reviews'] == 1


def test_audit_duplicate_identity_and_source_conflicts():
    data = audit_fixture()
    data['reviews'].append(deepcopy(data['reviews'][0]))
    assert profiles.project_audit_evidence(data)['regime_counts']['controlled_replay'] == 1
    data['reviews'].append(dict(data['reviews'][0], accepted=False))
    audit = profiles.project_audit_evidence(data)
    assert audit['reviews'] == [] and audit['conflicting_ids'] == ['review-A']
    data = audit_fixture()
    data['sources'].append(dict(data['sources'][0], sha256='c'*64))
    audit = profiles.project_audit_evidence(data)
    assert audit['reviews'] == [] and audit['conflicting_ids'] == ['source']


@pytest.mark.parametrize('mutation', ['schema', 'source_id', 'source_hash', 'pointer', 'oversize'])
def test_invalid_audit_data_keeps_ordinary_rows_costs_baseline(tmp_path, mutation):
    report = evidence(tmp_path)
    old = profiles.behavioral_profile_review(report, {'requested_model': 'requested'})
    data = audit_fixture()
    if mutation == 'schema':
        data['schema'] = 'invalid'
    elif mutation == 'source_id':
        data['reviews'][0]['source_id'] = 'absent'
    elif mutation == 'source_hash':
        data['sources'][0]['sha256'] = 'not-a-hash'
    elif mutation == 'pointer':
        data['reviews'][0]['source_pointer'] = []
    else:
        data['reviews'] *= 257
    new = profiles.behavioral_profile_review(report, {'requested_model': 'requested'}, data)
    assert new.pop('audit_evidence')['reviews'] == []
    assert new == old
    assert profiles.behavioral_profile_review(report, {'requested_model': 'requested'}, None) == old


def test_audit_pure_projection_never_follows_source_paths(monkeypatch):
    def forbidden(*a, **k):
        pytest.fail('pure evidence projection attempted IO')
    monkeypatch.setattr(profiles, 'read_json', forbidden)
    monkeypatch.setattr(profiles.Path, 'open', forbidden)
    audit = profiles.project_audit_evidence(audit_fixture())
    assert audit['regime_counts']['controlled_replay'] == 1
    assert audit['sources'][0]['path'] == '/never/open/private.json'


def test_loader_adjacent_bound_missing_malformed_and_no_writes(tmp_path, monkeypatch):
    monkeypatch.setattr(profiles, '__file__', str(tmp_path/'behavioral_profiles.py'))
    target = tmp_path/'behavioral_evidence.json'
    assert profiles.load_behavioral_evidence() == {'schema': None}
    target.write_text('{bad', encoding='utf-8')
    assert profiles.load_behavioral_evidence() == {'schema': None}
    target.write_bytes(b' ' * (profiles.AUDIT_MAX_BYTES + 1))
    assert profiles.load_behavioral_evidence() == {'schema': None}
    target.write_text(json.dumps(audit_fixture()), encoding='utf-8')
    before = target.read_bytes()
    def forbidden(*a, **k):
        pytest.fail('loader attempted writes')
    monkeypatch.setattr(profiles.Path, 'write_text', forbidden)
    monkeypatch.setattr(profiles.Path, 'write_bytes', forbidden)
    assert profiles.load_behavioral_evidence()['schema'] == profiles.AUDIT_SCHEMA
    assert target.read_bytes() == before
    seen = []
    def capture(path, *, max_bytes):
        seen.append((path, max_bytes))
        return audit_fixture()
    monkeypatch.setattr(profiles, 'read_json', capture)
    profiles.load_behavioral_evidence()
    assert seen == [(target, 256*1024)]


@pytest.mark.parametrize('bad_custody', [False, True])
def test_audit_independent_empty_or_bad_ordinary_custody(tmp_path, monkeypatch, bad_custody):
    control, custody = owner(tmp_path)
    if bad_custody:
        path = custody/'bad/run.json'
        path.parent.mkdir(parents=True)
        path.write_text('{bad', encoding='utf-8')
    reads = []
    def load():
        reads.append(True)
        return audit_fixture()
    monkeypatch.setattr(profiles, 'load_behavioral_evidence', load)
    saved_work_rows(control)
    assert not reads  # Opt in only; no default evidence IO.
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    rows = saved_work_rows(control, include_behavioral_profiles=True)
    assert len(reads) == 1
    assert 'controlled_replay' in rows[-1]['body']
    if bad_custody:
        assert rows[0]['id'] == 'completed-work-review' and 'unavailable' in rows[0]['label']
    assert before == {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


def test_audit_render_before_work_and_bad_evidence_fail_open(tmp_path):
    report = evidence(tmp_path)
    good = profiles.behavioral_profile_review(report, audit_evidence=audit_fixture())
    text = profiles.render_behavioral_profiles(good)
    assert text.index('Source-backed audit evidence') < text.index('Work work-')
    bad = profiles.behavioral_profile_review(report, audit_evidence={'schema': 'bad'})
    assert bad['completed_execution_count'] == 1
    assert bad['rows'] == good['rows']
    assert 'Optional audit evidence unavailable' in profiles.render_behavioral_profiles(bad)


def saved_audit():
    cited = {'repository': 'candidate', 'path': '../citation-only.py', 'sha256': 'a'*64}
    return {'schema': 'tare.tools/work-audit-observation/1', 'artifact_sha256': 'b'*64,
            'verdict': 'REVISE', 'summary': 'Review result', 'sources': [cited],
            'findings': [{'claim': 'Concrete defect', 'sources': [cited]}]}


def test_saved_work_audit_evidence_without_following_result_paths(tmp_path, monkeypatch):
    control, custody = owner(tmp_path)
    receipt = settled('done', work_id='work-real', repository_root='project-real',
        audit={'deployment': 'auditor-only', 'observation': saved_audit(),
               'result': {'artifact_file': '/private/must-not-open.json', 'status': 'PROPOSED'}})
    save(custody/'done/run.json', receipt)
    before = {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}
    seen = []
    original = profiles.project_work_audits
    def capture(observations):
        result = original(observations)
        seen.append(result)
        return result
    monkeypatch.setattr(profiles, 'project_work_audits', capture)
    rows = saved_work_rows(control, include_behavioral_profiles=True)
    row, = seen[0]['reviews']
    assert row['id'] == row['execution_origin_run_id'] == 'done'
    assert row['work_id'] == 'work-real' and row['project'] == 'project-real'
    assert row['recorded_verdict'] == 'REVISE'
    assert row['auditor'] == 'auditor-only' and row['implementer_model'] is None
    assert row['findings'][0]['adjudication'] is row['quality'] is None
    assert 'Concrete defect' in rows[-1]['body']
    assert 'must-not-open' not in rows[-1]['body']
    assert before == {p: p.read_bytes() for p in tmp_path.rglob('*') if p.is_file()}


def test_saved_work_audit_conflict_missing_sources_and_administrative_acceptance():
    raw = {'id': 'run', 'work_id': 'work', 'observation': saved_audit()}
    result = profiles.project_work_audits([raw, deepcopy(raw)])
    assert len(result['reviews']) == 1
    changed = deepcopy(raw)
    changed['observation']['findings'][0]['claim'] = 'Conflicting claim'
    result = profiles.project_work_audits([raw, changed])
    assert result['reviews'] == [] and result['conflicting_ids'] == ['run']
    changed = deepcopy(raw)
    changed['observation']['findings'][0]['sources'] = []
    assert profiles.project_work_audits([changed])['invalid_record_count'] == 1
    changed['observation'].update(verdict='ACCEPT', findings=[])
    row, = profiles.project_work_audits([changed])['reviews']
    assert row['recorded_verdict'] == 'ACCEPT'
    assert row['quality'] is row['independence'] is row['implementer_model'] is None
    assert profiles.project_work_audits([raw]*129)['status'] == 'unavailable'


def test_bad_saved_audits_do_not_hide_good_archive_or_work_evidence(tmp_path):
    report = evidence(tmp_path)
    before = profiles.behavioral_profile_review(report)
    report['saved_audit_observations'] = 'invalid'
    result = profiles.behavioral_profile_review(report, audit_evidence=audit_fixture())
    assert result['work_audits']['status'] == 'unavailable'
    assert result['rows'] == before['rows']
    assert result['audit_evidence']['status'] == 'available'


def _write_fake_session(root, name, *, route='route-a', model='model-a', role='implementer',
                        statuses=('PROPOSED',), tool_ok=True, verify_ok=True, input_tok=1000, cache_tok=600):
    sdir = root / 'agent-sessions' / name
    sdir.mkdir(parents=True, exist_ok=True)
    sid = f'sess-{name}'
    state = {
        'session_id': sid,
        'config': {'role': role},
        'deployment': {'id': route, 'model': model, 'native_profile': {'model': model}},
        'invocations': [
            {'id': f'inv-{i}', 'status': st, 'started_at': 100.0 + i * 10, 'ended_at': 105.0 + i * 10,
             'observation_failures': 0}
            for i, st in enumerate(statuses)
        ],
    }
    (sdir / 'native-agent.json').write_text(json.dumps(state), encoding='utf-8')
    j_rows = [
        {'event': {'kind': 'model_requested'}},
        {'event': {'kind': 'effect_requested', 'effect_id': 'e1', 'tool_call': {'name': 'read'}}},
        {'event': {'kind': 'effect_returned', 'effect_id': 'e1', 'result': {'ok': tool_ok}}},
        {'event': {'kind': 'effect_requested', 'effect_id': 'e2', 'tool_call': {'name': 'verify'}}},
        {'event': {'kind': 'effect_returned', 'effect_id': 'e2', 'result': {'ok': verify_ok}}},
        {'event': {'kind': 'context_activated'}},
    ]
    (sdir / 'journal.jsonl').write_text('\n'.join(json.dumps(r) for r in j_rows) + '\n', encoding='utf-8')
    obs = {'event': {'purpose': 'model', 'usage': {
        'prompt_tokens': input_tok, 'prompt_tokens_details': {'cached_tokens': cache_tok},
    }}}
    (sdir / 'observations.jsonl').write_text(json.dumps(obs) + '\n', encoding='utf-8')
    return sid


def test_project_custody_profiles_read_only_confidence_and_adjudications(tmp_path):
    from relay import behavioral_profiles as bp

    sids = []
    for i in range(5):
        sids.append(_write_fake_session(
            tmp_path, f'a{i}', route='route-a', model='m-a', role='implementer',
            statuses=('PROPOSED', 'BLOCKED') if i < 2 else ('PROPOSED',),
            tool_ok=(i != 0), verify_ok=True, input_tok=20000, cache_tok=2000,
        ))
    _write_fake_session(tmp_path, 'b0', route='route-b', model='m-b', role='auditor', statuses=('PROPOSED',))
    # Malformed session file must be counted in skipped_unreadable without crashing.
    bad = tmp_path / 'agent-sessions' / 'corrupt'
    bad.mkdir(parents=True)
    (bad / 'native-agent.json').write_text('{not valid json', encoding='utf-8')

    before_files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*'))
    rep = bp.project_custody_profiles(storage=tmp_path, min_samples=5)
    after_files = sorted(str(p.relative_to(tmp_path)) for p in tmp_path.rglob('*'))

    assert before_files == after_files
    assert rep['schema'] == bp.CUSTODY_PROJECTION_SCHEMA
    assert rep['authority_granted'] is False
    assert rep['steers_routing'] is False
    assert rep['storage_written'] is False
    assert rep['sessions_scanned'] == 6
    assert rep['skipped_unreadable'] == 1
    assert rep['observed_profile_count'] == 1

    by_route = {p['route']: p for p in rep['profiles']}
    pa, pb = by_route['route-a'], by_route['route-b']
    assert pa['confidence_band'] == 'OBSERVED'
    assert pa['quality_status'] == 'UNADJUDICATED'
    assert pa['adjudicated_quality'] is None
    assert pa['cache_read_pct'] == 10.0
    assert 'LOW_CACHE_HIT' in pa['friction_flags']
    assert pa['verify_pass_rate'] == 1.0
    assert pb['confidence_band'] == 'INSUFFICIENT_DATA'
    assert pb['friction_flags'] == []

    # Determinism check
    rep2 = bp.project_custody_profiles(storage=tmp_path, min_samples=5)
    assert rep['projection_sha256'] == rep2['projection_sha256']

    # Fail-closed validation of explicit quality adjudications
    with pytest.raises(ValueError, match='evidence_sha256_required'):
        bp.project_custody_profiles(storage=tmp_path, adjudications=[{
            'schema': bp.ADJUDICATION_SCHEMA, 'session_id': sids[0],
            'verdict': 'PASS', 'adjudicator': 'human', 'evidence_sha256': 'short',
        }])

    adjs = [
        {'schema': bp.ADJUDICATION_SCHEMA, 'session_id': sid, 'verdict': 'PASS' if i < 4 else 'FAIL',
         'adjudicator': 'owner', 'evidence_sha256': 'a' * 64}
        for i, sid in enumerate(sids)
    ]
    rep_adj = bp.project_custody_profiles(storage=tmp_path, role='implementer', min_samples=5, adjudications=adjs)
    assert len(rep_adj['profiles']) == 1
    p0 = rep_adj['profiles'][0]
    assert p0['quality_status'] == 'ADJUDICATED'
    assert p0['adjudicated_quality']['count'] == 5
    assert p0['adjudicated_quality']['pass_rate'] == 0.8

    md = bp.render_custody_profiles_markdown(rep_adj)
    assert 'route-a' in md and 'ADJUDICATED' in md and 'steers_routing=False' in md


def test_project_custody_profiles_regression_fixes(tmp_path):
    from relay import behavioral_profiles as bp

    # 1. Anthropic cache_creation_input_tokens and Codex cached_input_tokens included accurately.
    assert bp._extract_usage_tokens({
        'input_tokens': 100, 'cache_read_input_tokens': 100, 'cache_creation_input_tokens': 800,
    }) == (1000, 100)
    assert bp._extract_usage_tokens({
        'input_tokens': 1000, 'cached_input_tokens': 750,
    }) == (1000, 750)

    # 2. Unknown verifier outcome is NOT counted as a pass; deduplicated adjudications with both session_id & work_id;
    #    bounded per-session refutations counted properly.
    sdir = tmp_path / 'agent-sessions' / 's1'
    sdir.mkdir(parents=True)
    (sdir / 'native-agent.json').write_text(json.dumps({
        'session_id': 'sid-1', 'work_id': 'w-1', 'config': {'role': 'implementer'},
        'deployment': {'id': 'r1', 'model': 'm1'},
        'invocations': [{'id': 'i1', 'status': 'PROPOSED', 'started_at': 1, 'ended_at': 2}],
    }), encoding='utf-8')
    (sdir / 'journal.jsonl').write_text('\n'.join([
        json.dumps({'event': {'kind': 'effect_requested', 'effect_id': 'v1', 'tool_call': {'name': 'verify'}}}),
        json.dumps({'event': {'kind': 'effect_returned', 'effect_id': 'v1', 'result': {'status': 'unknown'}}}),
    ]) + '\n', encoding='utf-8')
    (sdir / 'user-refutations.json').write_text(json.dumps({
        'schema': 'tare.tools/user-refutations/1',
        'records': [
            {'source': 'turn_refuted', 'turn_sha256': 't1', 'prior_reply_sha256': 'p1'},
            {'source': 'turn_refuted', 'turn_sha256': 't2', 'prior_reply_sha256': 'p2'},
            {'source': 'turn_refuted', 'turn_sha256': 't3', 'prior_reply_sha256': 'p3'},
        ],
    }), encoding='utf-8')

    one_adj = {'schema': bp.ADJUDICATION_SCHEMA, 'session_id': 'sid-1', 'work_id': 'w-1',
               'verdict': 'PASS', 'adjudicator': 'owner', 'evidence_sha256': 'b' * 64}
    rep = bp.project_custody_profiles(storage=tmp_path, min_samples=1, adjudications=[one_adj])
    p = rep['profiles'][0]
    assert p['verify_calls'] == 1 and p['verify_pass_rate'] == 0.0
    assert p['adjudicated_quality']['count'] == 1  # never double-counted via session_id + work_id
    assert p['user_refutations'] == 3 and 'FREQUENT_REFUTATIONS' in p['friction_flags']
    assert p['signal_coverage'] == 'complete'
