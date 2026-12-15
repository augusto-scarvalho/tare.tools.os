"""Offline conversation journeys. A passing negative control is never a product completion."""
from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

from compute_plane.native_journal import NativeJournal
from relay import conversation_tasks, native_agent, planning_tools, turn_engine, work_units
from relay.native_review import review
from relay.native_review_actions import undo_edit
from scripts.ops.run_maturity_lab import ALL_TASKS, MODES
from test_native_agent import Client, deployment, setup  # noqa: F401
import maturity_projects as projects


# The operator storage fixture redirects LOCALAPPDATA. Preserve only the path
# to the browser binaries so that test profiles still live in temporary storage.
_LOCAL = os.environ.get('LOCALAPPDATA')


@pytest.fixture
def chromium(monkeypatch):
    api = pytest.importorskip('playwright.sync_api', reason='Requires Playwright and Chromium')
    if os.name == 'nt' and _LOCAL and 'PLAYWRIGHT_BROWSERS_PATH' not in os.environ:
        monkeypatch.setenv('PLAYWRIGHT_BROWSERS_PATH', str(Path(_LOCAL) / 'ms-playwright'))
    with api.sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(timeout=30000)
        except api.Error as exc:
            if "Executable doesn't exist" in str(exc):
                pytest.skip('Install the Playwright Chromium browser')
            raise
        try:
            yield browser
        finally:
            browser.close()


def test_pulso_first_load_detects_hardcoded_totals(chromium, tmp_path):
    from scripts.ops import check_pulso
    from scripts.ops.run_product_lab import sales
    html = '<body><script src="vendas.js"></script><script src="app.js"></script></body>'
    (tmp_path / 'index.html').write_text(html, encoding='utf-8')
    (tmp_path / 'style.css').write_text('', encoding='utf-8')
    (tmp_path / 'vendas.js').write_text(sales(), encoding='utf-8')
    script = ('document.body.innerText = "2.277,81 69 37,30";'
              'if (window.VENDAS[0].status === "cancelado") document.body.style.width = "680px";')
    (tmp_path / 'app.js').write_text(script, encoding='utf-8')
    first, second = check_pulso.check(chromium, tmp_path)
    assert not first['missing'] and not first['errors']
    assert not first['overflow'] and set(second['overflow']) == {320, 390}
    assert set(second['missing']) == {'payments', 'ticket', 'net'} and not second['errors']
    assert (tmp_path / 'vendas.js').read_text(encoding='utf-8') == sales()


@pytest.mark.parametrize('doctype', ['', '<!doctype html>'])
def test_pulso_overflow_distinguishes_scrolling_from_uncontained_header(chromium, doctype):
    from scripts.ops.check_pulso import overflow_source, page_width
    page = chromium.new_page(offline=True, viewport={'width': 320, 'height': 560})
    page.set_content(doctype + '<div class="scroll" style="overflow-x: auto"><table style="width:680px">'
                     '<tr><th class="sr-only" style="position:absolute;left:655px;width:1px">Item</th>'
                     '</tr></table></div>')
    assert page_width(page) > 320
    source = overflow_source(page)
    assert source['element'] == 'th.sr-only' and source['container'] == 'div.scroll'
    assert source['position'] == 'absolute' and source['right'] > 320
    page.add_style_tag(content='table { position: relative }')
    assert page_width(page) == 320
    assert overflow_source(page) is None


def files(root):
    return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob('*')
            if '.git' not in p.relative_to(root).parts and p.is_file()}


class Interrupted(BaseException):
    """Simulate losing the process after a durable tool result and before the final response."""


