"""Step 4 of mixed-type routing: automatic unit splitting only when no single route covers every task
without falling short, or when a critical task's best route differs from the rest's base route."""
from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from relay import conversation_permissions, conversation_tasks as tasks, execution_scope, mixed_plan, model_signals as signals, native_catalog, turn_engine, work_units
from test_conversation_tasks import host, intake  # noqa: F401
from test_expiring_allowance import API_KEY, CHEAP, MUSE, OPENROUTER
from test_task_types import KIND, ONE
from test_unit_effort import full
from test_unit_kind import PLAN

TYPES = [{**KIND, 'id': i, 'sources': [ONE]} for i in ('coding', 'math', 'legal')]
Q, DEEP, FABLE = 'q', 'deepseek/v4', 'fable-5-2'
GENERAL = {Q: 'cheap', DEEP: 'middling', FABLE: 'middling'}


def _make_task(key: str, path: str, *, needs: str | None = None, kind: str | None = None,
               critical: bool = False, depends_on: list[str] | None = None,
               test_paths: list[str] | None = None, verifiers: list[str] | None = None) -> dict:
    row = {
        'key': key,
        'title': f'Task {key}',
        'summary': f'Update {path}',
        'cluster': 'c',
        'priority': 'P2',
        'target_paths': [path],
        'criteria': [f'{path} works'],
        'depends_on': list(depends_on or []),
    }
    if needs:
        row['needs'] = needs
    if kind:
        row['kind'] = kind
    if critical:
        row['critical'] = True
    if test_paths:
        row['test_paths'] = list(test_paths)
    if verifiers:
        row['verifiers'] = list(verifiers)
    return row


@pytest.fixture
def split_world(monkeypatch):
    """Configure deterministic offline boards and eligible routes ('cheap', 'openrouter-deepseek', 'api')."""
    monkeypatch.setattr(signals, 'TYPES', TYPES)
    found = {d['id']: full(d) for d in (CHEAP, OPENROUTER, API_KEY, MUSE)}
    monkeypatch.setattr(native_catalog, 'select', lambda name: copy.deepcopy(found[name]))
    monkeypatch.setattr(turn_engine, 'policy', lambda: {'implementer': [['cheap'], ['openrouter-deepseek'], ['api']]})
    monkeypatch.setattr(turn_engine, 'local_gpu_busy', lambda deployment: None)
    monkeypatch.setattr(turn_engine, 'avoid_local_gpu', lambda: False)
    monkeypatch.setattr(turn_engine, 'available', lambda name, probe=True: (copy.deepcopy(found[name]), None))
    monkeypatch.setattr(execution_scope, 'refusal', lambda role, dep, name: None)
    for key in ('OPENROUTER_API_KEY', 'ANTHROPIC_API_KEY'):
        monkeypatch.setenv(key, 'fixture')
    model = lambda d: d['native_profile']['model']

    def make(board: dict, general: dict | None = None):
        gen = general or GENERAL
        monkeypatch.setattr(signals, 'klass', lambda d: {'class': gen[model(d)]})
        monkeypatch.setattr(signals, 'boards', lambda: {'k': 1})

        def placed(deployment, kind, kept):
            if kept and (model(deployment), kind['id']) in board:
                cls, score, effort = board[model(deployment), kind['id']]
                return {'class': cls, 'general': False, 'source': ONE['name'], 'score': score, 'effort': effort}
            return {'class': gen[model(deployment)], 'general': True}

        monkeypatch.setattr(signals, 'type_class', placed)
        return [(name, copy.deepcopy(found[name])) for name in ('cheap', 'openrouter-deepseek', 'api')]

    return make


def test_single_route_covers_all_non_critical_tasks_keeps_one_unit(split_world):
    # api is middling at both coding and math -> Rule 2 keeps one single unit.
    cands = split_world({
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('middling', .6, None), (FABLE, 'math'): ('middling', .6, None),
    })
    plan_tasks = [
        _make_task('t1', 'a.py', needs='middling', kind='coding'),
        _make_task('t2', 'b.py', needs='middling', kind='math'),
    ]
    res = mixed_plan.plan_units(plan_tasks, task_id='d1', repository='r', base_criteria=['all green'], candidates=cands)
    assert res['split'] is False
    assert res['reason'] == 'single_route_covers_all:api'
    assert res['units'] == []


