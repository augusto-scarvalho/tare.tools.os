import asyncio
import json
from pathlib import Path

import pytest
from compute_plane.native_journal import save_json
from graph_backlog.core import WorkGraph
from graph_backlog.jsonutil import compute_revision_hash
from graph_backlog.mutations import add_node_to_graph
from relay import graph_patch, order_console, relay_mesh, work_run
from relay.console_output import SelectableMessage
from relay.native_console import WorkConsole
import tare_ops
from test_mutation_recovery import LocalBackend, LostCheckpoint
from textual.selection import Selection as TextSelection
from textual.widgets import Button, Input, Select


@pytest.fixture
def graph_case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    original = relay_mesh.RELAY_ROOT
    control = tmp_path / 'control'
    control.mkdir()
    root = tmp_path / 'project'
    root.mkdir()
    relay_mesh.rebind_root(control)
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    raw = {'meta': {'schema': 'tare.tools/work-graph/0.5'}, 'sources': {}, 'nodes': [], 'edges': []}
    for key, priority, cluster, horizon in [
        ('a', 'P2', 'core', 'H1'),
        ('b', 'P1', 'core', 'H2'),
        ('c', 'P3', 'backlog', 'H3'),
        ('done', 'P2', 'core', 'H1'),
    ]:
        raw = add_node_to_graph(WorkGraph(raw), key, f'Work {key}', cluster=cluster, priority=priority, horizon=horizon)
    raw['nodes'][-1]['completion'].update(status='DONE', dod_satisfied=True)
    raw['edges'] = [{
        'from': 'a',
        'to': 'b',
        'type': 'UNLOCKS',
        'semantic': True,
        'source_refs': [],
        'source_details': [],
        'confidence': {'score': 1},
        'notes': ['Preserve existing provenance'],
        'requirements': {},
    }]
    raw['revision'] = compute_revision_hash(raw)
    save_json(relay_mesh.WORK_GRAPH_FILE, raw)
    yield root, raw
    relay_mesh.rebind_root(original)


