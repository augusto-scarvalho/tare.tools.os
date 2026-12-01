"""Offline tests for Ship Phase 1 state (`ships.json`), `tare ship` CLI, stop-hook AC-12, and `/ship` TUI flow AC-20."""
import asyncio
import json
import subprocess
from uuid import uuid4

import pytest
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TextArea

from relay import ci_watch, console_demand, console_recovery, flow_invocation, relay_mesh, ship_state, ship_triage
from relay.console_backend import Selection, command
from relay.console_ship import ShipPanel
from relay.native_console import WorkConsole
from test_console_slash import edit, settle
from test_native_console import FakeBackend


@pytest.fixture(autouse=True)
def isolated_ci_store(tmp_path, monkeypatch):
    monkeypatch.setenv('TARE_CI_ALERTS', str(tmp_path / 'ci'))
    monkeypatch.setattr(ci_watch, 'logged_in', lambda: True)
    monkeypatch.setattr(ci_watch, 'notify', lambda alert: None)


def _init_git_repo(tmp_path, *, branch='feat/demo', origin_url='https://github.com/me/demo.git', push_origin=True):
    origin = tmp_path / 'origin.git'
    subprocess.run(['git', 'init', '--bare', '-q', str(origin)], check=True)
    repo = tmp_path / 'repo'
    subprocess.run(['git', 'init', '-q', '-b', 'main', str(repo)], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.name', 'Tester'], check=True)
    subprocess.run(['git', '-C', str(repo), 'config', 'user.email', 'tester@users.noreply.github.com'], check=True)
    (repo / 'app.py').write_text('x = 1\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'add', 'app.py'], check=True)
    subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-m', 'init'], check=True)
    subprocess.run(['git', '-C', str(repo), 'remote', 'add', 'origin', str(origin)], check=True)
    subprocess.run(['git', '-C', str(repo), 'push', '-q', '-u', 'origin', 'main'], check=True)
    subprocess.run(['git', '-C', str(repo), 'checkout', '-q', '-b', branch], check=True)
    (repo / 'app.py').write_text('x = 2\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(repo), 'commit', '-q', '-am', 'feat: update x'], check=True)
    if push_origin:
        subprocess.run(['git', '-C', str(repo), 'push', '-q', '-u', 'origin', branch], check=True)
    return repo, origin


def test_ship_state_persists_under_alerts_lock_and_resumes_without_double_push(tmp_path, monkeypatch):
    """AC-11 + AC-07: ships.json lives beside alerts.json; a restarted process resumes without pushing or spawning twice."""
    repo, _ = _init_git_repo(tmp_path, branch='feat/x', push_origin=False)
    detached_calls, pr_calls = [], []

    def fake_pull_request(repo_dir, body=None, *, repo=None, start_shepherd=True):
        pr_calls.append((str(repo_dir), body, repo, start_shepherd))
        # Simulate that pull_request pushed origin/feat/x.
        subprocess.run(['git', '-C', str(repo_dir), 'push', '-q', '-u', 'origin', 'feat/x'], check=True)
        ci_watch.update(lambda beats: beats.__setitem__(
            f'{repo_dir}#42',
            {'repo_dir': str(repo_dir), 'number': 42, 'repo': 'me/demo', 'branch': 'feat/x',
             'base': 'main', 'at': ci_watch.time.time()},
        ), 'shepherds.json')
        return {'number': 42, 'url': 'https://github.com/me/demo/pull/42', 'state': 'CLEAN',
                'repo': 'me/demo', 'base': 'main', 'preflight': {'method': 'merge'},
                'sandbox_probe': 'not needed', 'shepherd': 'started'}

    def fake_gh(args, cwd):
        if args[:2] == ['pr', 'view']:
            return json.dumps({
                'number': 42, 'url': 'https://github.com/me/demo/pull/42', 'state': 'OPEN',
                'mergeStateStatus': 'BLOCKED', 'reviewDecision': '', 'autoMergeRequest': {'enabledAt': 'now'},
                'headRefName': 'feat/x', 'headRefOid': 'abc', 'baseRefName': 'main', 'title': 'feat: update x',
            })
        raise AssertionError(args)

    monkeypatch.setattr(ci_watch, 'pull_request', fake_pull_request)
    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    monkeypatch.setattr(ci_watch, 'detached', lambda *a, **kw: detached_calls.append((a, kw)))

    first = ship_state.ship_branch(repo, repo='me/demo')
    assert first['state'] == 'OPENED' and first['number'] == 42 and first['resumed'] is False
    assert (ci_watch.store() / 'ships.json').is_file()
    assert len(pr_calls) == 1

    # Simulated restart on the same HEAD: resumes from ships.json without calling pull_request or starting a 2nd shepherd!
    second = ship_state.ship_branch(repo, repo='me/demo')
    assert second['resumed'] is True and second['number'] == 42 and second['state'] == 'WAITING'
    assert second['shepherd'] == 'attached'
    assert len(pr_calls) == 1 and detached_calls == []


def test_ship_adopt_pr_and_wait_terminal_and_status_cli(tmp_path, monkeypatch, capsys):
    """AC-11: tare ship --pr N --wait adopts without pushing, tracks state to MERGED, and tare ship status reports it."""
    repo, _ = _init_git_repo(tmp_path, branch='feat/adopt')
    views = iter([
        {'number': 7, 'url': 'https://github.com/me/demo/pull/7', 'state': 'OPEN',
         'mergeStateStatus': 'CLEAN', 'reviewDecision': '', 'autoMergeRequest': {'enabledAt': 'now'},
         'headRefName': 'feat/adopt', 'headRefOid': 'aaa', 'baseRefName': 'main', 'title': 'Adopt me'},
        {'state': 'OPEN', 'mergeStateStatus': 'CLEAN', 'autoMergeRequest': {'enabledAt': 'now'},
         'headRefName': 'feat/adopt', 'headRefOid': 'aaa', 'baseRefName': 'main',
         'url': 'https://github.com/me/demo/pull/7', 'title': 'Adopt me'},
        {'state': 'MERGED', 'mergeStateStatus': 'CLEAN', 'autoMergeRequest': None,
         'headRefName': 'feat/adopt', 'headRefOid': 'aaa', 'baseRefName': 'main',
         'url': 'https://github.com/me/demo/pull/7', 'title': 'Adopt me'},
    ])

    def fake_gh(args, cwd):
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'me/demo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['pr', 'view']:
            return json.dumps(next(views))
        if args[:2] == ['run', 'list']:
            return '[]'
        raise AssertionError(args)

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    monkeypatch.setattr(ci_watch, 'pull_request', lambda *a, **kw: pytest.fail('adopt must not push or open PR'))

    res = ship_state.ship_branch(repo, repo='me/demo', pr_number=7, wait=True, sleep=lambda _: None)
    assert res['state'] == 'MERGED' and res['owned'] is False
    assert ci_watch.read('shepherds.json') == {} and ci_watch.read() == {}

    assert ship_state.main(['status', '--json']) == 0
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 1 and rows[0]['state'] == 'MERGED' and rows[0]['number'] == 7

    assert ship_state.main(['status']) == 0
    assert '[MERGED] me/demo #7' in capsys.readouterr().out


def test_ship_preflight_refusal_records_terminal_state_and_exit_2(tmp_path, monkeypatch, capsys):
    repo, _ = _init_git_repo(tmp_path, branch='feat/bad-email')
    monkeypatch.setattr(ci_watch, 'pull_request', lambda *a, **kw: (_ for _ in ()).throw(
        ValueError('Preflight refused: commit abc12345 uses personal@example.com.')))
    rc = ship_state.main(['--repo-dir', str(repo), '-R', 'me/demo', '--format', 'json'])
    assert rc == 2
    out = json.loads(capsys.readouterr().out)
    assert out['state'] == 'PREFLIGHT_REFUSED' and 'personal@example.com' in out['reason']
    ships = ship_state.read_ships()
    assert any(rec['state'] == 'PREFLIGHT_REFUSED' for rec in ships.values())


def test_shepherd_restarts_without_re_triaging_recorded_receipts(tmp_path, monkeypatch):
    """AC-11: shepherd writes RED + receipt filename to ships.json, and a restarted shepherd skips already-recorded attempts."""
    calls = []
    views = iter([
        {'state': 'OPEN', 'mergeStateStatus': 'BLOCKED', 'autoMergeRequest': {'enabledAt': 'now'},
         'headRefName': 'feat/red', 'headRefOid': 'deadbeef', 'baseRefName': 'main',
         'url': 'https://github.com/me/demo/pull/12', 'title': 'Red PR'},
        {'state': 'MERGED', 'mergeStateStatus': 'CLEAN', 'autoMergeRequest': None,
         'headRefName': 'feat/red', 'headRefOid': 'deadbeef', 'baseRefName': 'main',
         'url': 'https://github.com/me/demo/pull/12', 'title': 'Red PR'},
    ])
    failed_run = {'databaseId': 999, 'attempt': 1, 'status': 'completed', 'conclusion': 'failure',
                  'workflowName': 'CI', 'url': 'https://github.com/me/demo/actions/runs/999',
                  'headBranch': 'feat/red', 'createdAt': '2026-11-28T00:00:00Z', 'displayTitle': 'Red PR'}

    def fake_gh(args, cwd):
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'me/demo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['pr', 'view']:
            return json.dumps(next(views))
        if args[:2] == ['run', 'list']:
            return json.dumps([failed_run])
        if args[:2] == ['run', 'view']:
            calls.append(args)
            return 'job\tstep\t2026-11-28T00:00:00Z FAILED tests/test_a.py::test_one - AssertionError\n'
        raise AssertionError(args)

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    ship_state.record_ship('me/demo#12', {
        'repo': 'me/demo', 'number': 12, 'branch': 'feat/red', 'state': 'RED',
        'receipts': ['999-1.json'], 'repo_dir': str(tmp_path),
    })
    # Pre-create the receipt file as an earlier shepherd would have written it.
    triage = ship_triage.classify(log='FAILED tests/test_a.py::test_one - AssertionError\n', run=failed_run)
    ship_triage.write_receipt(ci_watch.store(), repo='me/demo', pr=12, run_id=999, attempt=1,
                              head_sha='deadbeef', triage=triage, transition='RED')
    record_spy = []
    orig_record = ci_watch.record_failure_receipt
    monkeypatch.setattr(ci_watch, 'record_failure_receipt', lambda *a, **kw: record_spy.append(a) or orig_record(*a, **kw))

    assert ci_watch.shepherd(tmp_path, 12, repo='me/demo', sleep=lambda _: None) == 'MERGED'
    assert record_spy == [], 'Restarted shepherd must not re-record an attempt already listed in ships.json'
    assert ship_state.read_ships()['me/demo#12']['state'] == 'MERGED'


def test_stop_hook_never_holds_for_waiting_or_fixing_and_holds_for_decision_or_given_up(capsys):
    """AC-12: stop_hook holds only for a decision Ship needs (RED/PREFLIGHT_REFUSED) or GIVEN_UP, never WAITING or FIXING."""
    # Even if an alert exists on the branch, WAITING and FIXING never block stop_hook.
    for non_blocking in ('WAITING', 'FIXING'):
        ship_state.record_ship('me/demo#5', {
            'repo': 'me/demo', 'number': 5, 'branch': 'feat/a', 'state': non_blocking,
            'substate': 'running' if non_blocking == 'WAITING' else None, 'session': 'sess-1',
        })
        ci_watch.update(lambda alerts: alerts.__setitem__('me/demo|pull request|feat/a', {
            'repo': 'me/demo', 'workflow': 'pull request', 'branch': 'feat/a',
            'commit': '#5 CI failed: feat/a', 'url': 'https://gh/5', 'created_at': '2026-11-28T00:00:00Z',
            'errors': ['boom'], 'session': 'sess-1',
        }))
        assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-1'})) == 0
        assert capsys.readouterr().out == '', f'{non_blocking} must never hold stop_hook'

    # GIVEN_UP and RED DO hold the owning session (once), never another session or when stop_hook_active=true.
    for blocking in ('GIVEN_UP', 'RED', 'PREFLIGHT_REFUSED'):
        ship_state.record_ship('me/demo#5', {
            'repo': 'me/demo', 'number': 5, 'branch': 'feat/a', 'state': blocking,
            'class': 'regression', 'reason': 'Failed twice', 'session': 'sess-1',
        })
        assert ci_watch.stop_hook(json.dumps({'session_id': 'other-sess'})) == 0
        assert capsys.readouterr().out == ''
        assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-1', 'stop_hook_active': True})) == 0
        assert capsys.readouterr().out == ''
        assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-1'})) == 0
        decision = json.loads(capsys.readouterr().out)
        assert decision['decision'] == 'block' and blocking in decision['reason']


def test_ship_tui_flow_carries_invocation_id_through_recovery_and_demand_restore(tmp_path, monkeypatch):
    """AC-20: /ship flow carries invocation_id through flow_invocation + console_recovery and restores selection."""
    root, _ = _init_git_repo(tmp_path, branch='feat/flow')
    storage = tmp_path / 'storage'
    control = tmp_path / 'control'
    control.mkdir()
    monkeypatch.setenv('TARE_STORAGE_ROOT', str(storage))
    monkeypatch.setattr(relay_mesh, 'RELAY_ROOT', control)
    monkeypatch.setattr(ci_watch, 'gh', lambda args, cwd: json.dumps({
        'number': 19, 'url': 'https://github.com/me/demo/pull/19', 'state': 'OPEN',
        'mergeStateStatus': 'CLEAN', 'reviewDecision': '', 'autoMergeRequest': {'enabledAt': 'now'},
        'headRefName': 'feat/flow', 'headRefOid': '111', 'baseRefName': 'main', 'title': 'Ship flow',
    }))
    monkeypatch.setattr(ci_watch, 'detached', lambda *a, **kw: None)

    inv_id = uuid4().hex
    flow_dir = ship_state.flow_root() / 'flow-1'
    result = ship_state.run_flow(flow_dir, root, repo='me/demo', pr_number=19, wait=False, invocation_id=inv_id)
    assert result['invocation_id'] == inv_id and result['status'] == 'WAITING' and result['number'] == 19
    assert flow_invocation.receipt_path(flow_dir, inv_id).is_file()

    # Build a demand with an interrupted execution_requested for this ship invocation, then recover via console_recovery.
    sel = Selection(root=str(root), mode='ship', ship=str(flow_dir), ship_repo='me/demo', ship_pr='19', ship_wait=True)
    cmd = command(Selection(root=str(root), mode='ship', ship_repo='me/demo', ship_pr='19', ship_wait=True))
    assert cmd[0] == 'ship' and '-R' in cmd and 'me/demo' in cmd and '--pr' in cmd and '19' in cmd and '--wait' in cmd

    saved = console_demand.save(None, 0, root, control, 'execution_requested', {
        'selection': sel.__dict__, 'interface_mode': 'ship', 'assistant_session': None,
        'assistant_history': [], 'entry_history': [], 'entry_questions': [],
        'entry_proposal': None, 'entry_selection': None, 'last_result': None,
        'message_draft': '', 'order_draft': {},
    }, detail={'invocation_id': inv_id})
    obs = console_recovery.observe(saved)
    assert obs['state'] == 'RECOVERED' and obs['invocation_id'] == inv_id
    assert obs['result']['number'] == 19 and obs['result']['invocation_id'] == inv_id and len(obs['receipts']) == 1

    # Verify demand_console.restore_selection() restores all ship fields in the live WorkConsole.
    async def scenario():
        app = WorkConsole(root, backend=FakeBackend(), initial_mode='assistant',
                          storage_preferred=storage, storage_fallback=storage)
        async with app.run_test(size=(130, 44)) as pilot:
            await app.workers.wait_for_complete()
            app.restore_selection(saved['snapshot']['selection'])
            await settle(pilot)
            restored = app.selection()
            assert restored.mode == 'ship'
            assert restored.ship == str(flow_dir)
            assert restored.ship_repo == 'me/demo'
            assert restored.ship_pr == '19'
            assert restored.ship_wait is True
    asyncio.run(scenario())


@pytest.mark.parametrize('size', [(80, 24), (130, 44)])
def test_ship_tui_panel_opens_on_single_enter_and_renders_ships_receipts_and_alerts(tmp_path, size):
    """/ship panel renders tracked PRs, untrusted receipts, and alerts cleanly across wide & compact viewports."""
    root = tmp_path / 'proj'
    root.mkdir()
    triage = ship_triage.classify(log='FAILED tests/test_calc.py::test_mul - AssertionError\n',
                                  run={'databaseId': 501, 'attempt': 1, 'conclusion': 'failure'})
    ship_triage.write_receipt(ci_watch.store(), repo='me/proj', pr=8, run_id=501, attempt=1,
                              head_sha='abcdef01', triage=triage, transition='RED')
    ship_state.record_ship('me/proj#8', {
        'repo': 'me/proj', 'number': 8, 'branch': 'fix/mul', 'base': 'main',
        'state': 'RED', 'class': 'regression', 'receipts': ['501-1.json'],
        'url': 'https://github.com/me/proj/pull/8', 'reason': 'CI failed',
    })
    ship_state.record_ship('me/proj#7', {
        'repo': 'me/proj', 'number': 7, 'branch': 'chore/[docs]', 'base': 'main',
        'state': 'MERGED', 'url': 'https://github.com/me/proj/pull/7',
    })
    ci_watch.update(lambda alerts: alerts.__setitem__('me/proj|CI|fix/mul', {
        'repo': 'me/proj', 'workflow': 'CI', 'branch': 'fix/mul',
        'commit': '#8 CI failed: fix/mul', 'url': 'https://github.com/me/proj/actions/runs/501',
        'created_at': '2026-11-28T00:00:00Z', 'errors': ['FAILED tests/test_calc.py::test_mul'],
    }))

    async def scenario():
        app = WorkConsole(root, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            await settle(pilot)
            prompt = app.query_one('#prompt', TextArea)
            await edit(pilot, prompt, '/ship', (0, 5))
            await pilot.press('enter')
            await settle(pilot)
            panel = app.screen
            assert isinstance(panel, ShipPanel) and prompt.text == ''
            assert '2 tracked PR(s) (1 active) · 1 open CI alert(s)' in str(panel.query_one('#ship-summary', Static).render())
            menu = panel.query_one('#ship-list', OptionList)
            # #ship-list receives focus on open and renders [MERGED]/[ALERT]/untrusted brackets literally.
            assert app.focused is menu
            rendered_rows = [menu.render_line(i).text for i in range(3)]
            assert any('[MERGED]' in line and '[docs]' in line for line in rendered_rows), rendered_rows
            assert any('[ALERT]' in line for line in rendered_rows), rendered_rows
            detail = panel.query_one('#ship-detail', TextArea).text
            assert 'me/proj' in detail and '501-1.json' in detail and 'untrusted=True' in detail
            assert panel.query_one('#ship-dismiss', Button).disabled
            # Navigate strictly with the keyboard (Down twice) from RED -> MERGED -> ALERT and dismiss it.
            await pilot.press('down', 'down')
            await settle(pilot)
            assert menu.highlighted == 2
            assert not panel.query_one('#ship-dismiss', Button).disabled
            await pilot.click('#ship-dismiss')
            await app.workers.wait_for_complete()
            await settle(pilot)
            assert ci_watch.open_alerts() == []
            await pilot.press('escape')
            await settle(pilot)
            assert not isinstance(app.screen, ShipPanel)
    asyncio.run(scenario())


def test_ship_codex_review_regressions(tmp_path, monkeypatch, capsys):
    """Covers all 4 Codex review findings: Ship branch button, cross-repo adoption safety,
    stale preflight refusal cleanup, and --wait on PRs with auto-merge disabled."""
    # 1. Adopting a PR in other/repo from a checkout whose origin is me/demo must NOT bind repo_dir or push catch_up.
    repo, _ = _init_git_repo(tmp_path, branch='feat/same-name')
    subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/me/demo.git'], check=True)
    catch_up_calls = []
    monkeypatch.setattr(ci_watch, 'catch_up', lambda *a, **kw: catch_up_calls.append((a, kw)) or [])
    views = iter([
        {'number': 99, 'url': 'https://github.com/other/repo/pull/99', 'state': 'OPEN',
         'mergeStateStatus': 'BEHIND', 'reviewDecision': '', 'autoMergeRequest': None,
         'headRefName': 'feat/same-name', 'headRefOid': 'abc', 'baseRefName': 'main', 'title': 'Other PR'},
        {'state': 'OPEN', 'mergeStateStatus': 'BEHIND', 'autoMergeRequest': None,
         'headRefName': 'feat/same-name', 'headRefOid': 'abc', 'baseRefName': 'main',
         'url': 'https://github.com/other/repo/pull/99', 'title': 'Other PR'},
        {'state': 'MERGED', 'mergeStateStatus': 'CLEAN', 'autoMergeRequest': None,
         'headRefName': 'feat/same-name', 'headRefOid': 'abc', 'baseRefName': 'main',
         'url': 'https://github.com/other/repo/pull/99', 'title': 'Other PR'},
    ])
    def fake_gh(args, cwd):
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'other/repo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['pr', 'view']:
            return json.dumps(next(views))
        if args[:2] == ['run', 'list']:
            return '[]'
        raise AssertionError(args)
    monkeypatch.setattr(ci_watch, 'gh', fake_gh)

    # 2 & 4. Adopted PR with auto-merge disabled keeps waiting until MERGED and NEVER calls catch_up on wrong origin!
    res = ship_state.ship_branch(repo, repo='other/repo', pr_number=99, wait=True, sleep=lambda _: None)
    assert res['state'] == 'MERGED' and res['repo_dir'] == '' and catch_up_calls == []

    # 3. Resolved PREFLIGHT_REFUSED is cleared once the branch ships cleanly so stop_hook stops blocking.
    ship_state.record_ship('preflight|me/demo|feat/same-name', {
        'repo': 'me/demo', 'number': None, 'branch': 'feat/same-name', 'state': 'PREFLIGHT_REFUSED',
        'reason': 'Preflight refused: bad email', 'repo_dir': str(repo), 'session': 'sess-fix',
    })
    assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-fix'})) == 0
    assert 'PREFLIGHT_REFUSED' in capsys.readouterr().out
    monkeypatch.setattr(ci_watch, 'pull_request', lambda *a, **kw: {
        'number': 101, 'url': 'https://github.com/me/demo/pull/101', 'state': 'CLEAN',
        'repo': 'me/demo', 'base': 'main', 'preflight': {'method': 'merge'},
        'sandbox_probe': 'not needed', 'shepherd': 'started',
    })
    shipped = ship_state.ship_branch(repo, repo='me/demo', session='sess-fix')
    assert shipped['state'] == 'OPENED'
    assert not any(r.get('state') == 'PREFLIGHT_REFUSED' for r in ship_state.read_ships().values())
    assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-fix'})) == 0
    assert capsys.readouterr().out == ''

    # 1 (UI). Clicking Ship branch inside ShipPanel must switch to ship mode and invoke execute(False) without NameError.
    async def ui_scenario():
        executed = []
        app = WorkConsole(repo, backend=FakeBackend(), initial_mode='assistant')
        app.execute = lambda *a, **kw: executed.append((app.query_one('#mode', Select).value, a, kw))
        async with app.run_test(size=(120, 40)) as pilot:
            await app.workers.wait_for_complete()
            app.action_ship()
            await settle(pilot)
            assert isinstance(app.screen, ShipPanel)
            await pilot.click('#ship-start')
            await settle(pilot)
            assert not isinstance(app.screen, ShipPanel)
            assert executed == [('ship', (False,), {})]
    asyncio.run(ui_scenario())


def test_after_merge_watches_merge_commit_and_declared_workflows_without_deploying(tmp_path, monkeypatch, capsys):
    """SPEC-OS-SHIP-001 AC-18: watch merge commit runs + [after_merge].watch workflows and report without deploying."""
    repo, _ = _init_git_repo(tmp_path, branch='feat/release')
    subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/me/demo.git'], check=True)
    tare_dir = repo / '.tare'
    tare_dir.mkdir()
    (tare_dir / 'ship.toml').write_text('[after_merge]\nwatch = ["release.yml"]\n', encoding='utf-8')

    merge_sha = 'a1b2c3d4e5f60718293a4b5c6d7e8f9012345678'
    gh_calls = []
    valid_run_list_fields = {
        'attempt', 'conclusion', 'createdAt', 'databaseId', 'displayTitle', 'event',
        'headBranch', 'headSha', 'name', 'number', 'startedAt', 'status', 'updatedAt',
        'url', 'workflowDatabaseId', 'workflowName',
    }
    after_merge_polls = iter([
        [{'databaseId': 701, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
          'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/701'}],
        [{'databaseId': 701, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
          'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/701'},
         {'databaseId': 702, 'attempt': 1, 'status': 'in_progress', 'conclusion': '',
          'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://github.com/me/demo/actions/runs/702'}],
        [{'databaseId': 701, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
          'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/701'},
         {'databaseId': 702, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
          'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://github.com/me/demo/actions/runs/702'}],
    ])
    beats_seen_during_watch = []

    def fake_gh(args, cwd):
        gh_calls.append(list(args))
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'me/demo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['workflow', 'list']:
            return json.dumps([
                {'id': 11, 'name': 'CI', 'path': '.github/workflows/ci.yml'},
                {'id': 22, 'name': 'Release Pipeline', 'path': '.github/workflows/release.yml'},
            ])
        if args[:2] == ['pr', 'view']:
            return json.dumps({
                'state': 'MERGED', 'mergeStateStatus': 'CLEAN',
                'autoMergeRequest': {'mergeMethod': 'MERGE'},
                'headRefName': 'feat/release', 'headRefOid': 'head1234',
                'baseRefName': 'main', 'url': 'https://github.com/me/demo/pull/41', 'title': 'Release PR',
                'mergeCommit': {'oid': merge_sha},
            })
        if args[:2] == ['run', 'list']:
            # Guard against requesting unsupported gh run list --json fields (e.g. 'path').
            fields = set(args[args.index('--json') + 1].split(','))
            assert fields <= valid_run_list_fields, f'Unsupported gh run list fields: {fields - valid_run_list_fields}'
            commit_idx = args.index('--commit') + 1
            if args[commit_idx] == merge_sha:
                beats_seen_during_watch.append(bool(ci_watch.read('shepherds.json')))
                return json.dumps(next(after_merge_polls))
            return '[]'
        raise AssertionError(f'Unexpected gh call (no deploys/triggers allowed): {args}')

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    assert ci_watch.shepherd(repo, 41, session='sess-am-green', every=1, sleep=lambda _: None) == 'MERGED'
    # Shepherd beat stayed alive throughout after-merge observation and retired only once done.
    assert beats_seen_during_watch == [True, True, True]
    assert ci_watch.read('shepherds.json') == {}

    rec = ship_state.read_ships()['me/demo#41']
    assert rec['state'] == 'MERGED'
    assert rec['merge_commit'] == merge_sha
    assert rec['after_merge']['status'] == 'green'
    assert rec['after_merge']['deployed'] is False
    assert rec['after_merge']['watched_workflows'] == ['release.yml']
    assert rec['after_merge']['missing_workflows'] == []
    assert len(rec['after_merge']['runs']) == 2
    assert rec['revert_proposal'] is None
    # Strictly read-only observation: never triggers workflows, deployments, or reverts.
    assert not any(c[:2] in (['workflow', 'run'], ['release', 'create']) for c in gh_calls)
    assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-am-green'})) == 0
    assert capsys.readouterr().out == ''


def test_after_merge_red_default_branch_yields_revert_proposal_requiring_operator_approval(tmp_path, monkeypatch, capsys):
    """SPEC-OS-SHIP-001 AC-19: red default branch after merge yields an unexecuted revert proposal needing approval."""
    repo, _ = _init_git_repo(tmp_path, branch='feat/bad-merge')
    subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/me/demo.git'], check=True)
    tare_dir = repo / '.tare'
    tare_dir.mkdir()
    (tare_dir / 'ship.toml').write_text('[after_merge]\nwatch = ["release.yml"]\n', encoding='utf-8')

    merge_sha = 'deadbeef1234567890abcdef1234567890abcdef'
    git_mutating_calls = []
    real_git_in = ci_watch.git_in

    def spy_git_in(repo_dir, *args):
        if args and args[0] in ('revert', 'push', 'commit'):
            git_mutating_calls.append(args)
        return real_git_in(repo_dir, *args)

    monkeypatch.setattr(ci_watch, 'git_in', spy_git_in)

    am_runs = [
        {'databaseId': 801, 'attempt': 1, 'status': 'completed', 'conclusion': 'failure',
         'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/801'},
        {'databaseId': 802, 'attempt': 1, 'status': 'completed', 'conclusion': 'failure',
         'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://github.com/me/demo/actions/runs/802'},
    ]
    other_sha = '111122223333444455556666777788889999aaaa'

    def fake_gh(args, cwd):
        if args[:2] == ['repo', 'view']:
            return json.dumps({'nameWithOwner': 'me/demo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['workflow', 'list']:
            return json.dumps([
                {'id': 11, 'name': 'CI', 'path': '.github/workflows/ci.yml'},
                {'id': 22, 'name': 'Release Pipeline', 'path': '.github/workflows/release.yml'},
            ])
        if args[:2] == ['pr', 'view']:
            return json.dumps({
                'state': 'MERGED', 'mergeStateStatus': 'CLEAN',
                'autoMergeRequest': {'mergeMethod': 'SQUASH'},
                'headRefName': 'feat/bad-merge', 'headRefOid': 'head5678',
                'baseRefName': 'main', 'url': 'https://github.com/me/demo/pull/42', 'title': 'Bad merge',
                'mergeCommit': {'oid': merge_sha},
            })
        if args[:2] == ['run', 'list']:
            commit_idx = args.index('--commit') + 1
            if args[commit_idx] == merge_sha:
                return json.dumps(am_runs)
            if args[commit_idx] == other_sha:
                return json.dumps([
                    {'databaseId': 901, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
                     'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/901'},
                    {'databaseId': 902, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
                     'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://github.com/me/demo/actions/runs/902'},
                ])
            return '[]'
        if args[:2] == ['run', 'view']:
            return 'FAILED tests/test_prod.py::test_boot - AssertionError\n'
        raise AssertionError(f'Unexpected gh call: {args}')

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)
    assert ci_watch.shepherd(repo, 42, session='sess-am-red', every=1, sleep=lambda _: None) == 'MERGED'

    rec = ship_state.read_ships()['me/demo#42']
    assert rec['state'] == 'MERGED'
    assert rec['after_merge']['status'] == 'red'
    assert rec['after_merge']['deployed'] is False
    proposal = rec['revert_proposal']
    assert proposal['schema'] == ship_state.REVERT_PROPOSAL_SCHEMA
    assert proposal['status'] == 'NEEDS_OPERATOR_APPROVAL'
    assert proposal['approval_required'] is True
    assert proposal['approved'] is False
    assert proposal['executed'] is False
    assert proposal['suggested_command'] == f'git revert {merge_sha}'
    assert len(proposal['failed_runs']) == 2
    assert '801-1.json' in proposal['receipts'] and '802-1.json' in proposal['receipts']
    assert (ci_watch.store() / 'receipts' / '801-1.json').is_file()
    # Ship NEVER executes git revert, push, or commit automatically!
    assert git_mutating_calls == []

    # After-merge alert is keyed per PR, stays open after retire(), and survives prune() while the repo is live.
    alerts = dict(ci_watch.alert_entries())
    assert 'me/demo|after-merge#42|main' in alerts
    assert alerts['me/demo|after-merge#42|main']['workflow'] == 'after-merge'
    assert ci_watch.prune() == 0

    # Another merged PR (#43) passing on the same base branch must NOT clear PR #42's outstanding revert alert.
    other_rec = ship_state.watch_after_merge(repo, 'me/demo', 43, other_sha, base='main', sleep=lambda _: None)
    assert other_rec['after_merge']['status'] == 'green'
    assert 'me/demo|after-merge#42|main' in dict(ci_watch.alert_entries())

    # Stop hook holds the pushing session until the operator addresses the revert proposal.
    assert ci_watch.stop_hook(json.dumps({'session_id': 'sess-am-red'})) == 0
    decision = json.loads(capsys.readouterr().out)
    assert decision['decision'] == 'block'
    assert 'REVERT PROPOSAL' in decision['reason']

    # CLI `tare ship status` and `tare ship after-merge` surface the revert proposal cleanly (preserving squash revert cmd).
    assert ship_state.main(['status']) == 0
    status_out = capsys.readouterr().out
    assert '[MERGED/after-merge:red]' in status_out and 'REVERT PROPOSAL (needs operator approval)' in status_out
    assert ship_state.main(['after-merge', '--repo-dir', str(repo), '--pr', '42', '--limit', '1', '--format', 'json']) == 1
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json['revert_proposal']['status'] == 'NEEDS_OPERATOR_APPROVAL'
    assert cli_json['revert_proposal']['suggested_command'] == f'git revert {merge_sha}'

    # /ship TUI panel renders after-merge watch + unexecuted revert proposal cleanly at 80x24.
    async def ui_scenario():
        app = WorkConsole(repo, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            app.action_ship()
            await settle(pilot)
            panel = app.screen
            assert isinstance(panel, ShipPanel)
            assert '1 revert proposal(s)' in str(panel.query_one('#ship-summary', Static).render())
            row0 = panel.query_one('#ship-list', OptionList).render_line(0).text
            assert '[MERGED/after-merge:red]' in row0 and 'REVERT?' in row0
            detail = panel.query_one('#ship-detail', TextArea).text
            assert 'After-merge watch' in detail and 'deployed=no' in detail
            assert 'Revert proposal (NEEDS_OPERATOR_APPROVAL)' in detail
            assert 'Approval required: yes · Executed: no' in detail
            assert f'git revert {merge_sha}' in detail
    asyncio.run(ui_scenario())

    # Once a rerun turns PR #42's merge commit green, re-watching clears PR #42's revert proposal and alert.
    am_runs[:] = [
        {'databaseId': 801, 'attempt': 2, 'status': 'completed', 'conclusion': 'success',
         'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://github.com/me/demo/actions/runs/801'},
        {'databaseId': 802, 'attempt': 2, 'status': 'completed', 'conclusion': 'success',
         'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://github.com/me/demo/actions/runs/802'},
    ]
    recovered = ship_state.watch_after_merge(repo, 'me/demo', 42, merge_sha, base='main', sleep=lambda _: None)
    assert recovered['after_merge']['status'] == 'green'
    assert recovered['revert_proposal'] is None
    assert 'me/demo|after-merge#42|main' not in dict(ci_watch.alert_entries())


def test_cross_repo_adopt_without_wait_and_revive_keep_target_repo_and_never_touch_local_checkout(tmp_path, monkeypatch):
    """Regression (#336): `tare ship -R other/repo --pr N` (without --wait) and `revive()` must keep `-R other/repo`,
    query ONLY PR #N of other/repo, and leave the local checkout completely untouched."""
    local_repo, _ = _init_git_repo(tmp_path, branch='feat/local-work')
    subprocess.run(['git', '-C', str(local_repo), 'remote', 'set-url', 'origin', 'https://github.com/me/local-os.git'], check=True)
    head_before = subprocess.check_output(['git', '-C', str(local_repo), 'rev-parse', 'HEAD'], text=True).strip()
    status_before = subprocess.check_output(['git', '-C', str(local_repo), 'status', '--porcelain'], text=True)

    # Guard: catch_up() and any mutating git command must NEVER run on the local checkout.
    monkeypatch.setattr(ci_watch, 'catch_up', lambda *a, **kw: pytest.fail(f'catch_up called on local checkout: {a} {kw}'))

    detached_calls = []
    monkeypatch.setattr(ci_watch, 'detached', lambda *args, session=None: detached_calls.append((list(map(str, args)), session)))

    gh_seen = []
    pr_states = iter([
        # 1. Initial adopt `tare ship -R other/repo --pr 99` (no --wait)
        {'number': 99, 'url': 'https://github.com/other/repo/pull/99', 'state': 'OPEN',
         'mergeStateStatus': 'BEHIND', 'reviewDecision': '', 'autoMergeRequest': None,
         'headRefName': 'feat/remote-pr', 'headRefOid': 'remhead1', 'baseRefName': 'main', 'title': 'Remote PR'},
        # 2. Detached shepherd first round (still OPEN, then stops on limit / simulates crash before merge)
        {'state': 'OPEN', 'mergeStateStatus': 'BEHIND', 'autoMergeRequest': {'mergeMethod': 'MERGE'},
         'headRefName': 'feat/remote-pr', 'headRefOid': 'remhead1', 'baseRefName': 'main',
         'url': 'https://github.com/other/repo/pull/99', 'title': 'Remote PR'},
        # 3. Revived shepherd observes MERGED on other/repo#99
        {'state': 'MERGED', 'mergeStateStatus': 'CLEAN', 'autoMergeRequest': {'mergeMethod': 'MERGE'},
         'headRefName': 'feat/remote-pr', 'headRefOid': 'remhead1', 'baseRefName': 'main',
         'url': 'https://github.com/other/repo/pull/99', 'title': 'Remote PR'},
    ])

    def fake_gh(args, cwd):
        gh_seen.append((list(args), str(cwd)))
        # Strict invariant: EVERY gh call must explicitly target `other/repo` (never local `me/local-os`).
        assert 'other/repo' in args, f'gh call lost -R other/repo target: {args} (cwd={cwd})'
        assert 'me/local-os' not in ' '.join(args)
        if args[:2] == ['repo', 'view']:
            assert args[2] == 'other/repo'
            return json.dumps({'nameWithOwner': 'other/repo', 'isArchived': False, 'isPrivate': False})
        if args[:2] == ['pr', 'view']:
            assert args[2] == '99'
            assert args[args.index('-R') + 1] == 'other/repo'
            return json.dumps(next(pr_states))
        if args[:2] == ['run', 'list']:
            assert args[args.index('-R') + 1] == 'other/repo'
            return '[]'
        raise AssertionError(f'Unexpected gh call: {args}')

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)

    # 1. Start `tare ship -R other/repo --pr 99` WITHOUT `--wait` from local checkout.
    res = ship_state.ship_branch(local_repo, repo='other/repo', pr_number=99, wait=False, session='sess-cross')
    assert res['state'] == 'WAITING'
    assert res['repo'] == 'other/repo' and res['repo_dir'] == ''
    assert res['shepherd'] == 'started'
    assert len(detached_calls) == 1
    launched_argv, launched_session = detached_calls[0]
    assert launched_argv == ['shepherd', '-', '99', '-R', 'other/repo']
    assert launched_session == 'sess-cross'

    # 2. Execute the launched background CLI `ci_watch.main(launched_argv)` (1 full round, then simulated crash).
    real_shepherd = ci_watch.shepherd
    clock = [100.0]
    monkeypatch.setattr(ci_watch.time, 'monotonic', lambda: clock[0])
    def advance_past_limit(_seconds):
        clock[0] += 50.0
    monkeypatch.setattr(
        ci_watch, 'shepherd',
        lambda repo_dir, number, **kw: real_shepherd(repo_dir, number, limit=10.0, every=1, sleep=advance_past_limit, **kw),
    )
    assert ci_watch.main(launched_argv) == 0
    assert 'other/repo#99' in ci_watch.read('shepherds.json')
    assert ship_state.read_ships()['other/repo#99']['repo_dir'] == ''
    assert any(args[:3] == ['pr', 'view', '99'] and args[args.index('-R') + 1] == 'other/repo' for args, _ in gh_seen[1:])

    # 3. Simulate silence/restart -> `revive()` must preserve `-R other/repo` and NOT pass local checkout!
    detached_calls.clear()
    stale_now = ci_watch.time.time() + ci_watch.SHEPHERD_SILENCE + 10
    assert ci_watch.revive(stale_now) == [99]
    assert len(detached_calls) == 1
    revived_argv, revived_session = detached_calls[0]
    assert revived_argv == ['shepherd', '-', '99', '-R', 'other/repo']
    assert revived_session == 'sess-cross'

    # 4. Run the revived CLI shepherd -> transitions `other/repo#99` cleanly to MERGED and retires beat.
    monkeypatch.setattr(
        ci_watch, 'shepherd',
        lambda repo_dir, number, **kw: real_shepherd(repo_dir, number, every=1, sleep=lambda _: None, **kw),
    )
    assert ci_watch.main(revived_argv) == 0
    assert ship_state.read_ships()['other/repo#99']['state'] == 'MERGED'
    assert ci_watch.read('shepherds.json') == {}

    # 5. Local checkout stayed 100% untouched.
    assert subprocess.check_output(['git', '-C', str(local_repo), 'rev-parse', 'HEAD'], text=True).strip() == head_before
    assert subprocess.check_output(['git', '-C', str(local_repo), 'status', '--porcelain'], text=True) == status_before
    assert len(gh_seen) >= 4


def test_after_merge_cancelled_and_query_error_stay_inconclusive_without_clearing_or_reverting(tmp_path, monkeypatch):
    """Regression (#340): only confirmed success clears pending after-merge alerts/revert proposals;
    cancelled workflows and query failures stay inconclusive without firing reverts or becoming no_runs."""
    repo, _ = _init_git_repo(tmp_path, branch='feat/after-merge-safety')
    subprocess.run(['git', '-C', str(repo), 'remote', 'set-url', 'origin', 'https://github.com/me/demo.git'], check=True)
    tare_dir = repo / '.tare'
    tare_dir.mkdir()
    (tare_dir / 'ship.toml').write_text('[after_merge]\nwatch = ["release.yml"]\n', encoding='utf-8')

    merge_sha = 'cafebabe1234567890abcdef1234567890abcdef'
    existing_proposal = ship_state.build_revert_proposal(
        repo='me/demo', base='main', number=44, merge_commit=merge_sha,
        failed_runs=[{'databaseId': 810, 'attempt': 1, 'workflowName': 'Release Pipeline', 'conclusion': 'failure', 'url': 'https://gh/810'}],
        receipts=['810-1.json'], merge_method='MERGE',
    )
    ship_state.record_ship('me/demo#44', {
        'repo': 'me/demo', 'number': 44, 'branch': 'feat/after-merge-safety', 'base': 'main',
        'state': 'MERGED', 'merge_commit': merge_sha, 'revert_proposal': existing_proposal,
        'after_merge': {'merge_commit': merge_sha, 'base': 'main', 'status': 'red', 'runs': [], 'deployed': False},
    })
    ci_watch.pr_alert(
        'me/demo', 44,
        {'headRefName': 'main', 'url': 'https://github.com/me/demo/pull/44', 'title': 'Release PR'},
        'after-merge red on main (revert proposal needs approval)',
        ['Release Pipeline: failure'], None,
        kind=ship_state.after_merge_alert_kind(44), workflow='after-merge',
    )
    alert_key = 'me/demo|after-merge#44|main'
    assert alert_key in dict(ci_watch.alert_entries())

    mode = {'run_list': 'cancelled'}

    def fake_gh(args, cwd):
        if args[:2] == ['workflow', 'list']:
            return json.dumps([
                {'id': 11, 'name': 'CI', 'path': '.github/workflows/ci.yml'},
                {'id': 22, 'name': 'Release Pipeline', 'path': '.github/workflows/release.yml'},
            ])
        if args[:2] == ['run', 'list']:
            if mode['run_list'] == 'cancelled':
                return json.dumps([
                    {'databaseId': 811, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
                     'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://gh/811'},
                    {'databaseId': 812, 'attempt': 1, 'status': 'completed', 'conclusion': 'cancelled',
                     'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://gh/812'},
                ])
            if mode['run_list'] == 'query_error':
                raise subprocess.CalledProcessError(1, ['gh', 'run', 'list'], stderr='HTTP 502 Bad Gateway')
            if mode['run_list'] == 'success':
                return json.dumps([
                    {'databaseId': 811, 'attempt': 1, 'status': 'completed', 'conclusion': 'success',
                     'workflowName': 'CI', 'workflowDatabaseId': 11, 'url': 'https://gh/811'},
                    {'databaseId': 812, 'attempt': 2, 'status': 'completed', 'conclusion': 'success',
                     'workflowName': 'Release Pipeline', 'workflowDatabaseId': 22, 'url': 'https://gh/812'},
                ])
        raise AssertionError(f'Unexpected gh call: {args}')

    monkeypatch.setattr(ci_watch, 'gh', fake_gh)

    # 1a. Cancelled declared workflow stays inconclusive and preserves pending alert + revert proposal.
    rec_cancelled = ship_state.watch_after_merge(repo, 'me/demo', 44, merge_sha, base='main', sleep=lambda _: None)
    assert rec_cancelled['after_merge']['status'] == 'inconclusive'
    assert rec_cancelled['revert_proposal'] == existing_proposal
    assert alert_key in dict(ci_watch.alert_entries())

    # 1b. Cancelled declared workflow with no prior alert stays inconclusive without firing a revert proposal.
    rec_fresh_cancelled = ship_state.watch_after_merge(repo, 'me/demo', 45, merge_sha, base='main', sleep=lambda _: None)
    assert rec_fresh_cancelled['after_merge']['status'] == 'inconclusive'
    assert rec_fresh_cancelled['revert_proposal'] is None
    assert 'me/demo|after-merge#45|main' not in dict(ci_watch.alert_entries())

    # 2. Query failure with no declared workflows stays inconclusive (NOT no_runs), never fires or clears reverts.
    mode['run_list'] = 'query_error'
    rec_query_err_fresh = ship_state.watch_after_merge(
        repo, 'me/demo', 46, merge_sha, base='main', watch_workflows=[],
        every=1, limit=2, grace_rounds=1, sleep=lambda _: None,
    )
    assert rec_query_err_fresh['after_merge']['status'] == 'inconclusive'
    assert 'HTTP 502 Bad Gateway' in rec_query_err_fresh['after_merge']['query_error']
    assert rec_query_err_fresh['revert_proposal'] is None
    assert 'me/demo|after-merge#46|main' not in dict(ci_watch.alert_entries())

    rec_query_err_pending = ship_state.watch_after_merge(
        repo, 'me/demo', 44, merge_sha, base='main', watch_workflows=[],
        every=1, limit=2, grace_rounds=1, sleep=lambda _: None,
    )
    assert rec_query_err_pending['after_merge']['status'] == 'inconclusive'
    assert rec_query_err_pending['revert_proposal'] == existing_proposal
    assert alert_key in dict(ci_watch.alert_entries())

    # 3. Control: confirmed success marks green and clears the pending alert + revert proposal.
    mode['run_list'] = 'success'
    rec_green = ship_state.watch_after_merge(repo, 'me/demo', 44, merge_sha, base='main', sleep=lambda _: None)
    assert rec_green['after_merge']['status'] == 'green'
    assert rec_green['revert_proposal'] is None
    assert alert_key not in dict(ci_watch.alert_entries())