def test_uncovered_non_critical_task_splits_only_uncovered_specialist(split_world):
    # deepseek: frontier coding, cheap math; api: cheap coding, frontier math.
    # Neither covers both frontier coding AND frontier math -> Rule 3 splits uncovered math into its own specialist unit!
    cands = split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .2, None), (FABLE, 'math'): ('frontier', .9, None),
    })
    plan_tasks = [
        _make_task('t1', 'code_a.py', needs='frontier', kind='coding'),
        _make_task('t2', 'code_b.py', needs='middling', kind='coding'),
        _make_task('t3', 'solver.py', needs='frontier', kind='math'),
    ]
    res = mixed_plan.plan_units(plan_tasks, task_id='d1', repository='r', base_criteria=['integration ok'], candidates=cands)
    assert res['split'] is True
    assert res['reason'] == 'uncovered_task_type'
    assert len(res['units']) == 2
    u1, u2 = res['units']
    assert u1['target_paths'] == ['code_a.py', 'code_b.py']
    assert u1['kind'] == 'coding'
    assert u2['target_paths'] == ['solver.py']
    assert u2['kind'] == 'math'
    assert u2['depends_on'] == [u1['key']]
    # Final unit carries the integration criteria.
    assert 'integration ok' in u2['criteria']
    assert res['split_summary'][1]['integration_final'] is True
    # Confirm actual route selection for each split unit picks the right specialist!
    with execution_scope.activated(execution_scope.Scope()):
        r1 = [n for n, _ in work_units.routes(full(MUSE), needs=u1['needs'], work_type=u1['kind'], parts=u1.get('parts'))]
        r2 = [n for n, _ in work_units.routes(full(MUSE), needs=u2['needs'], work_type=u2['kind'], parts=u2.get('parts'))]
    assert r1[0] == 'openrouter-deepseek'
    assert r2[0] == 'api'


def test_uncovered_task_with_no_better_route_never_splits_pointlessly(split_world):
    # Every model is cheap on math; splitting cannot reduce math shortfall.
    cands = split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .2, None), (FABLE, 'math'): ('cheap', .2, None),
    })
    plan_tasks = [
        _make_task('t1', 'code.py', needs='frontier', kind='coding'),
        _make_task('t2', 'math.py', needs='frontier', kind='math'),
    ]
    res = mixed_plan.plan_units(plan_tasks, task_id='d1', repository='r', base_criteria=['ok'], candidates=cands)
    assert res['split'] is False


def test_critical_task_splits_out_when_rest_runs_on_cheaper_or_other_route(split_world):
    # Cheap covers ordinary coding boilerplate; api is best for critical math -> Rule 4 splits critical task alone!
    cands = split_world({
        (Q, 'coding'): ('cheap', .2, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('middling', .5, None),
        (FABLE, 'coding'): ('frontier', .7, None), (FABLE, 'math'): ('frontier', .95, None),
    })
    plan_tasks = [
        _make_task('t1', 'ui.py', needs='cheap', kind='coding'),
        _make_task('t2', 'ledger.py', needs='frontier', kind='math', critical=True),
    ]
    res = mixed_plan.plan_units(plan_tasks, task_id='d1', repository='r', base_criteria=['all ok'], candidates=cands)
    assert res['split'] is True
    assert res['reason'] == 'critical_specialist'
    assert len(res['units']) == 2
    u1, u2 = res['units']
    assert u1['target_paths'] == ['ui.py'] and not u1.get('critical')
    assert u2['target_paths'] == ['ledger.py'] and u2.get('critical') is True and u2['kind'] == 'math'
    assert res['split_summary'][0]['expected_route'] == 'cheap'
    assert res['split_summary'][1]['expected_route'] == 'api'


def test_critical_task_stays_single_unit_when_rests_model_is_already_best(split_world):
    # Rest needs frontier math (only api covers it) AND critical math is also best on api -> Rule 4 exception: 1 unit!
    cands = split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('middling', .5, None), (DEEP, 'math'): ('middling', .5, None),
        (FABLE, 'coding'): ('frontier', .8, None), (FABLE, 'math'): ('frontier', .95, None),
    })
    plan_tasks = [
        _make_task('t1', 'calc.py', needs='frontier', kind='math'),
        _make_task('t2', 'audit.py', kind='math', critical=True),
    ]
    res = mixed_plan.plan_units(plan_tasks, task_id='d1', repository='r', base_criteria=['ok'], candidates=cands)
    assert res['split'] is False
    assert res['reason'] == 'single_route_covers_all:api'