def test_combined_create_reorder_group_and_explicit_inverse_rollback(graph_case) -> None:
    root, before = graph_case
    graph_file = relay_mesh.WORK_GRAPH_FILE
    bytes_before = graph_file.read_bytes()

    patch = {
        'create': [
            {
                'id': 'feat-alpha',
                'title': 'Deliver alpha',
                'cluster': 'horizon-next',
                'priority': 'P1',
                'horizon': 'H2',
                'depends_on': ['done'],
                'tags': ['flow-15'],
            },
            {
                'id': 'feat-beta',
                'title': 'Deliver beta',
                'cluster': 'horizon-next',
                'priority': 'P2',
                'horizon': 'H2',
                'depends_on': ['feat-alpha'],
            },
        ],
        'reorder': {
            'a': {'priority': 'P0'},
            'c': {'priority': 'P1', 'prerequisites': ['feat-alpha']},
        },
        'group': {
            'a': {'cluster': 'horizon-next', 'horizon': 'H2'},
            'c': {'cluster': 'horizon-next', 'horizon': 'H2'},
        },
    }

    view = graph_patch.preview(root, patch, 'Stage horizon-next works', refs=['SPEC-15'])
    assert graph_file.read_bytes() == bytes_before  # preview never mutates disk
    rendered = graph_patch.render(view)
    assert 'GraphPatch review: Stage horizon-next works' in rendered
    assert view['patch']['base_revision'] in rendered
    assert view['sha256'] in rendered
    assert '+ Create feat-alpha: Deliver alpha [horizon-next · H2 · P1 · MEDIUM]' in rendered
    assert 'a: priority P2 → P0; cluster core → horizon-next; horizon H1 → H2' in rendered
    assert 'Prerequisites: none → feat-alpha' in rendered

    applied = graph_patch.apply(view)
    assert applied['status'] == 'GRAPH_PATCH_APPLIED'
    assert applied['created_ids'] == ['feat-alpha', 'feat-beta']
    assert applied['generation_calls'] == 0
    assert Path(applied['receipt']).exists()
    assert not Path(applied['receipt']).resolve().is_relative_to(root.resolve())

    # Idempotent replay returns identical result without rewriting graph.
    bytes_after = graph_file.read_bytes()
    assert graph_patch.apply(view) == applied
    assert graph_file.read_bytes() == bytes_after

    after = json.loads(bytes_after)
    by_id = {n['id']: n for n in after['nodes']}
    assert by_id['done'] == before['nodes'][3]
    assert after['edges'][0] == before['edges'][0]  # unchanged edge evidence preserved
    assert by_id['a']['priority'] == 'P0'
    assert by_id['a']['cluster'] == 'horizon-next'
    assert by_id['a']['horizon'] == 'H2'
    assert by_id['a']['bounded_contexts'] == ['horizon-next']
    assert 'SPEC-15' in ' '.join(by_id['feat-alpha']['notes'])
    assert view['patch']['refs'] == ['SPEC-15']
    assert graph_patch.current('c') == {
        'priority': 'P1',
        'prerequisites': ['feat-alpha'],
        'cluster': 'horizon-next',
        'horizon': 'H2',
    }

    # Explicit forward inverse rollback restores exact original graph state without rewriting history.
    rb_view = graph_patch.preview_rollback(applied['receipt'], 'Revert horizon-next staging')
    rb_text = graph_patch.render(rb_view)
    assert 'GraphPatch rollback of' in rb_text
    assert '- Remove created Work feat-alpha (unstarted)' in rb_text
    assert rb_view['patch']['base_revision'] == applied['revision']
    assert rb_view['patch']['result_revision'] == before['revision']

    rolled = graph_patch.apply(rb_view)
    assert rolled['status'] == 'GRAPH_PATCH_ROLLED_BACK'
    assert rolled['removed_ids'] == ['feat-alpha', 'feat-beta']
    assert rolled['revision'] == before['revision']
    assert Path(rolled['receipt']).exists()
    assert graph_patch.apply(rb_view) == rolled  # rollback apply is also idempotent

    restored = json.loads(graph_file.read_bytes())
    assert [n['id'] for n in restored['nodes']] == [n['id'] for n in before['nodes']]
    assert restored['edges'] == before['edges']
    assert restored['revision'] == before['revision']


@pytest.mark.parametrize(
    'fault',
    [
        'cycle',
        'cycle-through-create',
        'duplicate-create',
        'existing-create',
        'unknown-dep',
        'duplicate-dep',
        'invalid-horizon',
        'invalid-priority',
        'done-group',
        'done-descendant',
        'started-work',
        'noop',
        'too-many-creates',
        'unknown-op',
        'empty-reason',
    ],
)
def test_graph_patch_falsifiers_never_write(graph_case, fault: str) -> None:
    root, _ = graph_case
    graph_file = relay_mesh.WORK_GRAPH_FILE
    patch: dict = {'group': {'a': {'cluster': 'new-cluster'}}}
    reason = 'Valid reason'

    if fault == 'cycle':
        patch = {'reorder': {'a': {'prerequisites': ['b']}}}
    elif fault == 'cycle-through-create':
        patch = {
            'create': [{'id': 'n1', 'title': 'N1', 'depends_on': ['b']}],
            'reorder': {'a': {'prerequisites': ['n1']}},
        }
    elif fault == 'duplicate-create':
        patch = {'create': [{'id': 'n1', 'title': 'N1'}, {'id': 'n1', 'title': 'N1 dup'}]}
    elif fault == 'existing-create':
        patch = {'create': [{'id': 'a', 'title': 'Already exists'}]}
    elif fault == 'unknown-dep':
        patch = {'create': [{'id': 'n1', 'title': 'N1', 'depends_on': ['ghost']}]}
    elif fault == 'duplicate-dep':
        patch = {'reorder': {'c': {'prerequisites': ['a', 'a']}}}
    elif fault == 'invalid-horizon':
        patch = {'group': {'a': {'horizon': 'H9'}}}
    elif fault == 'invalid-priority':
        patch = {'reorder': {'a': {'priority': 'P9'}}}
    elif fault == 'done-group':
        patch = {'group': {'done': {'cluster': 'other'}}}
    elif fault == 'done-descendant':
        raw = json.loads(graph_file.read_bytes())
        raw['nodes'][1]['completion'].update(status='DONE', dod_satisfied=True)
        raw['revision'] = compute_revision_hash(raw)
        save_json(graph_file, raw)
        patch = {'reorder': {'a': {'prerequisites': ['c']}}}
    elif fault == 'started-work':
        tdir = work_run.train_dir_for('a')
        tdir.mkdir(parents=True)
        save_json(tdir / 'STATE.json', {'status': 'PLAN_APPROVED'})
        patch = {'group': {'a': {'horizon': 'H3'}}}
    elif fault == 'noop':
        patch = {'group': {'a': {'cluster': 'core', 'horizon': 'H1'}}}
    elif fault == 'too-many-creates':
        patch = {'create': [{'id': f'n{i}', 'title': f'N{i}'} for i in range(graph_patch.MAX_CREATES + 1)]}
    elif fault == 'unknown-op':
        patch = {'delete': ['a']}
    elif fault == 'empty-reason':
        reason = '   '

    before_bytes = graph_file.read_bytes()
    with pytest.raises(ValueError):
        graph_patch.preview(root, patch, reason)
    assert graph_file.read_bytes() == before_bytes


