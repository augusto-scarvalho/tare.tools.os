"""Offline tests for declared file removals (`delete_paths`) and undeclared-deletion consent gating (#20)."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path
import sys
import threading
import time

import pytest
from textual.app import App

from relay import conversation_permissions, native_agent, native_artifacts, work_forms, work_units
from relay.execution_permission_panel import ExecutionPermissionPanel
from test_implement_unit import deployment, repository, setup  # noqa: F401


def _planner_payload(task_extra=None):
    task = {
        'key': 'remove-old',
        'title': 'Remove obsolete helper',
        'summary': 'Delete old.py and update caller',
        'cluster': 'core',
        'priority': 'P1',
        'criteria': ['old.py is deleted cleanly'],
        'target_paths': ['old.py'],
        'depends_on': [],
    }
    if task_extra:
        task.update(task_extra)
    return {
        'summary': 'Plan to remove old.py',
        'sources': [],
        'remaining': [],
        'steps': ['Delete old.py'],
        'criteria': ['old.py is gone'],
        'tasks': [task],
    }


def test_graph_task_delete_paths_preserves_digest_when_absent_and_lints_when_present(tmp_path):
    (tmp_path / 'old.py').write_text('x = 1\n', encoding='utf-8')
    without = native_artifacts.validate('planner', _planner_payload())
    assert 'delete_paths' not in without['tasks'][0]

    with_del = native_artifacts.validate('planner', _planner_payload({'delete_paths': ['old.py']}))
    assert with_del['tasks'][0]['delete_paths'] == ['old.py']

    cfg = {'repositories': {'repo': str(tmp_path)}, 'verifiers': {}, 'conversation_flow': True}
    ok_plan = {
        'units': [{'key': 'u1', 'title': 'Remove', 'target_paths': ['old.py'], 'delete_paths': ['old.py'],
                   'criteria': ['gone']}],
        'criteria': ['gone'],
    }
    assert work_forms.lint(cfg, ok_plan) == []

    bad_plan = {
        'units': [{'key': 'u1', 'title': 'Remove', 'target_paths': ['a.py'], 'delete_paths': ['old.py'],
                   'criteria': ['gone']}],
        'criteria': ['gone'],
    }
    problems = work_forms.lint(cfg, bad_plan)
    assert any('delete_paths entry old.py must also be covered by target_paths' in p for p in problems)


def test_plan_text_displays_declared_deletions(tmp_path):
    custody = tmp_path / 'session'
    art = custody / 'planning' / 'p1' / 'artifact.json'
    art.parent.mkdir(parents=True)
    raw = json.dumps({'payload': _planner_payload({'delete_paths': ['old.py']})}).encode('utf-8')
    art.write_bytes(raw)
    text = conversation_permissions.plan_text(custody, {
        'artifact': str(art),
        'plan': hashlib.sha256(raw).hexdigest(),
    })
    assert 'Deletions: old.py' in text


def test_undeclared_deletion_is_blocked_headless_and_gated_interactively_while_declared_deletion_applies(
        setup, tmp_path, monkeypatch):
    config, custody, root = setup
    (root / 'old.py').write_bytes(b'obsolete = True\n')
    repository(root)
    config.update(
        conversation_flow=True,
        writable={'repo': ['old.py']},
        verifiers={'check': {'repository': 'repo', 'argv': [sys.executable, '-B', '-c', 'assert True']}},
    )
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(tmp_path / 'storage'))
    monkeypatch.setattr(work_units, 'routes', lambda *a, **kw: iter([('worker', deployment())]))

    def deleting_worker(child, *args, **kwargs):
        (Path(child['repositories']['repo']) / 'old.py').unlink()
        return {'status': 'PROPOSED', 'model_calls': 1}

    monkeypatch.setattr(native_agent, 'run_session', deleting_worker)
    state = {'config': config, 'conversation_flow': True, 'deployment': deployment(),
             'limits': {'max_model_calls': 30}, 'deadline_utc': None}
    unit_undeclared = {'title': 'Edit old.py', 'target_paths': ['old.py'],
                       'criteria': ['Update old.py'], 'verifiers': ['check']}

    # 1) Headless / no confirm_deletions callback: fails closed BEFORE audit and leaves old.py intact.
    audits = []
    blocked = work_units.run_unit(
        custody, state, unit_undeclared, lambda: False,
        review=lambda *a: audits.append(a) or {'verdict': 'ACCEPT', 'sources': [], 'reference_sources': []},
    )
    assert blocked['verdict'] == 'NOT_VERIFIED' and not blocked.get('applied')
    assert blocked.get('undeclared_deletions') == ['old.py']
    assert audits == []  # stopped before paying for audit
    assert (root / 'old.py').exists()

    # 2) Interactive callback declines: fails closed BEFORE audit and leaves old.py intact.
    asked = []
    declined = work_units.run_unit(
        custody, state, unit_undeclared, lambda: False,
        review=lambda *a: audits.append(a) or {'verdict': 'ACCEPT', 'sources': [], 'reference_sources': []},
        confirm_deletions=lambda paths: asked.append(paths) or (False, 'user declined'),
    )
    assert declined['verdict'] == 'NOT_VERIFIED' and asked == [['old.py']] and audits == []
    assert (root / 'old.py').exists()

    # 3) Interactive callback explicitly approves: passes to audit (with marker) and applies deletion.
    seen_checks = []
    approved = work_units.run_unit(
        custody, {**state, 'operator_delivery_retry': True}, unit_undeclared, lambda: False,
        review=lambda tree, dep, unit, ch, checks: seen_checks.append(checks) or {
            'verdict': 'ACCEPT', 'sources': [], 'reference_sources': []},
        confirm_deletions=lambda paths: (True, 'user confirmed'),
    )
    assert approved['verdict'] == 'VERIFIED' and approved.get('applied') is True
    assert approved.get('undeclared_deletions_confirmed') == ['old.py']
    assert seen_checks and seen_checks[0].get('undeclared_deletions_confirmed') == ['old.py']
    assert not (root / 'old.py').exists()

    # 3b) Dotfile isolation: declaring 'env' in delete_paths must NEVER authorize deleting '.env'.
    (root / '.env').write_bytes(b'SECRET=1\n')
    repository(root)
    dot_config = {**config, 'writable': {'repo': ['env', '.env']}}
    dot_state = {**state, 'config': dot_config, 'operator_delivery_retry': True}
    monkeypatch.setattr(native_agent, 'run_session', lambda child, *a, **kw: (
        (Path(child['repositories']['repo']) / '.env').unlink(),
        {'status': 'PROPOSED', 'model_calls': 1},
    )[1])
    dot_blocked = work_units.run_unit(
        custody, dot_state,
        {'title': 'Remove env', 'target_paths': ['env', '.env'], 'delete_paths': ['env'],
         'criteria': ['clean'], 'verifiers': ['check']},
        lambda: False,
        review=lambda *a: {'verdict': 'ACCEPT', 'sources': [], 'reference_sources': []},
    )
    assert dot_blocked['verdict'] == 'NOT_VERIFIED' and dot_blocked.get('undeclared_deletions') == ['.env']
    assert (root / '.env').exists()
    monkeypatch.setattr(native_agent, 'run_session', deleting_worker)

    # 4) When old.py IS declared in delete_paths, no extra deletion prompt is needed.
    (root / 'old.py').write_bytes(b'obsolete = True\n')
    repository(root)
    unit_declared = {**unit_undeclared, 'delete_paths': ['old.py']}
    prompted_when_declared = []
    applied = work_units.run_unit(
        custody, {**state, 'operator_delivery_retry': True}, unit_declared, lambda: False,
        review=lambda *a: {'verdict': 'ACCEPT', 'sources': [], 'reference_sources': []},
        confirm_deletions=lambda paths: prompted_when_declared.append(paths) or (False, 'should not ask'),
    )
    assert applied['verdict'] == 'VERIFIED' and applied.get('applied') is True
    assert prompted_when_declared == []
    assert not (root / 'old.py').exists()


def test_deletion_permission_modal_starts_on_deny_and_roundtrips_answer(tmp_path):
    from tare_tools_agent_runtime import BindingRef, CancellationToken, ExecutionControl

    root = tmp_path / 'session'
    project = tmp_path / 'repo'
    project.mkdir()
    root.mkdir()
    control = ExecutionControl(BindingRef('w', 'b', 'owner', 1, 'tok'), CancellationToken(), time.monotonic() + 30)
    task = {'id': 't1', 'objective': 'Edit old.py', 'plan': {'sha256': 'a' * 64, 'unit': {'delete_paths': []}}}
    state = {'session_id': 'sess-del'}

    # Headless (directory=None) fails closed immediately without publishing a request.
    headless = conversation_permissions.deletion_permission(root, state, task, 'eff-0', project, control, None, 'inv-0')
    assert headless(['old.py'])[0] is False
    assert conversation_permissions.pending(root) is None

    # Interactive modal focuses #permission-deny by default and accepts only once/deny.
    interactive = conversation_permissions.deletion_permission(
        root, state, task, 'eff-1', project, control, tmp_path / 'perms', 'inv-1',
    )
    # Over-limit (>64) undeclared deletions fail closed without publishing a truncated prompt.
    too_many = interactive([f'f{i:03d}.py' for i in range(65)])
    assert too_many[0] is False and 'too many undeclared deletions' in too_many[1]
    assert conversation_permissions.pending(root) is None
    result_box = []
    worker = threading.Thread(target=lambda: result_box.append(interactive(['old.py'])), daemon=True)
    worker.start()

    deadline = time.monotonic() + 5
    req = None
    while time.monotonic() < deadline:
        req = conversation_permissions.pending(root)
        if req is not None:
            break
        time.sleep(0.02)
    assert req is not None and req['kind'] == 'deletions' and req['deletions']['paths'] == ['old.py']

    async def inspect_modal():
        class Harness(App):
            def on_mount(self):
                self.push_screen(ExecutionPermissionPanel(req))

        app = Harness()
        async with app.run_test(size=(100, 30)) as pilot:
            await pilot.pause()
            assert app.focused is not None and app.focused.id == 'permission-deny'

    asyncio.run(inspect_modal())

    with pytest.raises(ValueError, match='undeclared file deletion'):
        conversation_permissions.answer(
            root, req['id'], 'project', project=project, directory=tmp_path / 'perms', control_root=tmp_path,
        )
    conversation_permissions.answer(
        root, req['id'], 'deny', project=project, directory=tmp_path / 'perms', control_root=tmp_path,
    )
    worker.join(timeout=5)
    assert result_box == [(False, 'the user declined the undeclared deletion(s)')]