def test_overlapping_paths_cyclic_deps_and_pins_fail_closed_to_single_unit(split_world, monkeypatch):
    cands = split_world({
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .1, None), (FABLE, 'math'): ('frontier', .9, None),
    })
    # 1. Overlapping target path -> kept together (1 unit).
    overlap_tasks = [
        _make_task('t1', 'shared.py', needs='frontier', kind='coding'),
        _make_task('t2', 'shared.py', needs='frontier', kind='math'),
    ]
    assert mixed_plan.plan_units(overlap_tasks, task_id='d1', repository='r', base_criteria=['ok'], candidates=cands)['split'] is False

    # 2. Cyclic dependency between coding and math buckets -> condensed to 1 unit.
    cyc_tasks = [
        _make_task('t1', 'a.py', needs='frontier', kind='coding', depends_on=['t2']),
        _make_task('t2', 'b.py', needs='frontier', kind='math', depends_on=['t3']),
        _make_task('t3', 'c.py', needs='frontier', kind='coding'),
    ]
    assert mixed_plan.plan_units(cyc_tasks, task_id='d1', repository='r', base_criteria=['ok'], candidates=cands)['split'] is False

    # 3. Coordinator-chosen route or implementer pin -> never splits.
    disjoint = [
        _make_task('t1', 'a.py', needs='frontier', kind='coding'),
        _make_task('t2', 'b.py', needs='frontier', kind='math'),
    ]
    assert mixed_plan.plan_units(disjoint, task_id='d1', repository='r', base_criteria=['ok'], chosen='api', candidates=cands)['split'] is False
    monkeypatch.setattr(execution_scope.Scope, 'pin', lambda self, role: 'api')
    with execution_scope.activated(execution_scope.Scope()):
        assert mixed_plan.plan_units(disjoint, task_id='d1', repository='r', base_criteria=['ok'])['split'] is False