def test_graph_patch_cas_and_rollback_refusals(graph_case) -> None:
    root, _ = graph_case
    graph_file = relay_mesh.WORK_GRAPH_FILE
    view = graph_patch.preview(
        root,
        {'create': [{'id': 'new-1', 'title': 'New work'}]},
        'Create one work',
    )

    # 1. Stale base revision fails closed at apply().
    raw = json.loads(graph_file.read_bytes())
    raw['nodes'][2]['summary'] = 'Concurrent edit'
    raw['revision'] = compute_revision_hash(raw)
    save_json(graph_file, raw)
    with pytest.raises(ValueError, match='Graph changed'):
        graph_patch.apply(view)

    # 2. Fresh preview & apply succeeds; rollback fails closed if created node started execution.
    view2 = graph_patch.preview(root, {'create': [{'id': 'new-1', 'title': 'New work'}]}, 'Create one work')
    applied = graph_patch.apply(view2)
    tdir = work_run.train_dir_for('new-1')
    tdir.mkdir(parents=True)
    save_json(tdir / 'STATE.json', {'status': 'IMPLEMENTING'})
    with pytest.raises(ValueError, match='Reconcile or revise the existing execution'):
        graph_patch.preview_rollback(applied['receipt'], 'Attempt rollback after start')

    # 3. Clean execution state, then add downstream dependency -> rollback refused due to divergence.
    (tdir / 'STATE.json').unlink()
    tdir.rmdir()
    view3 = graph_patch.preview(
        root,
        {'reorder': {'c': {'prerequisites': ['new-1']}}},
        'Depend on new-1',
    )
    graph_patch.apply(view3)
    with pytest.raises(ValueError, match='Graph diverged'):
        graph_patch.preview_rollback(applied['receipt'], 'Attempt rollback after divergence')


