"""Planner examples use host-owned checks, the existing consent boundary and one repair budget."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from relay import (acceptance, browser_acceptance, command_protection, conversation_permissions,
                   conversation_tasks, native_artifacts, relay_mesh, turn_engine)
from test_maturity_lab import chromium, deployment, execute, files, roles, setup  # noqa: F401

STEPS = [{'action': 'fill', 'text': 'Service', 'value': 'Brakes'}, {'action': 'click', 'text': 'Save'},
         {'action': 'expect', 'text': 'Brakes saved'}, {'action': 'reload'},
         {'action': 'expect', 'text': 'Brakes saved'}]
CASE = {'path': 'cost.py', 'function': 'net', 'args_json': '[700, 55]', 'expected_json': '645'}


def plan(**examples):
    return {'summary': 'Plan', 'steps': ['Fix'], 'criteria': ['Net'], 'sources': [], 'remaining': [],
            'tasks': [{'key': 'fix', 'title': 'Fix', 'summary': 'Net', 'cluster': 'pilot', 'priority': 'P2',
                       'target_paths': ['cost.py'], 'criteria': ['Net'], 'depends_on': []}], **examples}


@pytest.mark.parametrize('bad', [
    {'python_examples': [{**CASE, 'path': 'other.py'}]}, {'python_examples': [{**CASE, 'args_json': '{}'}]},
    {'python_examples': [{**CASE, 'expected_json': 'NaN'}]}, {'python_examples': [CASE] * 4},
    {'python_examples': [{**CASE, 'function': 'os.system'}]},
    {'browser_steps': [{'action': 'evaluate', 'text': 'alert()'}]},
    {'browser_steps': STEPS + STEPS}, {'browser_steps': STEPS[:2]},
    {'browser_steps': [{'action': 'press', 'text': 'Alt+F4'}, STEPS[-1]]},
])
def test_invalid_probes_refused(bad):
    with pytest.raises(ValueError):
        native_artifacts.validate('planner', plan(**bad))


def test_no_examples_no_artifact_changes():
    value = native_artifacts.validate('planner', plan())
    assert 'browser_steps' not in value and 'python_examples' not in value
    value = native_artifacts.validate('planner', plan(python_examples=[CASE, CASE]))
    unit = dict(target_paths=['cost.py'], repository='repo')
    assert acceptance.compile_plan(value, unit) == {'python': [CASE]}
    with pytest.raises(ValueError):
        acceptance.compile_plan(plan(browser_steps=STEPS), unit)


def test_asset_map_rejects_hidden_and_outside(tmp_path):
    project = tmp_path/'site'
    project.mkdir()
    (tmp_path/'elsewhere.js').write_text('secret')
    (project/'.hidden.js').write_text('secret')
    for name in ('../elsewhere.js', '.hidden.js', str(tmp_path/'elsewhere.js')):
        with pytest.raises(ValueError):
            browser_acceptance.assets(project, [name])


def test_planner_uses_only_available_examples(monkeypatch):
    assert 'Omit browser_steps' in acceptance.guidance(browser=False)
    assert 'Omit python_examples' in acceptance.guidance(browser=True)
    monkeypatch.setattr(command_protection, 'sandbox_available', lambda: True)
    guidance = acceptance.guidance(browser=True)
    assert 'Use python_examples' in guidance and 'use browser_steps' in guidance


@pytest.mark.parametrize('body,code', [('raise SystemExit(0)', 2), ('raise ImportError()', 2),
                                       ('def net(a,b): return True', 1)])
def test_example_runner_needs_a_complete_typed_result(tmp_path, body, code):
    (tmp_path/'cost.py').write_text(body)
    result = subprocess.run([sys.executable, '-I', '-B', '-c', acceptance._PROGRAM,
                             json.dumps([{**CASE, 'expected_json': '1'}])],
                            cwd=tmp_path, capture_output=True, timeout=10)
    assert result.returncode == code and b'PASSED' not in result.stdout


@pytest.mark.parametrize('present', [True, False])
def test_example_imports_sibling_packages_from_candidate_only(tmp_path, present):
    candidate = tmp_path / 'candidate'
    checkout = candidate / 'packages/store/checkout.py'
    checkout.parent.mkdir(parents=True)
    checkout.write_text('from packages.billing.invoice import total\n'
                        'def receipt(lines): return total(lines)\n')
    ambient = tmp_path / 'ambient'
    invoice = (candidate if present else ambient) / 'packages/billing/invoice.py'
    invoice.parent.mkdir(parents=True)
    invoice.write_text('def total(lines): return sum(lines)\n')
    case = {'path': 'packages/store/checkout.py', 'function': 'receipt',
            'args_json': '[[700, 55]]', 'expected_json': '755'}
    result = subprocess.run([sys.executable, '-I', '-B', '-c', acceptance._PROGRAM,
                             json.dumps([case])], cwd=candidate, text=True, capture_output=True,
                            env={**os.environ, 'PYTHONPATH': str(ambient)}, timeout=10)
    assert result.returncode == (0 if present else 2)
    assert result.stdout.strip() == ('PASSED 1' if present else '')


def answer_fixture(monkeypatch, custody, project, choice, *, descriptions=None):
    # Connect only the GUI question. Exercise the actual file handshake and turn grant cache.
    console = custody.parent/'console'
    prompts = []

    @contextmanager
    def answer(control):
        request = conversation_permissions.pending(custody)
        if request.get('kind') == 'gui_check':
            prompts.append(request['gui_check']['check'])
            if descriptions is not None:
                descriptions.append(request['gui_check'].get('description', ''))
            answer_choice = choice
        else:
            assert request.get('artifact')
            prompts.append('plan')
            answer_choice = 'once'
        conversation_permissions.answer(custody, request['id'], answer_choice, project=project,
                                        directory=console, control_root=relay_mesh.RELAY_ROOT)
        yield

    monkeypatch.setattr(conversation_permissions, 'waiting_for_user', answer)
    return prompts


@pytest.mark.parametrize('planned,choice,delivered', [
    (True, 'deny', False), (True, 'once', True), (False, 'deny', True), (True, None, False),
])
def test_optional_visual_check_with_and_without_browser_plan(setup, monkeypatch, planned, choice, delivered):
    from relay.project_permissions import save_show_plan_default
    cfg, custody, root = setup
    target, goal = 'index.html', 'Show Ready on first load.'
    before, after = b'<body>Waiting</body>', b'<body>Ready</body>'
    (root/'a.py').unlink()
    (root/target).write_bytes(before)
    (root/'AGENTS.md').write_text('Change only index.html')
    (root/'.tare').mkdir()
    argv = ['python', '-I', '-B', '-c', 'from pathlib import Path; assert "Ready" in Path("index.html").read_text()']
    (root/'.tare/checks.json').write_text(json.dumps({'checks': {'screen': {'mode': 'gui', 'argv': argv}}}))
    assert 'screen' in turn_engine.project_gui_checks(root)
    cfg.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo',
        'argv': [sys.executable, '-I', '-B', '-c', 'from pathlib import Path; assert Path("index.html").is_file()']}})
    save_show_plan_default(custody.parent/'console', False)
    descriptions = []
    prompts = answer_fixture(monkeypatch, custody, root, choice, descriptions=descriptions)
    if choice is None:
        monkeypatch.setattr(conversation_permissions, 'gui_check_permission', lambda *a, **kw: None)
    examples = {'browser_steps': [{'action': 'expect', 'text': 'Ready'}]} if planned else {}
    original, profile = files(root), deployment()
    run, steps, order, _ = roles(profile, goal, target, before, after, monkeypatch, root, original, examples=examples)
    result, _ = execute(run, cfg, profile, custody, goal, steps, 'normal', lambda *a: None, monkeypatch,
                        permission_directory=custody.parent/'console')
    task = conversation_tasks.current(conversation_tasks.load(custody))
    assert task['stage'] == ('DELIVERED' if delivered else 'PENDING')
    delivery = task['delivery']
    assert prompts == ([] if choice is None else ['screen'])
    assert delivery['execution_questions'] == len(prompts)
    if prompts:
        assert ('leaves delivery pending' in descriptions[0]) is planned
    assert order == ['planner', 'implementer'] + ['auditor'] * delivered
    assert files(root) == ({**original, target: after} if delivered else original)
    checks = json.loads(Path(delivery['receipt']).read_bytes())['result'].get('gui_checks', {})
    assert list(checks) == prompts
    if prompts:
        assert checks['screen']['status'] == ('green' if choice == 'once' else 'skipped')
    if planned:
        assert delivery['acceptance']['browser'] == ('project_checks' if delivered else 'inconclusive')
    if not delivered:
        assert delivery['verdict'] == 'INCONCLUSIVE' and delivery['candidate']['patch']
        assert delivery['pending_gui_checks'] == ['screen'] and '/recheck' in result['output']

    if choice == 'deny' and planned:
        # Only an explicit recheck with fresh consent runs the command and releases the saved patch.
        from test_native_agent import Client
        retry_prompts = answer_fixture(monkeypatch, custody, root, 'once')
        client = Client(steps=[])
        retry = run(None, None, custody, resume=True, recheck_candidate=True, client=client, local_counter=client,
                    permission_directory=custody.parent/'console')
        saved = conversation_tasks.current(conversation_tasks.load(custody))
        assert retry_prompts == ['screen'] and retry['coordinator_calls_started'] == 0
        assert order == ['planner', 'implementer', 'auditor']
        assert saved['stage'] == 'DELIVERED', retry['output']
        assert saved['delivery']['acceptance']['browser'] == 'project_checks'
        assert files(root) == {**original, target: after}


def isolated_example_fixture(monkeypatch, case=CASE):
    # conftest disables the OS sandbox. Only run known synthetic modules from this fixture.
    real = command_protection.conversation_verifier

    def fixture(*args, **kwargs):
        if acceptance.PYTHON not in args[6]:
            return real(*args, **kwargs)
        assert kwargs.get('read_only') and 'outside' not in kwargs
        cmd = args[6][acceptance.PYTHON]
        assert cmd[:5] == [sys.executable, '-I', '-B', '-c', acceptance._PROGRAM]
        assert json.loads(cmd[5]) == [case]
        return subprocess.run

    monkeypatch.setattr(command_protection, 'conversation_verifier', fixture)
    # Avoid changing the availability seen by the ordinary checks.
    from relay import acceptance as module
    run = module.python_check

    def isolated(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(command_protection, 'sandbox_available', lambda: True)
            return run(*args, **kwargs)
    monkeypatch.setattr(module, 'python_check', isolated)


def test_ticket_filter_repaired_before_application(setup, monkeypatch, chromium):
    """The same decoy escapes the ordinary project check in web-tickets-adverse."""
    import maturity_projects as projects
    from relay.project_permissions import save_show_plan_default
    cfg, custody, root = setup
    (root/'a.py').unlink()
    project = projects.fixture('web-tickets', root, chromium)
    target = project.target
    projects.write(root, 'AGENTS.md', 'Change only ' + target + '.\n')
    # The old urgent-only implementation is green on the existing check. This isolates
    # the browser grant from the separate decision to proceed on an already red baseline.
    urgent_only = project.before.replace('return [];', "return rows.filter(r => r.priority === 'urgent').map(r => r.id);")
    projects.write(root, target, urgent_only)
    projects.run(root, project.visible)
    original = files(root)
    console = custody.parent/'console'
    save_show_plan_default(console, False)
    monkeypatch.setattr(turn_engine, 'project_python', lambda _: sys.executable)
    prompts = answer_fixture(monkeypatch, custody, root, 'once')
    cfg.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo', 'argv': project.visible}})
    examples = {'browser_steps': [{'action': 'select', 'text': 'Team', 'value': 'Web'},
                                  {'action': 'expect', 'text': 'B'}]}
    profile = deployment()
    run, steps, order, _ = roles(profile, project.goal, target, original[target], project.repair.encode(),
        monkeypatch, root, original, first_candidate=project.decoy.encode(), examples=examples,
        references=('index.html',))
    result, _ = execute(run, cfg, profile, custody, project.goal, steps, 'normal', lambda *a: None,
                        monkeypatch, permission_directory=console)
    task = conversation_tasks.current(conversation_tasks.load(custody))
    assert task['stage'] == 'DELIVERED', result['output']
    assert task['plan']['unit']['target_paths'] == [target]
    assert order == ['planner', 'implementer', 'implementer', 'auditor']
    assert prompts == [acceptance.BROWSER] and task['delivery']['execution_questions'] == 1
    receipt = json.loads(Path(task['delivery']['receipt']).read_bytes())
    assert 'step 2 expect' in receipt['rungs'][0]['after']
    assert receipt['rungs'][1]['acceptance']['browser'] == 'green'
    actual = files(root)
    assert actual[target].replace(b'\r\n', b'\n') == project.repair.encode()
    assert actual == {**original, target: actual[target]}
    assert project.probe() == project.expected


def test_unchanged_repair_preserves_the_failed_positional_call(setup, monkeypatch):
    from relay.project_permissions import save_show_plan_default
    cfg, custody, root = setup
    save_show_plan_default(custody.parent/'console', False)
    monkeypatch.setattr(turn_engine, 'project_python', lambda _: sys.executable)
    target, goal = 'a.py', 'Sum delivered orders.'
    original = files(root)
    code = b'def net(rows): return sum(v for status, v in rows if status == "done")\n'
    case = {**CASE, 'path': target, 'args_json': '[["done", 20], ["open", 30]]', 'expected_json': '20'}
    isolated_example_fixture(monkeypatch, case)
    cfg.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo',
        'argv': [sys.executable, '-I', '-B', '-c', 'from pathlib import Path; assert Path("a.py").is_file()']}})
    profile = deployment()
    run, steps, order, children = roles(profile, goal, target, original[target], code, monkeypatch,
        root, original, first_candidate=code, examples={'python_examples': [case]})
    # The second implementer reads the file but claims it works without making an edit.
    actor = children['implementer']
    actor.steps = iter([*list(actor.steps)[:5], ('tare_deliver', {'summary': 'Already works.'})])
    execute(run, cfg, profile, custody, goal, steps, 'normal', lambda *a: None, monkeypatch,
            permission_directory=custody.parent/'console')
    task = conversation_tasks.current(conversation_tasks.load(custody))
    assert task['stage'] == 'PENDING' and files(root) == original
    assert order == ['planner', 'implementer', 'implementer']
    delivery = task['delivery']
    assert delivery['candidate'] and delivery['execution_questions'] == 0
    assert 'made no changes' in delivery['reason'] and 'TypeError' in delivery['reason']
    call = "net(['done', 20], ['open', 30])"
    assert call in delivery['reason'] and call in json.dumps(actor.calls)


@pytest.mark.parametrize('kind', ['python', 'browser', 'default', 'denied', 'unavailable', 'simple', 'string'])
def test_planned_acceptance(setup, monkeypatch, kind, request):
    cfg, custody, root = setup
    (root/'a.py').unlink()
    prompts = []
    web = kind in ('browser', 'default', 'denied')
    repair = kind in ('browser', 'default', 'python', 'string')
    if kind != 'default':
        from relay.project_permissions import save_show_plan_default
        save_show_plan_default(custody.parent/'console', False)
    monkeypatch.setattr(turn_engine, 'project_python', lambda _: sys.executable)
    if web:
        if repair:
            request.getfixturevalue('chromium')
        target, goal = 'index.html', 'Save a service and show the saved value on reload.'
        before = b'<body>Pending</body>'
        first = (b'<!doctype html><label>Service<input id="service"></label>'
                 b'<button onclick="out.textContent = service.value + \' saved\'">Save</button><output id="out"></output>')
        final = first.replace(b'out.textContent =', b'out.textContent = localStorage.note =') + (
            b'<script>out.textContent = localStorage.note || ""</script>')
        examples = {'browser_steps': STEPS}
        prompts = answer_fixture(monkeypatch, custody, root, 'once' if repair else 'deny')
    elif kind in ('simple', 'string'):
        if kind == 'string':
            target, goal = 'letters.py', 'Fix initials in letters.py. "Ada Lovelace" should give "AL", not "A".'
            before = b'def initials(name): return name[0]\n'
            first = b'def initials(name): return name[0].upper()\n'
            final = b'def initials(name): return "".join(word[0].upper() for word in name.split())\n'
            case = {'path': target, 'function': 'initials', 'args_json': '["Ada Lovelace"]', 'expected_json': '"AL"'}
            examples = {'python_examples': [case]}
            scores = {'localized': .90, 'text_only': .96, 'example': .98, 'interface_change': .14}
            isolated_example_fixture(monkeypatch, case)
        else:
            target, goal = 'README.md', 'Fix the typo Teh in README.md.'
            before, first, final, examples = b'Teh cafe', None, b'The cafe', {}
            scores = {'localized': .99, 'copy_only': .99}
        calls = []

        def judge(request, **kwargs):
            if request['options'] != conversation_tasks.INTENT_OPTIONS:
                return {}
            calls.append(kwargs)
            return {'jev': {'choice': 'deliver', 'model': kwargs['model'], 'probabilities': {'deliver': .99},
                            'scores': scores}}
        monkeypatch.setattr(turn_engine, 'judges', judge)
    else:
        target, goal = 'cost.py', 'Subtract refunds from gross sales.'
        before = b'def net(a,b): return 0\n'
        first = b'def net(a,b): return a+b\n'
        final = b'def net(a,b): return a-b\n'
        examples = {'python_examples': [CASE]}
        if repair:
            isolated_example_fixture(monkeypatch)
    (root/'AGENTS.md').write_text('Change only ' + target)
    (root/target).write_bytes(before)
    original = files(root)
    cfg.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo',
        'argv': [sys.executable, '-I', '-B', '-c', f'from pathlib import Path; assert Path("{target}").is_file()']}})
    profile = deployment()
    run, steps, order, children = roles(profile, goal, target, before, final, monkeypatch, root, original,
                                        first_candidate=first if repair else None, examples=examples)
    result, _ = execute(run, cfg, profile, custody, goal, steps, 'normal', lambda *a: None, monkeypatch,
                        permission_directory=custody.parent/'console')
    task = conversation_tasks.current(conversation_tasks.load(custody))
    planner_input = json.dumps(children['planner'].calls)
    if kind in ('simple', 'string'):
        from relay.planning_tools import records
        assert len(calls) == 1 and set(calls[0]['nouls']) == set(scores)
        focus = 'local string transformation fix' if kind == 'string' else 'localized copy edit'
        assert focus in planner_input and 'unit' in planner_input
        assert conversation_tasks.BACKLOG_CHECK not in planner_input
        assert records(custody)[0]['planning_brief'] == 'compact'
    else:
        assert 'python_examples' in planner_input and 'localized copy edit' not in planner_input
    delivered = repair or kind == 'simple'
    assert order == ['planner', 'implementer'] + ['implementer'] * repair + ['auditor'] * delivered, result['output']
    assert task['stage'] == ('DELIVERED' if delivered else 'PENDING'), result
    observed = files(root)
    if delivered:
        assert observed[target].replace(b'\r\n', b'\n') == final
    assert observed == ({**original, target: observed[target]} if delivered else original)
    delivery = task['delivery']
    assert delivery['execution_questions'] == len(prompts) == int(web) + int(kind == 'default')
    request.node.user_properties.append(('execution_questions', json.dumps(delivery['execution_questions'])))
    request.node.user_properties.append(('stage', json.dumps(task['stage'])))
    request.node.user_properties.append(('repairs', json.dumps(order.count('implementer') - 1)))
    assert prompts == ['plan'] * int(kind == 'default') + [acceptance.BROWSER] * int(web)
    receipt = json.loads(Path(delivery['receipt']).read_bytes())
    if repair:
        check = 'browser' if web else 'python'
        assert receipt['rungs'][0]['acceptance'][check] == 'red'
        assert receipt['rungs'][1]['acceptance'][check] == 'green'
        assert delivery['acceptance'][check] == 'green'
        if web:
            assert 'step 5 expect' in receipt['rungs'][0]['after']
            assert len(receipt['result']['gui_checks'][acceptance.BROWSER]['artifacts']) == 2
        elif kind == 'string':
            assert 'mismatch' in receipt['rungs'][0]['after']
        else:
            assert 'Expected 645, observed 755' in receipt['rungs'][0]['after']
    elif kind == 'simple':
        assert 'acceptance' not in delivery and 'acceptance' not in receipt['unit']
    else:
        assert delivery['candidate'] and delivery['verdict'] == 'INCONCLUSIVE'
        assert '/recheck' in result['output']