def test_plan_text_displays_automatic_split_and_task_plan_executes_and_resumes_splits(host, split_world, monkeypatch):
    from compute_plane.native_journal import save_json
    from test_conversation_tasks import effect

    tools, execution, repo, _ = host
    (repo / 'code.py').write_text('x = 1\n', encoding='utf-8')
    (repo / 'math_mod.py').write_text('y = 2\n', encoding='utf-8')
    (repo / 'tests').mkdir(exist_ok=True)
    (repo / 'tests' / 'test_code.py').write_text('def test_c(): assert True\n', encoding='utf-8')
    (repo / 'tests' / 'test_math.py').write_text('def test_m(): assert True\n', encoding='utf-8')
    intake(host)

    split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .1, None), (FABLE, 'math'): ('frontier', .95, None),
    })

    artifact = tools.root / 'planning' / 'p' / 'session' / 'artifact.json'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    save_json(artifact, {'payload': dict(
        PLAN,
        criteria=['both modules pass integration'],
        tasks=[
            _make_task('t1', 'code.py', needs='frontier', kind='coding', test_paths=['tests/test_code.py']),
            _make_task('t2', 'math_mod.py', needs='frontier', kind='math', critical=True, test_paths=['tests/test_math.py']),
        ],
    )})
    value = tasks.load(tools.root)
    task = tasks.current(value)
    with execution_scope.activated(execution_scope.Scope()):
        tasks.task_plan(tools.root, tools.state['config'], task, {'artifact': str(artifact)})
    tasks.save(tools.root, value)

    assert len(task['plan']['units']) == 2
    assert len(task['plan']['split_summary']) == 2

    # Consent dialog preview renders the automatic split clearly.
    req = {
        'artifact': str(artifact),
        'plan': task['plan']['sha256'],
        'split_summary': task['plan']['split_summary'],
    }
    text = conversation_permissions.plan_text(tools.root, req)
    assert 'Automatic split (2 sequential units' in text
    assert 'critical specialist' in text
    assert 'final integration check' in text

    # End-to-end execution via stubbed run_unit: unit 1 applies, unit 2 fails once, then retry skips unit 1
    # and runs ONLY unit 2 with the full combined integration test_paths!
    calls: list[dict] = []
    fail_second_once = {'armed': True}

    def fake_run_unit(custody, state, args, stop, **kwargs):
        ledger = json.loads((Path(custody) / 'work.json').read_text(encoding='utf-8'))
        ukey = args['unit']
        unit_spec = next(u for u in ledger['plan']['units'] if u['key'] == ukey)
        calls.append({'key': ukey, 'kind': unit_spec.get('kind'), 'critical': unit_spec.get('critical'),
                      'test_paths': list(unit_spec.get('test_paths') or ())})
        if ukey.endswith('-u2') and fail_second_once['armed']:
            fail_second_once['armed'] = False
            return {'verdict': 'NOT_VERIFIED', 'applied': False, 'route': 'api', 'reason': 'test_failed',
                    'files': unit_spec['target_paths'], 'checks_after': 'FAILED'}
        return {'verdict': 'VERIFIED', 'applied': True,
                'route': 'openrouter-deepseek' if ukey.endswith('-u1') else 'api',
                'files': unit_spec['target_paths'], 'checks_after': 'PASSED'}

    monkeypatch.setattr(work_units, 'run_unit', fake_run_unit)
    monkeypatch.setattr(conversation_permissions, 'authorize', lambda root, state, t, eid, ctrl, d: state['config'])

    # Turn 1: unit 1 applies, unit 2 fails -> PENDING with unit 1 recorded as applied.
    with execution_scope.activated(execution_scope.Scope()):
        res1 = tools.execute(effect('implement', {}, key='eff-1'), execution)
    assert res1.status == 'succeeded', res1.output_json
    out1 = json.loads(res1.output_json)
    assert out1['applied'] is False
    assert len(out1['split_units']) == 2
    assert out1['split_units'][0]['applied'] is True and out1['split_units'][0]['route'] == 'openrouter-deepseek'
    assert out1['split_units'][1]['applied'] is False and out1['split_units'][1]['route'] == 'api'
    assert [c['key'] for c in calls] == [task['plan']['units'][0]['key'], task['plan']['units'][1]['key']]
    # Final unit received combined integration test paths!
    assert set(calls[1]['test_paths']) == {'tests/test_code.py', 'tests/test_math.py'}

    # Turn 2: fresh retry skips already-applied unit 1 and runs ONLY unit 2 -> DELIVERED!
    tools.invocation_id = 'inv-2'
    value2 = tasks.load(tools.root)
    value2['turn'] = {'invocation': 'inv-2', 'intent': 'deliver', 'relation': 'correct'}
    tasks.save(tools.root, value2)
    with execution_scope.activated(execution_scope.Scope()):
        res2 = tools.execute(effect('implement', {}, key='eff-2'), execution)
    assert res2.status == 'succeeded', res2.output_json
    out2 = json.loads(res2.output_json)
    assert out2['applied'] is True
    assert len(calls) == 3  # unit 1 was NOT re-run!
    assert calls[2]['key'] == task['plan']['units'][1]['key']
    assert all(u['applied'] for u in out2['split_units'])
    assert tasks.current(tasks.load(tools.root))['stage'] == 'DELIVERED'


