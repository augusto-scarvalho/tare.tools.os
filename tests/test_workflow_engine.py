"""End-to-end durable execution, gates, FAULT recovery, parallelism, and CLI tests for Workflow IR v2."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import pytest

from relay import workflow_compiler, workflow_engine as eng, workflow_ir_v2 as ir2


def _write_script(workspace: Path, rel: str, code: str) -> Path:
    path = workspace / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(code, encoding='utf-8')
    return path


def _pipeline_plan() -> dict:
    return {
        'schema': ir2.SCHEMA,
        'id': 'variant-pipeline',
        'revision': 1,
        'title': 'Generate variants -> human select -> publish to workspace',
        'params': {
            'tag': {'type': 'string', 'required': False, 'default': 'alpha'},
        },
        'nodes': [
            {
                'id': 'make_variants',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {
                    'runtime': 'python',
                    'argv': ['scripts/gen.py', '{param:tag}', '{node_dir}'],
                    'mutating': False,
                },
                'outputs': {
                    'v1': {'path': 'v1.txt', 'scope': 'run'},
                    'v2': {'path': 'v2.txt', 'scope': 'run'},
                },
            },
            {
                'id': 'review_gate',
                'operator_ref': ir2.OP_HUMAN,
                'depends_on': ['make_variants'],
                'spec': {
                    'prompt': 'Pick winning variant for {param:tag}',
                    'review_artifacts': ['{artifact:make_variants.v1}', '{artifact:make_variants.v2}'],
                    'choices': {
                        'first': '{artifact:make_variants.v1}',
                        'second': '{artifact:make_variants.v2}',
                    },
                },
            },
            {
                'id': 'publish',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': ['review_gate'],
                'spec': {
                    'runtime': 'python',
                    'argv': [
                        'scripts/publish.py',
                        '{artifact:review_gate.selected}',
                        '{workspace}/dist/final.txt',
                    ],
                    'mutating': True,
                },
                'outputs': {
                    'final': {'path': 'dist/final.txt', 'scope': 'workspace'},
                },
            },
        ],
    }


def _setup_pipeline_workspace(tmp_path: Path) -> tuple[Path, Path]:
    ws = tmp_path / 'project'
    ws.mkdir()
    _write_script(ws, 'scripts/gen.py', (
        'import sys, pathlib\n'
        'tag, out_dir = sys.argv[1], pathlib.Path(sys.argv[2])\n'
        '(out_dir / "v1.txt").write_text(f"variant-1:{tag}\\n", encoding="utf-8")\n'
        '(out_dir / "v2.txt").write_text(f"variant-2:{tag}\\n", encoding="utf-8")\n'
    ))
    _write_script(ws, 'scripts/publish.py', (
        'import sys, pathlib\n'
        'src, dst = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])\n'
        'dst.parent.mkdir(parents=True, exist_ok=True)\n'
        'dst.write_text("PUBLISHED:" + src.read_text(encoding="utf-8"), encoding="utf-8")\n'
    ))
    run_dir = tmp_path / 'runs' / 'r1'
    return ws, run_dir


def test_full_gate_selection_decline_reconsider_write_block_and_publish(tmp_path):
    ws, run_dir = _setup_pipeline_workspace(tmp_path)
    plan = _pipeline_plan()
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir, params={'tag': 'beta'}, allow_write=False)

    # 1. Runs make_variants into run_dir (workspace untouched) and pauses at review_gate.
    paused = eng.execute_run(run_dir)
    assert paused['status'] == 'WAITING', paused
    assert paused['nodes']['make_variants']['status'] == 'SUCCEEDED'
    assert paused['nodes']['review_gate']['status'] == 'WAITING'
    assert not (ws / 'dist').exists()

    gate = paused['nodes']['review_gate']['gate']
    token1 = gate['request_sha256']
    assert gate['status'] == 'WAITING_FOR_HUMAN'
    assert set(gate['choices']) == {'first', 'second'}

    # Re-executing while WAITING does not re-run make_variants.
    before_attempts = len(paused['nodes']['make_variants']['attempts'])
    again = eng.execute_run(run_dir)
    assert again['status'] == 'WAITING'
    assert len(again['nodes']['make_variants']['attempts']) == before_attempts

    # Stale token and missing/bad selection are refused.
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_STALE_TOKEN'):
        eng.answer_gate(run_dir, 'review_gate', '0' * 64, 'approve', select='second')
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_SELECTION_REQUIRED'):
        eng.answer_gate(run_dir, 'review_gate', token1, 'approve')
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_SELECTION_INVALID'):
        eng.answer_gate(run_dir, 'review_gate', token1, 'approve', select='nope')

    # 2. Decline -> stays WAITING -> reconsider issues fresh token and invalidates token1.
    declined = eng.answer_gate(run_dir, 'review_gate', token1, 'decline', note='Try again')
    assert declined['status'] == 'HUMAN_DECLINED'
    assert eng.answer_gate(run_dir, 'review_gate', token1, 'decline', note='Try again') == declined  # replay
    assert eng.execute_run(run_dir)['status'] == 'WAITING'

    reopened = eng.answer_gate(run_dir, 'review_gate', token1, 'reconsider', note='Actually fine')
    token2 = reopened['request_sha256']
    assert reopened['status'] == 'WAITING_FOR_HUMAN'
    assert reopened['request_round'] == 2
    assert token2 != token1
    assert len(reopened['prior_decisions']) == 1
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_STALE_TOKEN'):
        eng.answer_gate(run_dir, 'review_gate', token1, 'approve', select='second')

    # 3. Approve with --select second publishes {artifact:review_gate.selected}, never auto-runs publish.
    approved = eng.answer_gate(run_dir, 'review_gate', token2, 'approve', select='second')
    assert approved['status'] == 'HUMAN_APPROVED'
    assert approved['selected_choice'] == 'second'
    assert not (ws / 'dist').exists()

    # 4. Resuming WITHOUT --approve-write blocks cleanly before spawning mutating publish.
    blocked = eng.execute_run(run_dir)
    assert blocked['status'] == 'BLOCKED'
    assert 'WRITE_APPROVAL_REQUIRED' in blocked['frontier']['blocked']['publish']
    assert not (ws / 'dist').exists()
    assert len(blocked['nodes']['publish']['attempts']) == 0

    # 5. Resuming WITH --approve-write publishes exact selected variant with SHA-256 receipt.
    done = eng.execute_run(run_dir, allow_write=True)
    assert done['status'] == 'COMPLETED', done
    assert (ws / 'dist/final.txt').read_text(encoding='utf-8') == 'PUBLISHED:variant-2:beta\n'
    assert done['nodes']['publish']['artifacts']['final']['scope'] == 'workspace'
    assert len(done['nodes']['publish']['artifacts']['final']['sha256']) == 64


def test_tampered_upstream_artifact_is_refused_at_gate_and_downstream(tmp_path):
    ws, run_dir = _setup_pipeline_workspace(tmp_path)
    eng.create_run(_pipeline_plan(), workspace_root=ws, run_dir=run_dir, allow_write=True)
    paused = eng.execute_run(run_dir)
    gate = paused['nodes']['review_gate']['gate']
    v2_path = Path(gate['choices']['second']['path'])
    v2_path.write_text('TAMPERED\n', encoding='utf-8')
    with pytest.raises(ValueError, match='WORKFLOW_V2_ARTIFACT_DRIFT'):
        eng.answer_gate(run_dir, 'review_gate', gate['request_sha256'], 'approve', select='second')


def test_retry_node_invalidates_only_downstream_preserving_unrelated_nodes(tmp_path):
    ws = tmp_path / 'project'
    ws.mkdir()
    counter = tmp_path / 'unrelated_count.txt'
    _write_script(ws, 'scripts/side.py', (
        f'import pathlib\n'
        f'c = pathlib.Path({str(counter)!r})\n'
        f'n = int(c.read_text()) + 1 if c.exists() else 1\n'
        f'c.write_text(str(n))\n'
        f'import sys\n'
        f'(pathlib.Path(sys.argv[1]) / "side.txt").write_text(f"side-{{n}}\\n")\n'
    ))
    _write_script(ws, 'scripts/mid.py', (
        'import sys, pathlib\n'
        '(pathlib.Path(sys.argv[2]) / "mid.txt").write_text(f"mid-{sys.argv[1]}\\n")\n'
    ))
    _write_script(ws, 'scripts/end.py', (
        'import sys, pathlib\n'
        'txt = pathlib.Path(sys.argv[1]).read_text()\n'
        '(pathlib.Path(sys.argv[2]) / "end.txt").write_text("END:" + txt)\n'
    ))
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'retry-dag',
        'revision': 1,
        'params': {'seed': {'type': 'int', 'default': 1}},
        'nodes': [
            {
                'id': 'unrelated',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['scripts/side.py', '{node_dir}']},
                'outputs': {'side': {'path': 'side.txt', 'scope': 'run'}},
            },
            {
                'id': 'mid',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['scripts/mid.py', '{param:seed}', '{node_dir}']},
                'outputs': {'out': {'path': 'mid.txt', 'scope': 'run'}},
            },
            {
                'id': 'end',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': ['mid'],
                'spec': {'runtime': 'python', 'argv': ['scripts/end.py', '{artifact:mid.out}', '{node_dir}']},
                'outputs': {'final': {'path': 'end.txt', 'scope': 'run'}},
            },
        ],
    }
    run_dir = tmp_path / 'run'
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir)
    first = eng.execute_run(run_dir)
    assert first['status'] == 'COMPLETED'
    assert counter.read_text() == '1'
    assert Path(first['nodes']['end']['artifacts']['final']['path']).read_text() == 'END:mid-1\n'

    retried = eng.retry_node(run_dir, 'mid', param_overrides={'seed': '77'}, from_cli=True)
    assert retried['reset_nodes'] == ['mid', 'end']
    second = eng.execute_run(run_dir)
    assert second['status'] == 'COMPLETED'
    # Unrelated node was NEVER re-executed.
    assert counter.read_text() == '1'
    assert len(second['nodes']['unrelated']['attempts']) == 1
    assert len(second['nodes']['mid']['attempts']) == 2
    assert Path(second['nodes']['end']['artifacts']['final']['path']).read_text() == 'END:mid-77\n'


def test_interrupted_running_attempt_becomes_unknown_and_requires_reconcile(tmp_path):
    ws = tmp_path / 'project'
    ws.mkdir()
    _write_script(ws, 'scripts/ok.py', 'import sys, pathlib; (pathlib.Path(sys.argv[1]) / "a.txt").write_text("ok")\n')
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'fault-test',
        'revision': 1,
        'nodes': [
            {
                'id': 'node_a',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['scripts/ok.py', '{node_dir}']},
                'outputs': {'a': {'path': 'a.txt', 'scope': 'run'}},
            },
            {
                'id': 'node_b',
                'operator_ref': ir2.OP_COMMAND,
                'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['scripts/ok.py', '{node_dir}']},
                'outputs': {'a': {'path': 'a.txt', 'scope': 'run'}},
            },
        ],
    }
    run_dir = tmp_path / 'run'
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir)

    # Simulate crash right after write-ahead reservation of node_a.
    state_path = run_dir / eng.STATE_FILE
    state = json.loads(state_path.read_text(encoding='utf-8'))
    state['nodes']['node_a']['status'] = 'RUNNING'
    state['nodes']['node_a']['attempts'].append({
        'attempt_id': 'crashed1', 'revision_epoch': 1, 'resume': False,
        'started_at': '2026-12-03T00:00:00+00:00', 'ended_at': None,
        'status': 'RUNNING', 'resource_class': 'cpu', 'upstream_digests': {},
        'receipt': None, 'error': None,
    })
    state_path.write_text(json.dumps(state), encoding='utf-8')

    # UNKNOWN globally vetoes node_b (no free retry, no dispatch of unrelated nodes).
    halted = eng.execute_run(run_dir)
    assert halted['status'] == 'NEEDS_RECONCILIATION'
    assert halted['nodes']['node_a']['status'] == 'UNKNOWN'
    assert halted['nodes']['node_b']['status'] == 'PENDING'
    assert len(halted['nodes']['node_b']['attempts']) == 0

    with pytest.raises(ValueError, match='WORKFLOW_V2_RETRY_BLOCKED_BY_ACTIVE_OR_UNKNOWN'):
        eng.retry_node(run_dir, 'node_b')

    # Reconcile reset clears UNKNOWN and lets both nodes complete cleanly.
    rec = eng.reconcile_node(run_dir, 'node_a', resolution='reset')
    assert rec['node_status'] == 'PENDING'
    done = eng.execute_run(run_dir)
    assert done['status'] == 'COMPLETED'


def test_disjoint_resource_parallelism_and_exclusive_serialization(tmp_path):
    ws = tmp_path / 'project'
    ws.mkdir()
    _write_script(ws, 'scripts/cpu.py', 'import sys, pathlib; (pathlib.Path(sys.argv[1]) / "c.txt").write_text("ok")\n')

    # 1. Disjoint resources (gpu:aaaaa + gpu:bbbbb) execute concurrently under --max-parallel 2.
    barrier = threading.Barrier(2, timeout=5.0)
    plan_disjoint = {
        'schema': ir2.SCHEMA,
        'id': 'parallel-disjoint',
        'revision': 1,
        'nodes': [
            {
                'id': 'gpu_a',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': [],
                'spec': {'backend': 'comfyui', 'mode': 'preset', 'gateway': 'aaaaa', 'model': 'juggernaut-xl', 'prompt': 'a'},
            },
            {
                'id': 'gpu_b',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': [],
                'spec': {'backend': 'comfyui', 'mode': 'preset', 'gateway': 'bbbbb', 'model': 'juggernaut-xl', 'prompt': 'b'},
            },
        ],
    }

    def barrier_media(*, node, node_dir, **kw):
        barrier.wait()  # Fails with BrokenBarrierError unless both run simultaneously!
        out = node_dir / 'image_0.png'
        out.write_bytes(b'PNG')
        return {
            'status': 'SUCCEEDED', 'reason': None, 'receipt': {'gateway': node['spec']['gateway']},
            'artifacts': {'image_0': {'path': str(out), 'rel_path': 'image_0.png', 'scope': 'run',
                                      'sha256': eng._sha256_file(out)[0], 'size_bytes': 3}},
        }

    run_disjoint = tmp_path / 'run_disjoint'
    eng.create_run(plan_disjoint, workspace_root=ws, run_dir=run_disjoint, max_parallel=2)
    done = eng.execute_run(run_disjoint, media_runner=barrier_media)
    assert done['status'] == 'COMPLETED'

    # 2. Same exclusive resource (two gpu:aaaaa nodes) NEVER overlap even with --max-parallel 2.
    lock = threading.Lock()
    active = 0
    peak = 0
    plan_same_gpu = {
        'schema': ir2.SCHEMA,
        'id': 'serial-same-gpu',
        'revision': 1,
        'nodes': [
            {
                'id': 'g1',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': [],
                'spec': {'backend': 'comfyui', 'mode': 'preset', 'gateway': 'aaaaa', 'model': 'juggernaut-xl', 'prompt': '1'},
            },
            {
                'id': 'g2',
                'operator_ref': ir2.OP_MEDIA,
                'depends_on': [],
                'spec': {'backend': 'comfyui', 'mode': 'preset', 'gateway': 'aaaaa', 'model': 'juggernaut-xl', 'prompt': '2'},
            },
        ],
    }

    def serial_media(*, node, node_dir, **kw):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            out = node_dir / 'image_0.png'
            out.write_bytes(b'PNG')
            return {
                'status': 'SUCCEEDED', 'reason': None, 'receipt': {'id': node['id']},
                'artifacts': {'image_0': {'path': str(out), 'rel_path': 'image_0.png', 'scope': 'run',
                                          'sha256': eng._sha256_file(out)[0], 'size_bytes': 3}},
            }
        finally:
            with lock:
                active -= 1

    run_same = tmp_path / 'run_same'
    eng.create_run(plan_same_gpu, workspace_root=ws, run_dir=run_same, max_parallel=2)
    done_same = eng.execute_run(run_same, media_runner=serial_media)
    assert done_same['status'] == 'COMPLETED'
    assert peak == 1


def test_work_and_skill_operator_composition_and_pause_recovery(tmp_path):
    ws = tmp_path / 'project'
    ws.mkdir()
    (ws / 'assets').mkdir()
    (ws / 'assets/hero.px.js').write_text('// hero\n', encoding='utf-8')
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'skill-then-work',
        'revision': 1,
        'nodes': [
            {
                'id': 'draw',
                'operator_ref': ir2.OP_SKILL,
                'depends_on': [],
                'spec': {
                    'procedure_id': 'pxl.scene_edit/v1',
                    'skill': 'pxl-pixel-art',
                    'target': 'assets/hero.px.js',
                    'prompt': 'Refine shading',
                    'mutating': True,
                },
            },
            {
                'id': 'integrate',
                'operator_ref': ir2.OP_WORK,
                'depends_on': ['draw'],
                'spec': {'work_id': 'wire-hero'},
            },
        ],
    }
    run_dir = tmp_path / 'run'
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir, allow_write=True)

    work_calls: list[bool] = []
    work_paused = True

    def fake_skill(*, run_dir, allow_write, **kw):
        assert allow_write is True
        shot = run_dir / 'final.png'
        shot.write_bytes(b'PNGDATA')
        return {'status': 'ACCEPTED', 'artifact_path': str(shot)}

    def fake_work(*, resume, **kw):
        work_calls.append(resume)
        if not resume:
            return {'status': 'PAUSED'}
        return {'status': 'SETTLED', 'candidate_commit': 'abc123'}

    def fake_observer(**kw):
        return {'operational_control': {'status': 'PAUSED' if work_paused else 'RESUME_REQUESTED'}}

    first = eng.execute_run(run_dir, skill_runner=fake_skill, work_runner=fake_work, work_observer=fake_observer)
    assert first['status'] == 'WAITING'
    assert first['nodes']['draw']['status'] == 'SUCCEEDED'
    assert 'artifact' in first['nodes']['draw']['artifacts']
    assert 'target' in first['nodes']['draw']['artifacts']
    assert work_calls == [False]

    # While Work is still paused, resuming workflow stays WAITING with zero extra calls.
    still = eng.execute_run(run_dir, skill_runner=fake_skill, work_runner=fake_work, work_observer=fake_observer)
    assert still['status'] == 'WAITING'
    assert work_calls == [False]

    # Once operator authorizes Work resume, workflow resumes Work with resume=True and finishes.
    work_paused = False
    done = eng.execute_run(run_dir, skill_runner=fake_skill, work_runner=fake_work, work_observer=fake_observer)
    assert done['status'] == 'COMPLETED'
    assert work_calls == [False, True]


def test_sandbox_opt_in_fails_closed_when_unavailable_and_run_dir_confinement(tmp_path, monkeypatch):
    ws = tmp_path / 'project'
    ws.mkdir()
    plan = {
        'schema': ir2.SCHEMA,
        'id': 'sandbox-check',
        'revision': 1,
        'nodes': [{
            'id': 'run_sbx',
            'operator_ref': ir2.OP_COMMAND,
            'depends_on': [],
            'spec': {'runtime': 'python', 'argv': ['-c', 'print(1)'], 'sandbox': True},
        }],
    }
    # run_dir inside workspace is refused.
    with pytest.raises(ValueError, match='WORKFLOW_V2_RUN_DIR_INSIDE_WORKSPACE'):
        eng.create_run(plan, workspace_root=ws, run_dir=ws / 'bad-run')

    from relay import command_protection
    monkeypatch.setattr(command_protection, 'probe_sandbox', lambda: None)
    monkeypatch.setattr(command_protection, 'no_sandbox_why', lambda: 'disabled in fixture')
    run_dir = tmp_path / 'run'
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir)
    res = eng.execute_run(run_dir)
    assert res['status'] == 'BLOCKED'
    assert 'WORKFLOW_V2_SANDBOX_UNAVAILABLE' in res['nodes']['run_sbx']['reason']


def test_cli_discovery_analyze_run_approve_and_resume_end_to_end(tmp_path, capsys):
    ws, run_dir = _setup_pipeline_workspace(tmp_path)
    wf_dir = ws / '.tare' / 'workflows'
    wf_dir.mkdir(parents=True)
    wf_file = wf_dir / 'variant.json'
    wf_file.write_text(json.dumps(_pipeline_plan()), encoding='utf-8')

    # Existing v1 analyze stays backward-compatible.
    assert workflow_compiler.main(['analyze', '--format', 'json']) == 0
    v1_out = json.loads(capsys.readouterr().out)
    assert v1_out['schema'] == 'tare.tools/compiled-work-recipe/1'

    # list discovers .tare/workflows/variant.json
    assert workflow_compiler.main(['list', '--workspace', str(ws), '--format', 'json']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert [w['id'] for w in listed['workflows']] == ['variant-pipeline']

    # analyze --workflow validates without executing
    assert workflow_compiler.main(['analyze', '--workflow', str(wf_file), '--format', 'text']) == 0
    assert 'Workflow v2: variant-pipeline' in capsys.readouterr().out

    # run --name starts workflow and pauses at gate
    assert workflow_compiler.main([
        'run', '--name', 'variant-pipeline', '--workspace', str(ws),
        '--run-dir', str(run_dir), '--param', 'tag=cli', '--format', 'json',
    ]) == 0
    ran = json.loads(capsys.readouterr().out)
    assert ran['status'] == 'WAITING'
    token = ran['nodes']['review_gate']['gate']['request_sha256']

    # status is strictly read-only
    before_bytes = (run_dir / eng.STATE_FILE).read_bytes()
    assert workflow_compiler.main(['status', '--run-dir', str(run_dir), '--format', 'text']) == 0
    status_text = capsys.readouterr().out
    assert token in status_text
    assert (run_dir / eng.STATE_FILE).read_bytes() == before_bytes

    # approve --select first -> resume --approve-write completes workflow
    assert workflow_compiler.main([
        'approve', '--run-dir', str(run_dir), '--node', 'review_gate',
        '--expected', token, '--select', 'first', '--format', 'json',
    ]) == 0
    assert json.loads(capsys.readouterr().out)['selected_choice'] == 'first'

    assert workflow_compiler.main([
        'resume', '--run-dir', str(run_dir), '--approve-write', '--format', 'json',
    ]) == 0
    final = json.loads(capsys.readouterr().out)
    assert final['status'] == 'COMPLETED'
    assert (ws / 'dist/final.txt').read_text(encoding='utf-8') == 'PUBLISHED:variant-1:cli\n'


def test_codex_regressions_lock_gate_epoch_host_logs_transitive_sandbox_and_owners(tmp_path, monkeypatch):
    """Covers Codex review findings #1, #3, #4, #5, #6, #7, #8, #9, #10."""
    ws, run_dir = _setup_pipeline_workspace(tmp_path)

    # #1 & #4: Host logs outside node_dir + gate token changes across retry-node even with identical review files.
    plan = _pipeline_plan()
    plan['params']['downstream_flag'] = {'type': 'string', 'default': 'v1'}
    eng.create_run(plan, workspace_root=ws, run_dir=run_dir, allow_write=True)
    p1 = eng.execute_run(run_dir)
    assert p1['status'] == 'WAITING'
    aid = p1['nodes']['make_variants']['attempts'][0]['attempt_id']
    assert (run_dir / 'host' / 'make_variants' / aid / 'stdout.txt').is_file()
    assert not (run_dir / 'nodes' / 'make_variants' / 'attempts').exists()
    assert p1['nodes']['make_variants']['attempts'][0]['receipt']['cleanup_verified'] is True

    old_token = p1['nodes']['review_gate']['gate']['request_sha256']
    eng.retry_node(run_dir, 'review_gate', param_overrides={'downstream_flag': 'v2'})
    p2 = eng.execute_run(run_dir)
    new_token = p2['nodes']['review_gate']['gate']['request_sha256']
    assert new_token != old_token
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_STALE_TOKEN'):
        eng.answer_gate(run_dir, 'review_gate', old_token, 'approve', select='first')

    # Also verify changing global params via an unrelated node invalidates any open gate
    # AND direct stale params_sha256 is refused by answer_gate.
    stale_plan = {
        'schema': ir2.SCHEMA, 'id': 'stale-params-gate', 'revision': 1,
        'params': {'tag': {'type': 'string', 'default': 'v1'}},
        'nodes': [
            {'id': 'gate', 'operator_ref': ir2.OP_HUMAN, 'depends_on': [],
             'spec': {'prompt': 'Approve {param:tag}'}},
            {'id': 'other', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
             'spec': {'runtime': 'python', 'argv': ['-c', 'pass']}},
        ],
    }
    sp_run = tmp_path / 'stale_params_run'
    eng.create_run(stale_plan, workspace_root=ws, run_dir=sp_run)
    sp_wait = eng.execute_run(sp_run)
    sp_token = sp_wait['nodes']['gate']['gate']['request_sha256']
    reset_res = eng.retry_node(sp_run, 'other', param_overrides={'tag': 'v2'})
    assert 'gate' in reset_res['reset_nodes']
    sp_wait2 = eng.execute_run(sp_run)
    assert sp_wait2['nodes']['gate']['gate']['request_sha256'] != sp_token
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_STALE_TOKEN'):
        eng.answer_gate(sp_run, 'gate', sp_token, 'approve')
    # Even if state params drift directly on disk, answer_gate refuses with WORKFLOW_V2_GATE_STALE_PARAMS.
    sp_file = sp_run / eng.STATE_FILE
    sp_data = json.loads(sp_file.read_text(encoding='utf-8'))
    sp_data['params']['tag'] = 'v3'
    sp_file.write_text(json.dumps(sp_data), encoding='utf-8')
    with pytest.raises(ValueError, match='WORKFLOW_V2_GATE_STALE_PARAMS'):
        eng.answer_gate(sp_run, 'gate', sp_wait2['nodes']['gate']['gate']['request_sha256'], 'approve')

    # #3: Concurrent reconcile_node / execute_run refused while live worker holds custody_lock.
    lock_entered = threading.Event()
    release_worker = threading.Event()
    lock_plan = {
        'schema': ir2.SCHEMA,
        'id': 'lock-check',
        'revision': 1,
        'nodes': [{
            'id': 'm1',
            'operator_ref': ir2.OP_MEDIA,
            'depends_on': [],
            'spec': {'backend': 'comfyui', 'mode': 'preset', 'model': 'juggernaut-xl', 'prompt': 'x'},
        }],
    }
    lock_run = tmp_path / 'lock_run'
    eng.create_run(lock_plan, workspace_root=ws, run_dir=lock_run)

    def blocking_media(*, node_dir, **kw):
        lock_entered.set()
        assert release_worker.wait(timeout=5.0)
        out = node_dir / 'image_0.png'
        out.write_bytes(b'PNG')
        return {
            'status': 'SUCCEEDED', 'reason': None, 'receipt': {},
            'artifacts': {'image_0': {'path': str(out), 'rel_path': 'image_0.png', 'scope': 'run',
                                      'sha256': eng._sha256_file(out)[0], 'size_bytes': 3}},
        }

    worker = threading.Thread(target=eng.execute_run, args=(lock_run,), kwargs={'media_runner': blocking_media})
    worker.start()
    try:
        assert lock_entered.wait(timeout=5.0)
        with pytest.raises(ValueError, match='native_custody_has_active_writer'):
            eng.reconcile_node(lock_run, 'm1', resolution='reset')
        with pytest.raises(ValueError, match='native_custody_has_active_writer'):
            eng.execute_run(lock_run, media_runner=blocking_media)
    finally:
        release_worker.set()
        worker.join(timeout=5.0)

    # #5: Unverified process-tree cleanup marks command node UNKNOWN fail-closed.
    monkeypatch.setattr(eng, '_run_unsandboxed_managed', lambda *a, **kw: {
        'exit_code': None, 'timeout': True, 'output_limit': False, 'cleanup_verified': False,
        'isolation_violation': False, 'stdout': '', 'stderr': '', 'sandbox_backend': None,
    })
    unverified_run = tmp_path / 'unverified_run'
    eng.create_run({
        'schema': ir2.SCHEMA, 'id': 'unverified-cleanup', 'revision': 1,
        'nodes': [{'id': 'c1', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                   'spec': {'runtime': 'python', 'argv': ['-c', 'pass']}}],
    }, workspace_root=ws, run_dir=unverified_run)
    unv = eng.execute_run(unverified_run)
    assert unv['status'] == 'NEEDS_RECONCILIATION'
    assert unv['nodes']['c1']['status'] == 'UNKNOWN'
    assert unv['nodes']['c1']['reason'] == 'COMMAND_CLEANUP_UNVERIFIED'
    monkeypatch.undo()

    # #6, #7, #8: Real skill_procedure receipt['artifacts']['after_artifact'], per-epoch custody dirs,
    # and durable owner recovery when interrupted mid-RUNNING.
    (ws / 'assets').mkdir(exist_ok=True)
    (ws / 'assets/hero.px.js').write_text('// base\n', encoding='utf-8')
    skill_plan = {
        'schema': ir2.SCHEMA, 'id': 'skill-owner', 'revision': 1,
        'nodes': [{
            'id': 'draw',
            'operator_ref': ir2.OP_SKILL,
            'depends_on': [],
            'spec': {'procedure_id': 'pxl.scene_edit/v1', 'skill': 'pxl-pixel-art',
                     'target': 'assets/hero.px.js', 'prompt': 'Draw', 'mutating': True},
        }],
    }
    srun = tmp_path / 'skill_run'
    eng.create_run(skill_plan, workspace_root=ws, run_dir=srun, allow_write=True)
    seen_dirs: list[tuple[Path, bool]] = []

    def real_shape_skill(*, run_dir, resume, **kw):
        seen_dirs.append((run_dir, resume))
        shot = run_dir / 'rev_1_after.png'
        shot.write_bytes(b'PNG_AFTER')
        (run_dir / 'procedure_state.json').write_text(json.dumps({'status': 'ACCEPTED'}), encoding='utf-8')
        return {'status': 'ACCEPTED', 'artifacts': {'after_artifact': str(shot), 'baseline_artifact': None}}

    sdone = eng.execute_run(srun, skill_runner=real_shape_skill)
    assert sdone['status'] == 'COMPLETED'
    assert sdone['nodes']['draw']['artifacts']['artifact']['rel_path'] == 'procedure-e1/rev_1_after.png'

    # Simulate interrupted RUNNING after procedure_state.json already recorded ACCEPTED -> RECOVERABLE -> resume=True.
    sp = srun / eng.STATE_FILE
    st = json.loads(sp.read_text(encoding='utf-8'))
    st['nodes']['draw']['status'] = 'RUNNING'
    sp.write_text(json.dumps(st), encoding='utf-8')
    srec = eng.execute_run(srun, skill_runner=real_shape_skill)
    assert srec['status'] == 'COMPLETED'
    assert seen_dirs[-1] == (srun / 'nodes' / 'draw' / 'procedure-e1', True)

    # retry-node increments epoch -> allocates fresh procedure-e2 directory (no occupied-dir collision).
    eng.retry_node(srun, 'draw')
    sretry = eng.execute_run(srun, skill_runner=real_shape_skill)
    assert sretry['status'] == 'COMPLETED'
    assert seen_dirs[-1] == (srun / 'nodes' / 'draw' / 'procedure-e2', False)

    # #9: Work native_deployment string forwards via `deployment=` kwarg to work_run.run_work.
    from relay import work_run
    captured_work: dict = {}

    def fake_run_work(work_id, **kwargs):
        captured_work['work_id'] = work_id
        captured_work['kwargs'] = kwargs
        return {'status': 'SETTLED'}

    monkeypatch.setattr(work_run, 'run_work', fake_run_work)
    wrun = tmp_path / 'work_dep_run'
    eng.create_run({
        'schema': ir2.SCHEMA, 'id': 'work-dep', 'revision': 1,
        'nodes': [{'id': 'w1', 'operator_ref': ir2.OP_WORK, 'depends_on': [],
                   'spec': {'work_id': 'task-1', 'native_deployment': 'codex-cli'}}],
    }, workspace_root=ws, run_dir=wrun, allow_write=True)
    wdone = eng.execute_run(wrun)
    assert wdone['status'] == 'COMPLETED'
    assert captured_work['kwargs'].get('deployment') == 'codex-cli'
    assert 'native_deployment' not in captured_work['kwargs']

    # #10: Transitive ancestor artifact directories are included for sandboxed consumers.
    trans_plan = ir2.compile_workflow_v2({
        'schema': ir2.SCHEMA, 'id': 'trans-sandbox', 'revision': 1,
        'nodes': [
            {'id': 'src', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
             'spec': {'argv': ['tool']}, 'outputs': {'out': {'path': 'out.txt', 'scope': 'run'}}},
            {'id': 'gate', 'operator_ref': ir2.OP_HUMAN, 'depends_on': ['src'],
             'spec': {'prompt': 'Review', 'review_artifacts': ['{artifact:src.out}']}},
            {'id': 'consumer', 'operator_ref': ir2.OP_COMMAND, 'depends_on': ['gate'],
             'spec': {'runtime': 'python', 'argv': ['tool.py', '{artifact:src.out}'], 'sandbox': True}},
        ],
    })
    src_file = tmp_path / 'src_out' / 'out.txt'
    src_file.parent.mkdir()
    src_file.write_text('hello', encoding='utf-8')
    fake_state = {
        'nodes': {
            'src': {'status': 'SUCCEEDED', 'artifacts': {'out': {
                'path': str(src_file), 'sha256': eng._sha256_file(src_file)[0],
            }}},
            'gate': {'status': 'SUCCEEDED', 'artifacts': {}},
        }
    }
    dirs = eng._referenced_artifact_dirs(trans_plan['nodes'][2], fake_state)
    assert dirs == [src_file.parent.resolve()]