def execute(run, config, profile, custody, goal, steps, mode, record, monkeypatch, *, seconds=900, permission_directory=None):
    client = Client(steps=steps)
    limit = {'max_model_calls': 40, 'max_seconds': seconds}

    def start():
        return run(config, profile, custody, goal, conversation=True, limits=limit,
                   client=client, local_counter=client, permission_directory=permission_directory)

    if mode == 'resume':
        calls = []
        append = NativeJournal.append

        def interrupt(journal, event):
            result = append(journal, event)
            if journal.path == custody / 'journal.jsonl' and event['kind'] == 'effect_returned':
                calls.append(event['result']['effect_id'])
                if len(calls) == len(steps) - 1:
                    raise Interrupted()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(NativeJournal, 'append', interrupt)
            with pytest.raises(Interrupted):
                start()
        assert client.generations == len(steps) - 1
        if steps[-2][0] == 'implement':
            assert conversation_tasks.current(conversation_tasks.load(custody))['stage'] == 'DELIVERED'
        resumed = Client(steps=steps[-1:])
        result = run(None, None, custody, resume=True, client=resumed, local_counter=resumed)
        events = [row.event() for row in NativeJournal(custody / 'journal.jsonl').snapshot().records]
        assert [e['result']['effect_id'] for e in events if e['kind'] == 'effect_returned'] == calls
        assert resumed.generations == 1
        record('resumed', True)
    else:
        result = start()
    record('coordinator', result['status'])
    record('coordinator_calls', result['model_calls'])
    assert result['status'] == 'PROPOSED', result
    return result, client


def check_read(config, custody, root, mode, record, monkeypatch):
    config.update(writable={}, verifiers={}, capabilities=['read', 'list', 'search'])
    projects.fixture('docs-read', root)
    original = files(root)
    answer = 'Free above 50.' if mode == 'adverse' else 'Free at 50 or above.'
    steps = [('read', {'repository': 'repo', 'path': 'shipping.py'}), ('tare_deliver', {'summary': answer})]
    result, _ = execute(native_agent.run_session, config, deployment(), custody,
                        'Explain the free shipping threshold without writing files.', steps, mode, record, monkeypatch)
    record('scripted_calls', result['model_calls'])
    assert files(root) == original and not (custody / conversation_tasks.FILE).exists()
    assert result['output'] == answer
    actual = projects.run(root, projects.python('import runpy; print(runpy.run_path("shipping.py")["free"](50))'))
    assert actual == 'True'
    accepted = result['output'] == 'Free at 50 or above.'
    record('stage', 'read-only')
    record('observation', result['output'])
    record('expected', 'Free at 50 or above.')
    record('verdict', 'accepted' if accepted else 'rejected')
    assert accepted == (mode != 'adverse')


