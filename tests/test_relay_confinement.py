"""OS integration tests for #6 relay-confinement (TCP-04) and local-only fail-closed gating."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from relay import command_protection, execution_scope as scope, native_agent, project_permissions
from relay.console_backend import Selection


@pytest.mark.local_implementer_rule
def test_local_implementer_requires_both_command_and_file_confinement(monkeypatch):
    dep = {'id': 'local-dev', 'native_profile': {'endpoint': 'http://127.0.0.1:8080/v1'}}
    monkeypatch.setattr(command_protection, 'sandbox_available', lambda: True)
    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: None)
    monkeypatch.setattr(command_protection, 'no_file_sandbox_error', 'file_confinement_platform_unavailable')

    with pytest.raises(ValueError, match='Implementer file confinement is unavailable'):
        scope.unsandboxed_local(dep)
    with scope.activated(scope.Scope(only='local')):
        refusal = scope.local_only_unsandboxed()
        assert refusal is not None and 'Implementer file confinement is unavailable' in refusal

    # Once BOTH command sandbox and OS file confinement are available, local implementer is admitted.
    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: 'windows-lpac')
    monkeypatch.setattr(command_protection, 'no_file_sandbox_error', None)
    scope.unsandboxed_local(dep)
    with scope.activated(scope.Scope(only='local')):
        assert scope.local_only_unsandboxed() is None


def test_native_agent_refuses_disabling_file_confinement_for_local_implementer(tmp_path):
    from test_native_agent import Client, deployment

    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_bytes(b'x = 1\n')
    custody = tmp_path / 'custody'
    config = {
        'schema': 'tare.tools/native-agent-config/1',
        'role': 'implementer',
        'repositories': {'repo': str(repo)},
        'writable': {'repo': ['a.py']},
        'verifiers': {},
        'index_states': {},
        'file_confinement': False,
        'specgraph_edit_context': False,
    }
    client = Client(steps=[('tare_deliver', {'summary': 'Done.'})])
    with pytest.raises(ValueError, match='local_implementer_requires_file_confinement'):
        native_agent.run_session(
            config, deployment(endpoint='http://127.0.0.1:8080'), custody, 'Update a.py.',
            client=client, local_counter=client,
        )
    assert not client.calls


def test_permissions_view_surfaces_active_implementer_file_confinement(tmp_path, monkeypatch):
    root = tmp_path / 'project'
    root.mkdir()
    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: 'windows-lpac')
    view = project_permissions.permissions_view(
        tmp_path / 'prefs', root, tmp_path / 'control',
        pending=Selection(str(root), role='implementer', write_paths=['.']),
    )
    assert 'Implementer file confinement: active (windows-lpac)' in view['effective_text']


def test_native_agent_implementer_runs_file_tools_in_live_os_confinement_and_records_receipt(tmp_path, monkeypatch):
    from compute_plane.file_confinement import require_file_confinement_support
    from test_native_agent import Client, deployment

    try:
        backend = require_file_confinement_support('auto')
    except OSError:
        pytest.skip('OS file confinement backend unavailable on this host')

    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: backend)
    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_bytes(b'value = 1\n')
    (repo / '.env').write_bytes(b'SECRET=do-not-read\n')
    custody = tmp_path / 'custody'

    config = {
        'schema': 'tare.tools/native-agent-config/1',
        'role': 'implementer',
        'repositories': {'repo': str(repo)},
        'writable': {'repo': ['a.py']},
        'verifiers': {},
        'index_states': {},
        'capabilities': ['read', 'edit', 'list'],
        'specgraph_edit_context': False,
    }
    import hashlib
    sha1 = hashlib.sha256(b'value = 1\n').hexdigest()
    client = Client(steps=[
        ('read', {'repository': 'repo', 'path': 'a.py'}),
        ('read', {'repository': 'repo', 'path': '.env'}),
        ('edit', {'repository': 'repo', 'path': 'a.py', 'sha256': sha1,
                  'changes': [{'search': 'value = 1', 'replace': 'value = 2'}]}),
        ('tare_deliver', {'summary': 'Updated a.py inside OS confinement.'}),
    ])
    result = native_agent.run_session(config, deployment(), custody, 'Update a.py.', client=client, local_counter=client)
    assert result['status'] == 'PROPOSED'
    assert (repo / 'a.py').read_bytes() == b'value = 2\n'

    saved = json.loads((custody / 'native-agent.json').read_text(encoding='utf-8'))
    fc_rec = saved.get('file_confinement')
    assert fc_rec is not None
    assert fc_rec['schema'] == 'tare.tools/file-confinement-receipt/1'
    assert fc_rec['backend'] == backend
    assert fc_rec['operations'] >= 2
    assert saved['invocations'][-1]['file_confinement']['backend'] == backend


def test_work_graph_marks_relay_confinement_and_tcp04_done():
    wg_path = Path(__file__).resolve().parents[1] / 'work-graph.json'
    wg = json.loads(wg_path.read_text(encoding='utf-8'))
    by_id = {n['id']: n for n in wg['nodes']}
    for node_id in ('relay-confinement', 'tcp04'):
        node = by_id[node_id]
        assert node['work_status'] == 'done'
        assert node['completion']['status'] == 'DONE'
        assert node['completion']['dod_satisfied'] is True
        assert node['completion']['residuals'] == []


def test_secret_aware_file_confinement_blocks_env_even_with_cachedir_tag_or_pyvenv_cfg(tmp_path):
    from compute_plane.file_confinement import require_file_confinement_support

    try:
        backend = require_file_confinement_support('auto')
    except OSError:
        pytest.skip('OS file confinement backend unavailable on this host')

    repo = tmp_path / 'repo'
    scratch = tmp_path / 'scratch'
    (repo / 'app').mkdir(parents=True)
    scratch.mkdir()
    # Even if an implementer drops CACHEDIR.TAG or pyvenv.cfg in app/, app/.env stays denied.
    (repo / 'app' / 'CACHEDIR.TAG').write_text('Signature: 8a477f597d28d172789f06886806bc55\n', encoding='utf-8')
    (repo / 'app' / 'pyvenv.cfg').write_text('home = /usr/bin\n', encoding='utf-8')
    (repo / 'app' / '.env').write_bytes(b'SECRET=hidden\n')
    (repo / 'app' / 'ok.py').write_bytes(b'x = 1\n')

    config = {'repositories': {'repo': str(repo)}, 'writable': {'repo': ['app']}}
    with command_protection.implementer_file_confinement(config, scratch, backend=backend) as fc:
        assert fc.read_file('repo', 'app/ok.py') == b'x = 1\n'
        assert fc.is_denied(repo / 'app' / '.env') is True
        with pytest.raises(ValueError, match='repository_path_denied'):
            fc.read_file('repo', 'app/.env')


def test_folder_tools_inherits_file_confinement_secret_denial_for_ancestor_grants(tmp_path):
    from tare_tools_agent_runtime import BindingRef, CancellationToken, EffectRequest, ExecutionControl, ToolCall
    from compute_plane.native_capabilities import NativeCapabilities
    from relay.folder_access import FolderTools, grant

    parent = tmp_path / 'workspace'
    repo = parent / 'repo'
    scratch = tmp_path / 'scratch'
    custody = tmp_path / 'custody'
    grants_file = tmp_path / 'grants.json'
    repo.mkdir(parents=True)
    scratch.mkdir()
    custody.mkdir()
    (repo / '.env').write_bytes(b'API_KEY=secret\n')
    (repo / 'notes.txt').write_bytes(b'public\n')
    grant(grants_file, str(parent))

    ctrl = ExecutionControl(
        binding=BindingRef('w1', 'b1', 'o1', 1, 't1'),
        cancellation=CancellationToken(),
        deadline_monotonic=1e12,
    )
    base = NativeCapabilities(
        session_id='s1', binding=ctrl.binding, repositories={'repo': str(repo)},
        writable={'repo': ['notes.txt']}, verifiers={}, scratch_root=scratch,
        role='implementer', capabilities=['read', 'list'], specgraph_edit_context=False,
    )
    ft = FolderTools(
        base, {'repositories': {'repo': str(repo)}, 'folder_access': {'grants': str(grants_file)}},
        custody, denied_check=lambda p: Path(p).name == '.env',
    )
    ok_res = ft.execute(EffectRequest('s1', 'e1', ToolCall('e1', 'folder_read', json.dumps({
        'folder': str(parent), 'path': 'repo/notes.txt',
    }))), ctrl)
    assert ok_res.status == 'succeeded'

    denied_res = ft.execute(EffectRequest('s1', 'e2', ToolCall('e2', 'folder_read', json.dumps({
        'folder': str(parent), 'path': 'repo/.env',
    }))), ctrl)
    assert denied_res.status == 'refused'
    assert 'repository_path_denied' in denied_res.output_json


@pytest.mark.local_implementer_rule
def test_local_implementer_continuation_fails_closed_without_file_confinement(tmp_path, monkeypatch):
    from test_native_agent import Client, deployment

    repo = tmp_path / 'repo'
    repo.mkdir()
    (repo / 'a.py').write_bytes(b'x = 1\n')
    custody = tmp_path / 'custody'
    config = {
        'schema': 'tare.tools/native-agent-config/1',
        'role': 'implementer',
        'repositories': {'repo': str(repo)},
        'writable': {'repo': ['a.py']},
        'verifiers': {},
        'index_states': {},
        'specgraph_edit_context': False,
    }
    # Start a saved session while sandbox is available (bypassing live backend via stub).
    monkeypatch.setattr(command_protection, 'sandbox_available', lambda: True)
    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: 'windows-lpac')
    monkeypatch.setattr(native_agent, 'run_session', native_agent.run_session)
    # Seed a saved native-agent.json as a continuation target with a local deployment.
    custody.mkdir()
    (custody / 'native-agent.json').write_text(json.dumps({
        'schema': 'tare.tools/native-agent-state/1',
        'session_id': 's-cont',
        'config': config,
        'deployment': deployment(endpoint='http://127.0.0.1:8080'),
        'limits': {'max_model_calls': 4, 'max_seconds': 60},
        'budget': {'max_model_calls': 4, 'max_tool_calls': 8, 'max_wall_seconds': 60, 'max_no_progress_turns': 3},
        'context_policy': {'trigger_limit': 24000, 'target_limit': 12000, 'keep_recent_records': 4, 'max_summary_tokens': 512},
        'project_instructions': [],
        'invocations': [],
        'deadline_utc': 9999999999.0,
    }), encoding='utf-8')
    # Now drop file confinement -> resuming via run_session(None, None, custody) must fail closed!
    monkeypatch.setattr(command_protection, 'file_sandbox_available', lambda: None)
    monkeypatch.setattr(command_protection, 'no_file_sandbox_error', 'file_confinement_unavailable')
    client = Client(steps=[('tare_deliver', {'summary': 'Should not run.'})])
    with pytest.raises(ValueError, match='Implementer file confinement is unavailable'):
        native_agent.run_session(None, None, custody, resume=True, follow_up='Continue.', message_id='m2',
                                 client=client, local_counter=client)
    assert not client.calls