def test_split_preserves_retained_candidate_on_preflight_refusal_and_recovers_interrupted_receipt(host, split_world, monkeypatch):
    """Regressions from Codex review: (1) a split retry returning no candidate preserves the prior retained
    candidate, (2) preflight retry_decision/check_failures use the active split unit key matching post-failure
    registration, and (3) recover_unapplied_delivery recovers interrupted split receipts."""
    import hashlib
    from compute_plane.native_journal import save_json
    from test_conversation_tasks import effect

    tools, execution, repo, _ = host
    (repo / 'code.py').write_text('x = 1\n', encoding='utf-8')
    (repo / 'math_mod.py').write_text('y = 2\n', encoding='utf-8')
    intake(host)
    split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .1, None), (FABLE, 'math'): ('frontier', .95, None),
    })

    artifact = tools.root / 'planning' / 'p' / 'session' / 'artifact.json'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    save_json(artifact, {'payload': dict(
        PLAN,
        criteria=['both modules ok'],
        tasks=[
            _make_task('t1', 'code.py', needs='frontier', kind='coding'),
            _make_task('t2', 'math_mod.py', needs='frontier', kind='math', critical=True),
        ],
    )})
    value = tasks.load(tools.root)
    task = tasks.current(value)
    with execution_scope.activated(execution_scope.Scope()):
        tasks.task_plan(tools.root, tools.state['config'], task, {'artifact': str(artifact)})
    tasks.save(tools.root, value)

    u1, u2 = task['plan']['units']
    patch_file = tools.root / 'units' / f"{u2['key']}-r1" / 'candidate.patch'
    patch_file.parent.mkdir(parents=True, exist_ok=True)
    patch_bytes = b'--- a/math_mod.py\n+++ b/math_mod.py\n'
    patch_file.write_bytes(patch_bytes)
    patch_sha = hashlib.sha256(patch_bytes).hexdigest()
    basis = tasks.source_state(tools.state['config'], {'repo': ['math_mod.py']})
    cand_obj = {'patch': str(patch_file), 'sha256': patch_sha, 'targets': {'repo': ['math_mod.py']},
                'basis': basis, 'producer': {'id': 'api', 'model': FABLE, 'route': 'api'}}

    # 1. Recover an interrupted split receipt for u2 when stage was IMPLEMENTING.
    receipt_path = patch_file.parent / 'receipt.json'
    save_json(receipt_path, {
        'effect_id': 'eff-int',
        'started': '2026-12-04T20:00:00Z',
        'finished': '2026-12-04T20:00:10Z',
        'unit': {k: u2[k] for k in ('key', 'repository', 'target_paths', 'criteria', 'test_paths')},
        'result': {'verdict': 'NOT_VERIFIED', 'applied': False, 'route': 'api', 'candidate': cand_obj},
    })
    value = tasks.load(tools.root)
    t_cur = tasks.current(value)
    t_cur.update(stage='IMPLEMENTING', attempt_invocation='inv-int', attempt_effect='eff-int',
                 attempt_plan_sha256=t_cur['plan']['sha256'],
                 delivery={'applied': False, 'split_deliveries': [{'key': u1['key'], 'applied': True, 'route': 'openrouter-deepseek'}]})
    tasks.save(tools.root, value)
    st = {**tools.state, 'invocations': [{'id': 'inv-int', 'ended_at': 100.0}]}
    assert tasks.recover_unapplied_delivery(tools.root, st, value) is True
    rec_deliv = tasks.current(tasks.load(tools.root))['delivery']
    assert rec_deliv['active_split_unit'] == u2['key']
    assert rec_deliv['candidate']['sha256'] == patch_sha
    assert len(rec_deliv['split_deliveries']) == 1 and rec_deliv['split_deliveries'][0]['applied'] is True

    # 2. Retry on u2 that fails preflight without candidate preserves the prior retained candidate AND
    # checks retry consent against u2['key'] (not aggregate task['id']).
    checked_keys: list[str] = []
    monkeypatch.setattr(work_units, 'check_failures', lambda root, unit, **kw: checked_keys.append(unit['key']))
    monkeypatch.setattr(conversation_permissions, 'authorize', lambda root, state, t, eid, ctrl, d: state['config'])
    monkeypatch.setattr(work_units, 'run_unit', lambda *a, **kw: {
        'verdict': 'INCONCLUSIVE', 'applied': False, 'route': 'api', 'reason': 'no_independent_auditor',
    })
    tools.invocation_id = 'inv-retry'
    v_retry = tasks.load(tools.root)
    v_retry['turn'] = {'invocation': 'inv-retry', 'intent': 'deliver', 'relation': 'correct'}
    tasks.save(tools.root, v_retry)
    with execution_scope.activated(execution_scope.Scope()):
        res = tools.execute(effect('implement', {}, key='eff-retry'), execution)
    assert res.status == 'succeeded', res.output_json
    assert checked_keys[0] == u2['key']
    kept_deliv = tasks.current(tasks.load(tools.root))['delivery']
    assert kept_deliv['candidate']['sha256'] == patch_sha
    assert kept_deliv['active_split_unit'] == u2['key']