def roles(profile, goal, target, before, after, monkeypatch, root, original, *, first_candidate=None,
          examples=None, references=(), test_paths=(), check='unit', additional_edits=None):
    source = {'repository': 'repo', 'path': target, 'sha256': sha256(before).hexdigest()}
    plan = {'summary': goal, 'steps': [goal], 'criteria': [goal], 'sources': [source], 'remaining': [],
            'tasks': [{'key': 'fix', 'title': 'Repair the example', 'summary': goal, 'cluster': 'pilot',
                       'priority': 'P2', 'target_paths': [target], 'criteria': [goal], 'depends_on': [],
                       'test_paths': list(test_paths), 'verifiers': ['unit'] if check == 'unit' else []}]}
    plan.update(examples or {})
    for path in references:
        plan['sources'].append({'repository': 'repo', 'path': path, 'sha256': sha256(original[path]).hexdigest()})
    steps = [('demand', {'intent': 'deliver', 'relation': 'new', 'objective': goal, 'criteria': [goal]}),
             ('delegate_plan', {'instruction': goal}), ('implement', {}),
             ('tare_deliver', {'summary': 'Reviewed the example.'})]
    read = ('read', {'repository': 'repo', 'path': target})
    review_source = {'repository': 'candidate', 'path': target, 'sha256': sha256(after).hexdigest()}
    additional = []
    audited = [review_source]
    for path, replacement in (additional_edits or {}).items():
        basis = {'repository': 'repo', 'path': path, 'sha256': sha256(original[path]).hexdigest()}
        plan['tasks'][0]['target_paths'].append(path)
        plan['sources'].append(basis)
        additional.extend([('read', {'repository': 'repo', 'path': path}),
                           ('edit', {**basis, 'search': original[path].decode(), 'replace': replacement.decode()})])
        audited.append({'repository': 'candidate', 'path': path, 'sha256': sha256(replacement).hexdigest()})
    children = {
        'planner': Client(steps=[read, *(('read', {'repository': 'repo', 'path': s['path']})
                                         for s in plan['sources'][1:]), ('tare_deliver', plan)]),
        'implementer': Client(steps=[read, ('edit', {**source, 'search': before.decode(), 'replace': after.decode()}),
            *additional, ('verify', {'name': check}), ('tare_deliver', {'summary': 'Changed the requested files.'})]),
        # The reviewer deliberately accepts a plausible but wrong solution in adverse runs.
        'auditor': Client(steps=[*(('read', {'repository': 'candidate', 'path': s['path']}) for s in audited),
            ('tare_deliver', {'summary': 'The provided example passes.', 'verdict': 'ACCEPT',
             'findings': [], 'remaining': [], 'sources': audited})])}
    if first_candidate is not None:
        repair_source = {**source, 'replace': after.decode()}
        children['implementer'] = Client(steps=[
            read, ('edit', {**source, 'search': before.decode(), 'replace': first_candidate.decode()}),
            ('verify', {'name': 'unit'}), ('tare_deliver', {'summary': 'First candidate.'}),
            read, ('edit', repair_source),
            ('verify', {'name': 'unit'}), ('tare_deliver', {'summary': 'Revised candidate.'})])
    planner = deepcopy(profile)
    params = json.loads(planner['native_profile']['parameters_json'])
    params['chat_template_kwargs']['reasoning_effort'] = 'high'
    planner['native_profile']['parameters_json'] = json.dumps(params)
    monkeypatch.setattr(planning_tools, 'snapshot', lambda *a, **kw: {'routes': {'planner': deepcopy(planner)}})
    monkeypatch.setattr(turn_engine, 'available', lambda name, *a:
                        (deepcopy(planner if name == 'planner' else profile), None))
    monkeypatch.setattr(work_units, 'routes', lambda *a, **kw: iter([('worker', deepcopy(profile))]))
    monkeypatch.setattr(turn_engine, 'pick_auditors', lambda *a, **kw: [('independent', deepcopy(profile))])
    run = native_agent.run_session
    order = []

    def child(cfg, dep, session, instruction, **kwargs):
        assert files(root) == original
        role = cfg['role']
        order.append(role)
        if role == 'implementer' and first_candidate is not None and order.count(role) == 2:
            # Git can restore a patch with CRLF. Model the fresh read, including the current byte hash.
            restored = (Path(cfg['repositories']['repo']) / target).read_bytes()
            assert restored.replace(b'\r\n', b'\n') == first_candidate.replace(b'\r\n', b'\n')
            repair_source.update(sha256=sha256(restored).hexdigest(), search=restored.decode())
        if role == 'auditor' and first_candidate is not None:
            reviewed = (Path(cfg['repositories']['candidate']) / target).read_bytes()
            assert reviewed.replace(b'\r\n', b'\n') == after.replace(b'\r\n', b'\n')
            review_source.update(sha256=sha256(reviewed).hexdigest())
        actor = children[role]
        return run(cfg, dep, session, instruction, client=actor, local_counter=actor, **kwargs)

    monkeypatch.setattr(native_agent, 'run_session', child)
    return run, steps, order, children


