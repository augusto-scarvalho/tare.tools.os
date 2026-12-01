"""FLOW-06 (second realization & simple JIT routing) qualification tests.

Verifies:
- Persisted `tare.tools/route-decision/1` receipt on `run.json` and `WORK_RUN.json` (zero secrets/endpoints),
  rendered cleanly in `tare status`/`run --format text`.
- Two distinct vendor/protocol realizations (`openai-chat` local vs `bedrock-converse` remote) settling the
  EXACT same Work (`work-one`) with identical external semantics (`SETTLED`, landed bytes, independent `run_id`
  and custody, zero shared/inherited vendor session).
- Policy/locality hard filter (`--local_only` / `execution_scope.only == 'local'`) without requiring benchmark data.
- Dependency removal test: removing the incumbent vendor lets `auto` JIT routing select the surviving realization
  and settle the Work end-to-end.
- Cross-vendor resume refusal (`WORK_RESUME_REUSES_ORIGINAL_EXECUTION_OPTIONS`) and verbatim `route_decision`
  preservation across `--resume` even after catalog mutation.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path
import subprocess
import sys

import pytest

pytest.importorskip("compute_plane.workspace", reason="the pinned Kernel package is not installed")

from compute_plane import native_models
import tare_ops
from relay import execution_scope, human_wait, native_routes, native_work_host, relay_mesh, work_console, work_run
from test_native_agent import deployment
from test_work_run import evidence, os_root


class DualProtocolClient:
    """Deterministic HTTP fixture supporting both local `openai-chat` and remote `bedrock-converse`."""

    def __init__(self, endpoint='http://fixture.test'):
        self.endpoint = endpoint
        self.generations = []
        self.protocols_seen = []

    def post(self, path, body, control):
        if path.endswith('/apply-template'):
            return {'prompt': 'fixture'}
        if path.endswith('/tokenize'):
            return {'tokens': list(range(120))}
        if path.endswith('/count-tokens'):
            return {'inputTokens': 500}

        self.generations.append((path, body))
        turn = len(self.generations)
        is_openai = path.endswith('/chat/completions')
        self.protocols_seen.append('openai-chat' if is_openai else 'bedrock-converse')

        if turn == 1:
            name, args = 'read', {'repository': 'repo-one', 'path': 'src/value.txt'}
        elif turn in (2, 4):
            name, args = 'verify', {'name': 'content-is-valid'}
        elif turn == 3:
            if is_openai:
                reads = [
                    json.loads(m['content'])
                    for m in body['messages']
                    if m.get('role') == 'tool'
                ]
            else:
                reads = [
                    json.loads(b['toolResult']['content'][0]['text'])
                    for m in body['messages']
                    for b in m['content']
                    if 'toolResult' in b
                ]
            sha = next(v['sha256'] for v in reads if 'sha256' in v)
            name, args = 'edit', {
                'repository': 'repo-one',
                'path': 'src/value.txt',
                'sha256': sha,
                'search': 'base',
                'replace': 'strict',
            }
        elif turn == 5:
            name, args = 'tare_deliver', {'summary': 'fixture changed and verified'}
        else:
            raise AssertionError(f'unexpected generation turn {turn}')

        if is_openai:
            return {
                'model': body.get('model') or 'qwen38',
                'choices': [{
                    'finish_reason': 'tool_calls',
                    'message': {
                        'role': 'assistant',
                        'content': None,
                        'tool_calls': [{
                            'id': f'call_{turn}',
                            'type': 'function',
                            'function': {'name': name, 'arguments': json.dumps(args)},
                        }],
                    },
                }],
                'usage': {'prompt_tokens': 500, 'completion_tokens': 20, 'total_tokens': 520},
            }
        return {
            'stopReason': 'tool_use',
            'output': {
                'message': {
                    'role': 'assistant',
                    'content': [{'toolUse': {'toolUseId': str(turn), 'name': name, 'input': args}}],
                },
            },
            'usage': {
                'inputTokens': 500,
                'outputTokens': 20,
                'cacheReadInputTokens': 0,
                'cacheWriteInputTokens': 0,
            },
        }


def _seed_isolated_work_workspace(base_dir: Path, monkeypatch):
    """Create a fresh isolated control root + git repo for `work-one`."""
    from test_work_run import _git
    root = base_dir / 'os'
    repo = base_dir / 'repo'
    (root / 'relay' / 'trains').mkdir(parents=True)
    (root / 'relay' / 'history').mkdir(parents=True)
    (root / 'relay' / 'round_table_roster.json').write_text(json.dumps({
        'models': {
            'qwen-3.8-27b': {
                'vendor': 'alibaba',
                'bias_domain': 'alibaba',
                'family': 'qwen',
                'runtime': {'native': 'qwen38', 'native-http': 'qwen38'},
            },
            'claude-sonnet': {
                'vendor': 'anthropic',
                'bias_domain': 'anthropic',
                'family': 'claude',
                'runtime': {'native': 'claude-sonnet', 'native-http': 'claude-sonnet'},
            },
        }
    }), encoding='utf-8')
    (repo / 'src').mkdir(parents=True)
    (repo / 'src' / 'value.txt').write_text('base\n', encoding='utf-8')
    (repo / 'check.py').write_text(
        "from pathlib import Path\nassert Path('src/value.txt').read_text() == 'strict\\n'\n",
        encoding='utf-8',
    )
    _git('init', '-b', 'main', cwd=repo)
    _git('config', 'user.email', 'test@example.com', cwd=repo)
    _git('config', 'user.name', 'Test', cwd=repo)
    _git('add', '.', cwd=repo)
    _git('commit', '-m', 'base', cwd=repo)
    graph = {
        'meta': {'schema': 'work-graph-poc/0.5'},
        'sources': {},
        'nodes': [{
            'id': 'work-one',
            'title': 'Update value to strict',
            'summary': 'Change src/value.txt from base to strict.',
            'kind': 'task',
            'cluster': 'test',
            'horizon': 'H0',
            'priority': 'P0',
            'criticality': 'HIGH',
            'work_status': 'planned',
            'admission_state': 'ADMITTED',
            'epistemic_status': 'CERTAIN',
            'authority_required': 'none',
            'confidence': {'score': 1},
            'bounded_contexts': [],
            'evidence_required': [],
            'exit_criteria': ['content-is-valid'],
            'repository_scopes': [{
                'repository': 'repo-one',
                'grounding_refs': [],
                'target_paths': ['src/value.txt'],
                'target_symbols': [],
            }],
            'source_refs': [],
            'source_details': [],
            'provenance': [],
            'source_claim_ids': [],
            'unlock_score': 0,
            'tags': [],
            'metrics': {
                'verification_checks': [
                    {'criterion': 'content-is-valid', 'command': [sys.executable, 'check.py']},
                ],
            },
            'notes': [],
            'items': [],
            'canonical_system': 'local',
            'canonical_id': 'work-one',
            'canonical_revision': 'r1',
            'observed_at': '2026-09-12T00:00:00Z',
            'projection_run_id': 'test',
            'staleness_state': 'FRESH',
            'readiness': {'operational_identity_required': True},
            'completion': {'status': 'NOT_DONE', 'dod_satisfied': False},
        }],
        'edges': [],
    }
    (root / 'work-graph.json').write_text(json.dumps(graph), encoding='utf-8')
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', root)
    monkeypatch.setattr(relay_mesh, 'RELAY_DIR', root / 'relay')
    monkeypatch.setattr(relay_mesh, 'TRAINS_DIR', root / 'relay' / 'trains')
    monkeypatch.setattr(relay_mesh, 'HISTORY_DIR', root / 'relay' / 'history')
    monkeypatch.setattr(relay_mesh, 'WORK_GRAPH_FILE', root / 'work-graph.json')
    monkeypatch.setattr(relay_mesh, 'materialize_admission_evidence', evidence)
    monkeypatch.setattr(native_work_host, 'plan_audit', lambda *a, **kw: {'verdict': 'ACCEPT', 'findings': []})
    return root, repo


def _make_profiles():
    local_prof = deployment('openai-chat', endpoint='http://127.0.0.1:8080/v1')
    local_prof.update(id='local-qwen', model='qwen-3.8-27b', cost_tier='free',
                      roles=['implementer', 'plan-auditor'], kind='primary')
    local_prof['native_profile']['model'] = 'qwen38'

    remote_prof = deployment('bedrock-converse', endpoint='https://bedrock-runtime.us-east-1.amazonaws.com')
    remote_prof.update(id='bedrock-claude', model='claude-sonnet', cost_tier='metered',
                       roles=['implementer', 'plan-auditor'], kind='primary')
    remote_prof['native_profile']['model'] = 'claude-sonnet'
    return local_prof, remote_prof


def test_two_distinct_realizations_settle_same_work_with_identical_external_semantics_and_route_decisions(
    tmp_path, monkeypatch, capsys
):
    local_prof, remote_prof = _make_profiles()
    receipts = []
    status_texts = []
    protocols_used = []

    for label, prof in (('realization-local', local_prof), ('realization-remote', remote_prof)):
        root, repo = _seed_isolated_work_workspace(tmp_path / label, monkeypatch)
        prof_path = root / f'{label}.json'
        prof_path.write_text(json.dumps(prof), encoding='utf-8')

        client = DualProtocolClient(endpoint=prof['native_profile']['endpoint'])

        class HttpFixture:
            def __new__(cls, *a, **kw):
                return client

        monkeypatch.setattr(native_models, 'NativeHttpClient', HttpFixture)
        code = tare_ops.main([
            'run', 'work-one', '--repo-root', str(repo),
            '--native-deployment', str(prof_path), '--format', 'json',
        ])
        out = capsys.readouterr().out
        assert code == 0, out
        receipt = json.loads(out)
        receipts.append(receipt)
        protocols_used.append(set(client.protocols_seen))
        assert (repo / 'src' / 'value.txt').read_text(encoding='utf-8') == 'strict\n'

        # Verify persisted run.json and status text rendering carry RouteDecision with zero endpoint/secret leaks.
        persisted = json.loads(work_run.receipt_path(receipt['run_id']).read_bytes())
        rd = persisted['route_decision']
        assert rd['schema'] == work_run.ROUTE_DECISION_SCHEMA
        assert rd['authority'] == 'NONE'
        assert rd['work_id'] == 'work-one'
        assert rd['attempt_id'] == receipt['run_id']
        assert '127.0.0.1' not in json.dumps(rd) and 'amazonaws.com' not in json.dumps(rd)

        assert tare_ops.main(['status', 'work-one', '--format', 'text']) == 0
        status_text = capsys.readouterr().out
        status_texts.append(status_text)
        assert f"Route decision: {prof['id']} ({prof['native_profile']['protocol']})" in status_text

    # Compare the two independent realizations side by side.
    r_local, r_remote = receipts
    assert r_local['status'] == r_remote['status'] == 'SETTLED'
    assert r_local['landing']['landed'] is True and r_remote['landing']['landed'] is True
    assert r_local['admission']['verdict'] == r_remote['admission']['verdict'] == 'ADMITTED'
    assert r_local['authority'] == r_remote['authority'] == 'NONE'
    # Independent attempt identities and distinct protocols/localities; zero shared session.
    assert r_local['run_id'] != r_remote['run_id']
    assert protocols_used == [{'openai-chat'}, {'bedrock-converse'}]
    assert r_local['route_decision']['selected']['deployment_id'] == 'local-qwen'
    assert r_local['route_decision']['selected']['protocol'] == 'openai-chat'
    assert r_local['route_decision']['policy_filter']['locality'] == 'local'
    assert r_remote['route_decision']['selected']['deployment_id'] == 'bedrock-claude'
    assert r_remote['route_decision']['selected']['protocol'] == 'bedrock-converse'
    assert r_remote['route_decision']['policy_filter']['locality'] == 'remote'


def test_policy_locality_hard_filter_and_missing_benchmark_routing(tmp_path, monkeypatch):
    _seed_isolated_work_workspace(tmp_path / 'policy-filter', monkeypatch)
    local_prof, remote_prof = _make_profiles()
    # Give remote a cheaper cost tier so only the locality hard filter excludes it.
    remote_prof['cost_tier'] = 'free'
    remote_prof['qualified'] = True
    local_prof['cost_tier'] = 'free'
    local_prof['qualified'] = True
    table = {'schema_version': 1, 'deployments': [copy.deepcopy(remote_prof), copy.deepcopy(local_prof)]}
    monkeypatch.setattr(native_routes, 'configured', lambda: copy.deepcopy(table))
    monkeypatch.setattr(native_routes, 'credential_available', lambda _: True)
    # Missing benchmark signals must not require a lab.
    from relay import model_signals
    monkeypatch.setattr(model_signals, 'reading', lambda: {})
    monkeypatch.setattr(model_signals, 'boards', lambda: {})

    with execution_scope.activated(execution_scope.Scope(only='local')):
        routes, selection = native_routes.ranked('implementer')
        assert [r['id'] for r in routes] == ['local-qwen']
        assert selection['generation_calls'] == 0
        local_row = next(c for c in selection['candidates'] if c['deployment'] == 'local-qwen')
        remote_row = next(c for c in selection['candidates'] if c['deployment'] == 'bedrock-claude')
        assert local_row['eligible'] is True and local_row['position'] == 1
        assert remote_row['eligible'] is False

    # With only remote routes under only='local', fail closed before starting any session.
    remote_only = {'schema_version': 1, 'deployments': [copy.deepcopy(remote_prof)]}
    monkeypatch.setattr(native_routes, 'configured', lambda: copy.deepcopy(remote_only))
    with execution_scope.activated(execution_scope.Scope(only='local')):
        routes_none, selection_none = native_routes.ranked('implementer')
        assert routes_none == []
        assert all(not c['eligible'] for c in selection_none['candidates'])


def test_dependency_removal_switches_to_surviving_realization_and_settles_same_work(
    tmp_path, monkeypatch, capsys
):
    root, repo = _seed_isolated_work_workspace(tmp_path / 'dep-removal', monkeypatch)
    _, remote_prof = _make_profiles()
    remote_prof['qualified'] = True
    # Incumbent `local-qwen` is completely removed from the route table; only `bedrock-claude` survives.
    surviving_table = {'schema_version': 1, 'deployments': [copy.deepcopy(remote_prof)]}
    monkeypatch.setattr(native_routes, 'configured', lambda: copy.deepcopy(surviving_table))
    monkeypatch.setattr(native_routes, 'credential_available', lambda _: True)

    client = DualProtocolClient(endpoint=remote_prof['native_profile']['endpoint'])

    class HttpFixture:
        def __new__(cls, *a, **kw):
            return client

    monkeypatch.setattr(native_models, 'NativeHttpClient', HttpFixture)
    code = tare_ops.main([
        'run', 'work-one', '--repo-root', str(repo),
        '--deployment', 'auto', '--format', 'json',
    ])
    out = capsys.readouterr().out
    assert code == 0, out
    receipt = json.loads(out)
    assert receipt['status'] == 'SETTLED'
    assert (repo / 'src' / 'value.txt').read_text(encoding='utf-8') == 'strict\n'
    rd = receipt['route_decision']
    assert rd['schema'] == work_run.ROUTE_DECISION_SCHEMA
    assert rd['requested'] == 'auto'
    assert rd['selected']['deployment_id'] == 'bedrock-claude'
    assert rd['selected']['protocol'] == 'bedrock-converse'
    assert any(c['deployment'] == 'bedrock-claude' and c['eligible'] for c in rd['candidates'])
    assert client.protocols_seen == ['bedrock-converse'] * 5


def test_cross_vendor_resume_refusal_and_route_decision_preservation_across_resume(
    tmp_path, monkeypatch, capsys
):
    root, repo = _seed_isolated_work_workspace(tmp_path / 'resume-guard', monkeypatch)
    local_prof, remote_prof = _make_profiles()
    local_path = root / 'local.json'
    remote_path = root / 'remote.json'
    local_path.write_text(json.dumps(local_prof), encoding='utf-8')
    remote_path.write_text(json.dumps(remote_prof), encoding='utf-8')

    client = DualProtocolClient(endpoint=local_prof['native_profile']['endpoint'])

    class HttpFixture:
        def __new__(cls, *a, **kw):
            return client

    monkeypatch.setattr(native_models, 'NativeHttpClient', HttpFixture)

    # Start with local realization and pause cleanly before implementation.
    code = tare_ops.main([
        'run', 'work-one', '--repo-root', str(repo),
        '--native-deployment', str(local_path),
        '--wait-before-implement', 'Confirm before running implementer?',
        '--format', 'json',
    ])
    paused = json.loads(capsys.readouterr().out)
    assert code == 0 and paused['status'] == 'WAITING_FOR_HUMAN'
    original_rd = paused['route_decision']
    assert original_rd['selected']['deployment_id'] == 'local-qwen'
    assert original_rd['selected']['protocol'] == 'openai-chat'

    # Attempting to resume under a different vendor/deployment must fail closed (no cross-vendor inheritance).
    bad_code = tare_ops.main([
        'run', 'work-one', '--resume', '--repo-root', str(repo),
        '--native-deployment', str(remote_path), '--format', 'json',
    ])
    bad_out = json.loads(capsys.readouterr().out)
    assert bad_code == 2
    assert 'WORK_RESUME_REUSES_ORIGINAL_EXECUTION_OPTIONS' in bad_out['error']

    # Approve the human wait and remove the local profile file from disk: --resume still reuses the frozen
    # origin and preserves the exact persisted RouteDecision without recomputing from the catalog.
    train_dir = work_run.train_dir_for('work-one')
    wait_state = human_wait.inspect(train_dir)
    human_wait.answer('work-one', wait_state['request_sha256'], 'approve', note='Proceed')
    local_path.unlink()

    resumed_code = tare_ops.main(['run', 'work-one', '--resume', '--repo-root', str(repo), '--format', 'json'])
    resumed = json.loads(capsys.readouterr().out)
    assert resumed_code == 0, resumed
    assert resumed['status'] == 'SETTLED'
    assert resumed['route_decision'] == original_rd
    assert (repo / 'src' / 'value.txt').read_text(encoding='utf-8') == 'strict\n'