def test_split_retry_with_pinned_or_chosen_route_keeps_split_and_skips_applied_part1(host, split_world, monkeypatch):
    """External-agent regression (#406): once part 1 of a split plan has already been applied and part 2
    fails, fixing a route on retry (either via `implement(route=...)` or an `execution_scope` implementer pin)
    must keep the locked split partition and run ONLY part 2 — never collapse back to the aggregate plan and
    re-run already-applied part 1."""
    from compute_plane.native_journal import save_json
    from test_conversation_tasks import effect

    tools, execution, repo, _ = host
    (repo / 'code.py').write_text('x = 1\n', encoding='utf-8')
    (repo / 'math_mod.py').write_text('y = 2\n', encoding='utf-8')
    (repo / 'tests').mkdir(exist_ok=True)
    (repo / 'tests' / 'test_code.py').write_text('def test_c(): assert True\n', encoding='utf-8')
    (repo / 'tests' / 'test_math.py').write_text('def test_m(): assert True\n', encoding='utf-8')
    intake(host)

    split_world({
        (Q, 'coding'): ('cheap', .1, None), (Q, 'math'): ('cheap', .1, None),
        (DEEP, 'coding'): ('frontier', .9, None), (DEEP, 'math'): ('cheap', .1, None),
        (FABLE, 'coding'): ('cheap', .1, None), (FABLE, 'math'): ('frontier', .95, None),
    })

    artifact = tools.root / 'planning' / 'p' / 'session' / 'artifact.json'
    artifact.parent.mkdir(parents=True, exist_ok=True)
    save_json(artifact, {'payload': dict(
        PLAN,
        criteria=['coding module ok', 'critical math module ok'],
        tasks=[
            _make_task('t1', 'code.py', needs='frontier', kind='coding', test_paths=['tests/test_code.py']),
            _make_task('t2', 'math_mod.py', needs='frontier', kind='math', critical=True, test_paths=['tests/test_math.py']),
        ],
    )})
    value = tasks.load(tools.root)
    task = tasks.current(value)
    with execution_scope.activated(execution_scope.Scope()):
        tasks.task_plan(tools.root, tools.state['config'], task, {'artifact': str(artifact)})
    tasks.save(tools.root, value)
    u1_key, u2_key = task['plan']['units'][0]['key'], task['plan']['units'][1]['key']

    calls: list[dict] = []
    fail_u2_times = {'left': 2}

    def fake_run_unit(custody, state, args, stop, **kwargs):
        calls.append({'unit': args['unit'], 'route': args.get('route')})
        if args['unit'] == u2_key and fail_u2_times['left'] > 0:
            fail_u2_times['left'] -= 1
            return {'verdict': 'NOT_VERIFIED', 'applied': False, 'route': args.get('route') or 'api',
                    'reason': 'test_failed', 'files': ['math_mod.py'], 'checks_after': 'FAILED'}
        return {'verdict': 'VERIFIED', 'applied': True,
                'route': args.get('route') or ('openrouter-deepseek' if args['unit'] == u1_key else 'api'),
                'files': ['code.py'] if args['unit'] == u1_key else ['math_mod.py'], 'checks_after': 'PASSED'}

    monkeypatch.setattr(work_units, 'run_unit', fake_run_unit)
    monkeypatch.setattr(conversation_permissions, 'authorize', lambda root, state, t, eid, ctrl, d: state['config'])

    # Turn 1: u1 applies, u2 fails.
    with execution_scope.activated(execution_scope.Scope()):
        res1 = tools.execute(effect('implement', {}, key='eff-1'), execution)
    assert res1.status == 'succeeded', res1.output_json
    assert [c['unit'] for c in calls] == [u1_key, u2_key]

    # Turn 2: retry fixes coordinator route='api' -> MUST run ONLY u2 with route='api' (never u1 or aggregate!).
    tools.invocation_id = 'inv-2'
    v2 = tasks.load(tools.root)
    v2['turn'] = {'invocation': 'inv-2', 'intent': 'deliver', 'relation': 'correct'}
    tasks.save(tools.root, v2)
    with execution_scope.activated(execution_scope.Scope()):
        res2 = tools.execute(effect('implement', {'route': 'api'}, key='eff-2'), execution)
    assert res2.status == 'succeeded', res2.output_json
    assert calls[2:] == [{'unit': u2_key, 'route': 'api'}]
    assert len(tasks.current(tasks.load(tools.root))['plan']['units']) == 2

    # Turn 3: retry with execution_scope implementer pin -> MUST STILL run ONLY u2 and finish DELIVERED!
    monkeypatch.setattr(execution_scope.Scope, 'pin', lambda self, role: 'api' if role == 'implementer' else None)
    tools.invocation_id = 'inv-3'
    v3 = tasks.load(tools.root)
    v3['turn'] = {'invocation': 'inv-3', 'intent': 'deliver', 'relation': 'correct'}
    tasks.save(tools.root, v3)
    with execution_scope.activated(execution_scope.Scope()):
        res3 = tools.execute(effect('implement', {}, key='eff-3'), execution)
    assert res3.status == 'succeeded', res3.output_json
    out3 = json.loads(res3.output_json)
    assert calls[3:] == [{'unit': u2_key, 'route': None}]
    assert out3['applied'] is True
    assert [u['key'] for u in out3['split_units']] == [u1_key, u2_key]
    assert all(u['applied'] for u in out3['split_units'])
    assert tasks.current(tasks.load(tools.root))['stage'] == 'DELIVERED'