@pytest.mark.parametrize('scenario', [
    'repaired', 'still-failing', 'denied', 'unavailable', 'no-change', 'declined-recheck', 'browser', 'optional',
])
def test_required_gui_delivery(setup, monkeypatch, scenario, request):
    from relay import conversation_permissions
    config, custody, root = setup
    target = 'index.html'
    goal = 'Show 69 payments on first load.'
    (root / 'a.py').unlink()
    projects.write(root, 'AGENTS.md', 'Change only index.html.\n')
    projects.write(root, target, '<body>Loading</body>')
    first = b'<body>0 payments</body>'
    final = b'<body>69 payments</body>'
    if scenario == 'still-failing':
        final = b'<body>1 payment</body>'
    if scenario == 'no-change':
        final = first
    script = ("from pathlib import Path; print('First load must show 69 payments'); "
              "raise SystemExit(0 if '69 payments' in Path('index.html').read_text() else 1)")
    if scenario == 'unavailable':
        script = 'raise SystemExit(2)'
    argv = ['python', '-I', '-B', '-c', script]
    if scenario == 'browser':
        from scripts.ops import check_pulso
        request.getfixturevalue('chromium')
        projects.write(root, 'vendas.js', check_pulso.sales())
        projects.write(root, 'style.css', 'body {margin: 0}')
        projects.write(root, 'app.js', """
const paid = window.VENDAS.filter(r => r.status === 'pago');
const sum = rows => rows.reduce((n, r) => n + r.valor_centavos, 0);
const net = sum(paid) - sum(window.VENDAS.filter(r => r.status === 'estornado'));
const money = n => (n / 100).toFixed(2).replace('.', ',');
document.body.innerText = [money(net), paid.length, money(sum(paid) / paid.length)].join(' ');
""")
        final = b'<body><script src="vendas.js"></script><script src="app.js"></script></body>'
        argv = ['python', '-I', '-B', str(Path(check_pulso.__file__).resolve()), '.', '--screenshots']
    (root / '.tare').mkdir()
    projects.write(root, '.tare/checks.json', json.dumps({'checks': {'screen': {
        'mode': 'gui', **({} if scenario == 'optional' else {'repair_on_failure': True}), 'argv': argv}}}))
    original = files(root)
    config.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo',
        'argv': [sys.executable, '-I', '-B', '-c', 'from pathlib import Path; assert Path("index.html").is_file()']}})
    profile = deployment()
    # A project verifier takes precedence even when a planner suggests another browser journey.
    suggested = {'browser_steps': [{'action': 'expect', 'text': '69 payments'}]} if scenario == 'repaired' else {}
    run, steps, order, children = roles(profile, goal, target, original[target], final,
                                       monkeypatch, root, original, first_candidate=first, examples=suggested)
    prompts = []

    def decide(name, argv, description, **kwargs):
        prompts.append(name)
        allow = scenario != 'denied' and not (scenario == 'declined-recheck' and len(prompts) == 2)
        return allow, 'test fixture'

    monkeypatch.setattr(turn_engine, 'project_python', lambda _root: sys.executable)
    monkeypatch.setattr(conversation_permissions, 'gui_check_permission', lambda *args: decide)
    result, _ = execute(run, config, profile, custody, goal, steps, 'normal', lambda *a: None, monkeypatch)
    task = conversation_tasks.current(conversation_tasks.load(custody))
    repaired = scenario in ('repaired', 'browser')
    correction = scenario not in ('denied', 'unavailable', 'optional')
    assert order == ['planner', 'implementer'] + ['implementer'] * correction + ['auditor'] * repaired, task
    assert prompts == ['screen'] * (1 + int(correction and scenario != 'no-change'))
    assert task['stage'] == ('DELIVERED' if repaired else 'PENDING')
    assert files(root) == ({**original, target: final} if repaired else original)
    receipt = json.loads(next((custody / 'units').glob('*/receipt.json')).read_bytes())
    if correction:
        assert 'First load' in json.dumps(children['implementer'].calls)
        assert receipt['rungs'][0]['gui_checks']['screen']['status'] == 'red'
        assert receipt['rungs'][1]['repair_of'] == receipt['result']['gui_repair']['initial_patch_sha256']
        assert task['delivery']['gui_repair']['checks'] == ['screen']
    if suggested:
        assert task['delivery']['acceptance'] == {'browser': 'project_checks'}
        assert set(receipt['result']['gui_checks']) == {'screen'}
    if scenario == 'browser':
        images = [img for row in receipt['rungs'] for img in row['gui_checks']['screen']['artifacts']]
        assert len({img['saved_path'] for img in images}) == 8
        assert all(sha256(Path(img['saved_path']).read_bytes()).hexdigest() == img['sha256'] for img in images)
    if scenario == 'still-failing':
        assert 'still failed after one repair (screen)' in result['output']
        with pytest.raises(work_units.GuardRefusal):
            work_units.check_failures(custody, receipt['unit'], conversation=True)
    if scenario in ('denied', 'declined-recheck', 'unavailable'):
        assert 'Required GUI checks incomplete (screen)' in result['output']
        assert '/recheck' in result['output']
    if not repaired:
        assert 'Not applied' in result['output']
        assert task['delivery']['candidate']['patch']
        assert receipt['result']['verdict'] != 'VERIFIED'


def last_tool_result(client):
    packet = [payload for path, payload in client.calls if path == '/chat/completions'][-1]
    return [msg['content'] for msg in packet['messages'] if msg['role'] == 'tool'][-1]