def test_graph_patch_cli_and_tare_ops_dispatch(graph_case, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root, _ = graph_case
    preview_file = tmp_path / 'preview.json'

    rc = tare_ops.main([
        'graph-patch', 'preview',
        '--root', str(root),
        '--create-id', 'cli-task',
        '--title', 'CLI created work',
        '--cluster', 'cli-cluster',
        '--priority', 'P1',
        '--horizon', 'H2',
        '--depends-on', 'a',
        '--group-id', 'c',
        '--group-cluster', 'cli-cluster',
        '--group-horizon', 'H2',
        '--reason', 'CLI GraphPatch smoke',
        '--out', str(preview_file),
        '--json',
    ])
    assert rc == 0
    prev = json.loads(capsys.readouterr().out)
    assert prev['status'] == 'PREVIEW' and preview_file.is_file()

    rc = tare_ops.main(['graph-patch', 'apply', '--preview', str(preview_file), '--json'])
    assert rc == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied['status'] == 'GRAPH_PATCH_APPLIED'
    assert 'cli-task' in applied['created_ids']

    rc = tare_ops.main([
        'graph-patch', 'rollback',
        '--receipt', applied['receipt'],
        '--reason', 'CLI rollback',
        '--apply',
        '--json',
    ])
    assert rc == 0
    rolled = json.loads(capsys.readouterr().out)
    assert rolled['status'] == 'GRAPH_PATCH_ROLLED_BACK'
    assert rolled['removed_ids'] == ['cli-task']


def test_order_console_tui_create_group_and_stale_refusal(graph_case, monkeypatch: pytest.MonkeyPatch) -> None:
    root, _ = graph_case
    clock = [50.0]
    monkeypatch.setattr(order_console, 'monotonic', lambda: clock[0])

    async def scenario() -> None:
        app = LostCheckpoint(root, backend=LocalBackend())
        async with app.run_test(size=(145, 55)) as pilot:
            await app.workers.wait_for_complete()
            app.query_one('#mode', Select).value = 'work'
            app.query_one('#work-id', Input).value = 'a'
            await app.load_order().wait()
            assert app.query_one('#order-cluster', Input).value == 'core'
            assert app.query_one('#order-horizon', Select).value == 'H1'

            # Stage group + new Work create.
            app.query_one('#order-cluster', Input).value = 'tui-horizon'
            app.query_one('#order-horizon', Select).value = 'H2'
            app.stage_group()
            app.query_one('#create-work-id', Input).value = 'tui-created'
            app.query_one('#create-work-title', Input).value = 'Created from TUI'
            app.query_one('#create-work-cluster', Input).value = 'tui-horizon'
            app.query_one('#create-work-priority', Select).value = 'P1'
            app.query_one('#create-work-horizon', Select).value = 'H2'
            app.query_one('#create-work-deps', Input).value = 'a'
            app.stage_create()

            # Replacement is mutually exclusive with staged create/group.
            app.query_one('#replacement-work', Input).value = 'b'
            app.stage_replacement()
            assert not app.order_draft.get('replacements')

            app.query_one('#order-reason', Input).value = 'Stage TUI horizon GraphPatch'
            await app.preview_order().wait()
            await pilot.pause()
            rendered = app.query_one('.scheduling-review', SelectableMessage).get_selection(TextSelection(None, None))[0]
            assert 'GraphPatch review: Stage TUI horizon GraphPatch' in rendered
            assert '+ Create tui-created: Created from TUI [tui-horizon · H2 · P1 · MEDIUM]' in rendered
            assert not app.query_one('#confirm-order', Button).disabled

            # Simulate concurrent graph drift before confirm -> refused, Confirm disabled until fresh preview.
            raw = json.loads(relay_mesh.WORK_GRAPH_FILE.read_bytes())
            raw['nodes'][2]['summary'] = 'Concurrent drift'
            raw['revision'] = compute_revision_hash(raw)
            save_json(relay_mesh.WORK_GRAPH_FILE, raw)

            clock[0] = 52.0
            app.confirm_order()
            while app.busy:
                await pilot.pause(0.05)
            assert app.last_result is None
            assert app.query_one('#confirm-order', Button).disabled

            # Fresh preview + confirm succeeds and records review_observation cleanly.
            await app.preview_order().wait()
            digest = app.reviewed_order[1]['sha256']
            clock[0] = 54.5
            app.confirm_order()
            while app.busy:
                await pilot.pause(0.05)
            assert app.last_result['status'] == 'GRAPH_PATCH_APPLIED'
            assert app.last_result['created_ids'] == ['tui-created']
            req_ev = [e for e in app.demand_state['events'] if e['kind'] == 'graph_patch_requested'][-1]
            obs = req_ev['detail']['review_observation']
            assert obs['proposal_sha256'] == digest and obs['elapsed_ms'] == 2500 and obs['decision'] == 'confirmed'
            assert graph_patch.current('tui-created') == {
                'priority': 'P1',
                'prerequisites': ['a'],
                'cluster': 'tui-horizon',
                'horizon': 'H2',
            }

    asyncio.run(scenario())


def test_created_work_enters_intake_preparation_and_h0_group_preserves_horizon(graph_case) -> None:
    from relay import work_intake, work_prepare

    root, _ = graph_case
    # 1. Created Work is an unadmitted proposal scoped to one repository -> accepted by intake & prepare.
    view = graph_patch.preview(
        root,
        {'create': [{'id': 'prep-ready', 'title': 'Ready for intake', 'horizon': 'H0', 'target_paths': ['relay/graph_patch.py']}]},
        'Create H0 proposal for intake',
    )
    graph_patch.apply(view)
    _, drafted = work_intake.draft(relay_mesh.WORK_GRAPH_FILE, 'prep-ready')
    assert drafted['admission_state'] == work_prepare.PROPOSED
    assert drafted['horizon'] == 'H0'
    assert drafted['repository_scopes'] == [{
        'repository': root.name,
        'grounding_refs': [],
        'target_paths': ['relay/graph_patch.py'],
        'target_symbols': [],
    }]
    _, prep_node = work_prepare._work(relay_mesh.WORK_GRAPH_FILE, 'prep-ready')
    assert prep_node['id'] == 'prep-ready'

    # 2. Loading an H0 Work in OrderConsole after an H2 Work populates H0 so cluster-only edit never drifts horizon.
    async def scenario() -> None:
        app = WorkConsole(root, backend=LocalBackend())
        async with app.run_test(size=(145, 55)) as pilot:
            await app.workers.wait_for_complete()
            app.query_one('#mode', Select).value = 'work'
            app.query_one('#work-id', Input).value = 'b'
            await app.load_order().wait()
            assert app.query_one('#order-horizon', Select).value == 'H2'

            app.query_one('#work-id', Input).value = 'prep-ready'
            await app.load_order().wait()
            assert app.query_one('#order-horizon', Select).value == 'H0'
            app.query_one('#order-cluster', Input).value = 'focused-h0'
            app.stage_group()
            assert app.order_draft['groups']['prep-ready'] == {'cluster': 'focused-h0', 'horizon': 'H0'}

    asyncio.run(scenario())


def test_repo_work_graph_hygiene_and_live_graph_patch_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from graph_backlog.validation import validate_work_graph

    repo_root = Path(__file__).resolve().parent.parent
    wg_path = repo_root / 'work-graph.json'
    raw = json.loads(wg_path.read_text(encoding='utf-8'))

    # 1. Zero schema validation errors (including valid staleness_state enum on every node).
    validation = validate_work_graph(raw)
    assert validation['errors'] == []

    # 2. Zero non-DONE nodes advertise misleading "Landed via ... train" in active completion.evidence
    #    while historical metrics.delivery_history audit trail remains intact.
    offending = [
        (n['id'], n['completion'].get('status'), n['completion'].get('evidence'))
        for n in raw['nodes']
        if isinstance(n.get('completion'), dict)
        and n['completion'].get('status') != 'DONE'
        and 'Landed via' in str(n['completion'].get('evidence') or '')
    ]
    assert offending == []
    i2i01 = next(n for n in raw['nodes'] if n['id'] == 'i2i01')
    assert i2i01['metrics']['delivery_history']

    # 3. Live read-only GraphPatch preview succeeds directly against the repo's work-graph.json.
    orig_relay = relay_mesh.RELAY_ROOT
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'state'))
    try:
        relay_mesh.rebind_root(repo_root)
        view = graph_patch.preview(
            repo_root,
            {'create': [{'id': 'hygiene-check-preview', 'title': 'Read-only preview check', 'horizon': 'H2'}]},
            'Verify live GraphPatch preview against repository work-graph.json',
        )
        assert view['patch']['base_revision'] == raw['revision']
        assert len(view['sha256']) == 64
        assert '+ Create hygiene-check-preview: Read-only preview check' in graph_patch.render(view)
    finally:
        relay_mesh.rebind_root(orig_relay)