def test_retry_node_blocks_param_change_when_settled_node_outside_subgraph_depends_on_it(tmp_path):
    """Changing a shared run-level param via retry-node must fail closed if a settled sibling or upstream node used it."""
    ws = tmp_path / 'ws'
    ws.mkdir()
    (ws / 'write_seed.py').write_text(
        'import pathlib, sys\n'
        'out_dir, val = pathlib.Path(sys.argv[1]), sys.argv[2]\n'
        '(out_dir / "seed.txt").write_text(f"seed={val}\\n", encoding="utf-8")\n',
        encoding='utf-8',
    )

    # 1. Two independent branches both reading {param:seed}: retrying only branch_b with seed=77 must fail closed.
    shared_plan = {
        'schema': ir2.SCHEMA, 'id': 'shared-seed-branches', 'revision': 1,
        'params': {'seed': {'type': 'int', 'default': 1}},
        'nodes': [
            {
                'id': 'branch_a', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
            {
                'id': 'branch_b', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
        ],
    }
    run_shared = tmp_path / 'run_shared'
    eng.create_run(shared_plan, workspace_root=ws, run_dir=run_shared)
    done = eng.execute_run(run_shared)
    assert done['status'] == 'COMPLETED'
    assert (run_shared / 'nodes/branch_a/seed.txt').read_text(encoding='utf-8') == 'seed=1\n'
    assert (run_shared / 'nodes/branch_b/seed.txt').read_text(encoding='utf-8') == 'seed=1\n'

    with pytest.raises(ValueError, match=r'WORKFLOW_V2_RETRY_PARAM_CONFLICT.*seed.*branch_a \(SUCCEEDED\)'):
        eng.retry_node(run_shared, 'branch_b', param_overrides={'seed': 77})

    # State and params must remain untouched on conflict.
    after_refusal = eng.inspect_run(run_shared)
    assert after_refusal['params'] == {'seed': 1}
    assert after_refusal['nodes']['branch_a']['status'] == 'SUCCEEDED'
    assert after_refusal['nodes']['branch_b']['status'] == 'SUCCEEDED'
    assert (run_shared / 'nodes/branch_a/seed.txt').read_text(encoding='utf-8') == 'seed=1\n'

    # 2. Upstream node reading {param:seed} -> downstream node: retrying downstream with seed=77 must fail closed,
    #    while retrying upstream (which resets both) succeeds cleanly.
    chain_plan = {
        'schema': ir2.SCHEMA, 'id': 'chain-seed', 'revision': 1,
        'params': {'seed': {'type': 'int', 'default': 1}},
        'nodes': [
            {
                'id': 'upstream', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
            {
                'id': 'downstream', 'operator_ref': ir2.OP_COMMAND, 'depends_on': ['upstream'],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
        ],
    }
    run_chain = tmp_path / 'run_chain'
    eng.create_run(chain_plan, workspace_root=ws, run_dir=run_chain)
    assert eng.execute_run(run_chain)['status'] == 'COMPLETED'

    with pytest.raises(ValueError, match=r'WORKFLOW_V2_RETRY_PARAM_CONFLICT.*upstream \(SUCCEEDED\)'):
        eng.retry_node(run_chain, 'downstream', param_overrides={'seed': 77})

    retried = eng.retry_node(run_chain, 'upstream', param_overrides={'seed': 77})
    assert retried['reset_nodes'] == ['upstream', 'downstream']
    redone = eng.execute_run(run_chain)
    assert redone['status'] == 'COMPLETED'
    assert (run_chain / 'nodes/upstream/seed.txt').read_text(encoding='utf-8') == 'seed=77\n'
    assert (run_chain / 'nodes/downstream/seed.txt').read_text(encoding='utf-8') == 'seed=77\n'

    # 3. Separate per-branch parameters (seed_a vs seed_b) still allow targeted retry of branch_b only.
    split_plan = {
        'schema': ir2.SCHEMA, 'id': 'split-seed-branches', 'revision': 1,
        'params': {'seed_a': {'type': 'int', 'default': 1}, 'seed_b': {'type': 'int', 'default': 2}},
        'nodes': [
            {
                'id': 'branch_a', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed_a}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
            {
                'id': 'branch_b', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
                'spec': {'runtime': 'python', 'argv': ['write_seed.py', '{node_dir}', '{param:seed_b}']},
                'outputs': {'out': {'path': 'seed.txt', 'scope': 'run'}},
            },
        ],
    }
    run_split = tmp_path / 'run_split'
    eng.create_run(split_plan, workspace_root=ws, run_dir=run_split)
    assert eng.execute_run(run_split)['status'] == 'COMPLETED'
    res_split = eng.retry_node(run_split, 'branch_b', param_overrides={'seed_b': 77})
    assert res_split['reset_nodes'] == ['branch_b']
    done_split = eng.execute_run(run_split)
    assert done_split['status'] == 'COMPLETED'
    assert len(done_split['nodes']['branch_a']['attempts']) == 1
    assert len(done_split['nodes']['branch_b']['attempts']) == 2
    assert (run_split / 'nodes/branch_a/seed.txt').read_text(encoding='utf-8') == 'seed=1\n'
    assert (run_split / 'nodes/branch_b/seed.txt').read_text(encoding='utf-8') == 'seed=77\n'

    # 4. Output-path {param:...} references are also detected (Codex review finding).
    out_param_node = {
        'id': 'n_out', 'operator_ref': ir2.OP_COMMAND, 'depends_on': [],
        'spec': {'runtime': 'python', 'argv': ['-c', 'pass']},
        'outputs': {'art': {'path': '{param:variant}.txt', 'scope': 'run'}},
    }
    assert ir2.referenced_params(out_param_node) == {'variant'}