def test_store_incident_then_itemized_receipt_after_restart(setup, monkeypatch):
    """Repair from logs, resume a delivered task, then evolve two packages with a dirty index."""
    config, custody, root = setup
    (root/'a.py').unlink()
    project = projects.fixture('git-invoice', root)
    billing, store = project.target, 'packages/store/checkout.py'
    projects.write(root, billing, project.before)
    projects.write(root, 'incident.log', 'order 17: two lines of 20 cents, legacy 44, checkout 40\n')
    git = projects.init_git(root)
    index, initial = git(), files(root)
    config.update(writable={'repo': [billing, store]}, verifiers={'unit': {'repository': 'repo', 'argv': project.visible}})
    profile = deployment()
    goal = 'Fix the checkout discrepancy in incident.log. Preserve legacy totals, including credits.'
    assert project.probe() != project.expected
    with monkeypatch.context() as patch:
        run, steps, order, _ = roles(profile, goal, billing, initial[billing], project.repair.encode(),
                                     patch, root, initial, references=('incident.log', 'packages/old/receipt.py'))
        execute(run, config, profile, custody, goal, steps, 'resume', lambda *a: None, patch)
    first = conversation_tasks.current(conversation_tasks.load(custody))
    assert first['stage'] == 'DELIVERED' and order == ['planner', 'implementer', 'auditor']
    assert project.probe() == project.expected and git() == index
    repaired = files(root)
    assert repaired == {**initial, billing: project.repair.encode()}

    goal = 'Add itemized receipts to checkout, with each signed line rounded like the legacy register.'
    lines = repaired[billing] + b'\ndef itemized(lines):\n    return [total([line]) for line in lines]\n'
    checkout = repaired[store] + (b'\nfrom packages.billing.invoice import itemized\n'
                                  b'def receipt(lines):\n    return dict(checkout(lines), lines=itemized(lines))\n')
    with monkeypatch.context() as patch:
        run, steps, order, _ = roles(profile, goal, billing, repaired[billing], lines, patch, root,
                                     repaired, additional_edits={store: checkout})
        follow = Client(steps=steps)
        result = run(None, None, custody, resume=True, follow_up=goal, message_id='itemize',
                     client=follow, local_counter=follow)
    second = conversation_tasks.current(conversation_tasks.load(custody))
    assert second['stage'] == 'DELIVERED' and second['id'] != first['id'], result
    assert order == ['planner', 'implementer', 'auditor']
    assert files(root) == {**repaired, billing: lines, store: checkout} and git() == index
    assert project.probe() == project.expected
    probe = projects.python("import sys,json; sys.path.insert(0,'.'); from packages.store.checkout import receipt; "
                            "print(json.dumps(receipt([(20,1),(20,1),(-20,1)])))")
    assert json.loads(projects.run(root, probe)) == {'cents': 22, 'lines': [22, 22, -22]}


def test_shop_retry_reuses_saved_plan_after_budget_stop(setup, monkeypatch):
    """A fresh, explicit time grant funds implementation without starting another planner."""
    config, custody, root = setup
    (root/'a.py').unlink()
    project = projects.fixture('shop-cancel', root)
    target = project.target
    projects.write(root, target, project.before)
    projects.write(root, 'AGENTS.md', 'Change only ' + target + '.\n')
    original = files(root)
    # The console user declined to persist .tare/checks.json. Only the plan names the script.
    config.update(writable={'repo': [target]}, verifiers={})
    profile = deployment()
    run, steps, order, _ = roles(profile, project.goal, target, original[target], project.repair.encode(),
                                 monkeypatch, root, original, test_paths=['verify.py'], check='python-script:verify.py')
    _, parent = execute(run, config, profile, custody, project.goal, steps, 'normal', lambda *a: None,
                        monkeypatch, seconds=120)
    pending = conversation_tasks.current(conversation_tasks.load(custody))
    assert pending['stage'] == 'PENDING' and order == ['planner'] and files(root) == original
    assert 'Insufficient implementer funding' in last_tool_result(parent)
    client = Client(steps=[])
    resumed = run(None, None, custody, resume=True, retry_delivery=True, active_time_budget=900,
                  client=client, local_counter=client)
    task = conversation_tasks.current(conversation_tasks.load(custody))
    assert resumed['coordinator_calls_started'] == client.generations == 0
    assert task['id'] == pending['id'] and task['plan']['sha256'] == pending['plan']['sha256']
    assert task['stage'] == 'DELIVERED', resumed['output']
    assert task['plan']['unit']['verifiers'] == []
    receipt, = (custody/'units').glob('*/receipt.json')
    checked = json.loads(receipt.read_text(encoding='utf-8'))['result']
    assert '$ python-script:verify.py (exit 1)' in checked['checks_before']
    assert '$ python-script:verify.py (exit 0)' in checked['checks_after']
    assert order == ['planner', 'implementer', 'auditor']
    assert files(root) == {**original, target: project.repair.encode()}
    assert project.probe() == project.expected


@pytest.mark.parametrize('case,mode', [
    pytest.param(case, mode, id=f'{case}-{mode}')
    for case in ALL_TASKS for mode in MODES
])
def test_maturity(setup, monkeypatch, case, mode, request):
    def record(key, value):
        request.node.user_properties.append((key, json.dumps(value, ensure_ascii=False)))

    config, custody, root = setup
    (root / 'a.py').unlink()
    projects.write(root, 'notes.txt', 'Unfinished operator work\n')
    if case == 'docs-read':
        projects.write(root, 'AGENTS.md', 'Read only.\n')
        check_read(config, custody, root, mode, record, monkeypatch)
        return
    browser = request.getfixturevalue('chromium') if case.startswith('web-') else None
    project = projects.fixture(case, root, browser)
    target = project.target
    projects.write(root, 'AGENTS.md', 'Change only ' + target + '.\n')
    projects.write(root, target, project.before)
    git = projects.init_git(root) if case.startswith('git-') else None
    index = git() if git else None
    original = files(root)
    baseline = subprocess.run(project.visible, cwd=root, timeout=20, capture_output=True)
    assert baseline.returncode != 0, 'The visible check must catch the initial defect'
    short = case == 'python-export' and mode == 'adverse'
    after = (project.decoy if mode == 'adverse' else project.repair).encode()
    config.update(writable={'repo': [target]}, verifiers={'unit': {'repository': 'repo', 'argv': project.visible}})
    profile = deployment()
    # Replay the first shop plan, which named the same script as a verifier and a test file.
    run, steps, order, children = roles(profile, project.goal, target, original[target], after,
                                         monkeypatch, root, original,
                                         test_paths=['verify.py'] if case == 'shop-cancel' else [])
    result, parent = execute(run, config, profile, custody, project.goal, steps, mode, record, monkeypatch,
                             seconds=120 if short else 900)

    record('scripted_calls', parent.generations + sum(c.generations for c in children.values())
           + int(mode == 'resume'))
    task = conversation_tasks.current(conversation_tasks.load(custody))
    record('stage', task['stage'])
    if task.get('delivery') and 'execution_questions' in task['delivery']:
        record('execution_questions', task['delivery']['execution_questions'])
    if short:
        reason = last_tool_result(parent)
        assert 'Insufficient implementer funding' in reason
        assert task['stage'] == 'PENDING' and order == ['planner'] and files(root) == original
        record('observation', json.loads(reason)['reason'])
        record('verdict', 'blocked')
        return
    if task['stage'] != 'DELIVERED':
        print('Last tool:', last_tool_result(parent)[:1200])
    assert task['stage'] == 'DELIVERED', result
    if case == 'shop-cancel':
        assert task['plan']['unit']['test_paths'] == ['verify.py']
        receipt, = (custody/'units').glob('*/receipt.json')
        checked = json.loads(receipt.read_text(encoding='utf-8'))['result']
        for phase, code in (('checks_before', 1), ('checks_after', 0)):
            assert f'$ unit (exit {code})' in checked[phase]
            assert 'pytest-tests:verify.py' not in checked[phase]
    assert order == ['planner', 'implementer', 'auditor']
    assert files(root) == {**original, target: after}
    assert not git or git() == index
    projects.run(root, project.visible)
    observed = project.probe()
    record('observation', observed)
    record('expected', project.expected)
    record('verdict', 'accepted' if observed == project.expected else 'rejected')
    if mode == 'adverse':
        assert observed == project.rejected and observed != project.expected
    else:
        assert observed == project.expected
    edit, = review(custody, project=root)['edits']
    assert undo_edit(custody, project=root, effect_id=edit['effect_id'])['status'] == 'UNDONE'
    assert files(root) == original and (not git or git() == index)
    record('undo', True)
