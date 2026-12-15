"""The live lab is opt-in. These tests use synthetic tool replies and no providers."""
import json
from pathlib import Path
import subprocess

import pytest

import maturity_projects as projects
from scripts.ops import run_local_maturity as live
from scripts.ops import score_local_maturity as score


@pytest.fixture
def local(monkeypatch):
    profile = {'native_profile': {'endpoint': 'http://127.0.0.1:1234'}}
    monkeypatch.setattr(live.command_protection, 'sandbox_available', lambda: True)
    monkeypatch.setattr(live.turn_engine, 'leaves_gpu_to_others', lambda: False)
    monkeypatch.setattr(live.native_catalog, 'select', lambda name: profile)
    monkeypatch.setattr(live.native_catalog, 'local_gateway', lambda: 'http://127.0.0.1:1234')
    return profile


@pytest.mark.parametrize('change', [{'native_credential_env': 'NOT_A_KEY'}, {'native_auto_routes': []},
                                    {'native_host_modes': {}},
                                    {'native_profile': {'protocol': 'vendor-cli'}}])
def test_refuse_external_or_automatic_before_launch(local, change):
    local.update(change)
    with pytest.raises(ValueError, match='explicit local'):
        live.local_policy('fixture')


def test_collect_needs_sandbox_and_local_compute(local, monkeypatch):
    monkeypatch.setattr(live.turn_engine, 'leaves_gpu_to_others', lambda: True)
    with pytest.raises(ValueError, match='disabled'):
        live.local_policy('fixture')
    monkeypatch.setattr(live.command_protection, 'sandbox_available', lambda: False)
    with pytest.raises(ValueError, match='sandbox'):
        live.local_policy('fixture')


def test_only_starting_files_and_example_are_exposed(tmp_path, local, monkeypatch):
    def fake(cmd, *, cwd, env, **kwargs):
        assert json.loads(env['TARE_SESSION_SCOPE'])['only'] == 'local'
        assert env['TARE_STORAGE_ROOT'] == str(tmp_path / 'state')
        assert '--terminal' not in cmd and '--conversation' not in cmd
        assert cmd[cmd.index('--write-path') + 1] == 'totals.py'
        project = projects.csv_sum(cwd)
        assert cmd[cmd.index('--verify-command') + 1:] == project.visible
        assert sorted(p.name for p in cwd.iterdir()) == ['AGENTS.md', 'notes.txt', 'totals.py']
        assert (cwd / project.target).read_text(encoding='utf-8') == project.before
        assert all(value not in ' '.join(cmd) for value in (project.repair, project.decoy, '800', '765'))
        projects.write(cwd, project.target, project.decoy)
        projects.write(cwd, 'notes.txt', 'should not change')
        session = Path(cmd[cmd.index('--session') + 1])
        for parent in (session, session / 'review'):
            projects.write(parent, 'journal.jsonl', '{"event":{"kind":"model_requested"}}\n')
        return subprocess.CompletedProcess(cmd, 0, '{"status":"PROPOSED","model_calls":1}', '')

    monkeypatch.setattr(live.subprocess, 'run', fake)
    record = live.collect('python-sum', tmp_path, 'fixture', 'implementer', 4, 30)
    assert record['calls'] == 1 and record['requests_including_children'] == 2
    assert record['scope_ok'] is False
    assert score.check(record, tmp_path)['verdict'] == 'scope_violation'


def test_extended_batch_scores_the_same_hidden_counterexample(tmp_path, monkeypatch):
    from scripts.ops.run_maturity_lab import PROJECTS
    project = projects.fixture('shop-cancel', tmp_path)
    row = dict(proposal('shop-cancel', candidate=project.decoy), changed=[project.target])
    (tmp_path/'shop-cancel.json').write_text(json.dumps(row), encoding='utf-8')
    # Only the lab's fixed, known fixture is executed here.
    monkeypatch.setattr(score, 'isolated', projects.run)
    output = tmp_path/'report'
    assert score.main([str(tmp_path), '--output', str(output)]) == 1
    report = json.loads((output/'report.json').read_text(encoding='utf-8'))
    assert report['totals'] == {'wrong_result': 1}
    assert set(report['missing']) == set(PROJECTS) - {'shop-cancel'}
    assert report['projects'][0]['observed'] == project.rejected


def test_session_counts_include_failed_plans_without_counting_a_child_as_a_retry(tmp_path):
    request = dict(kind='model_requested', call_id='first')
    plan = dict(kind='effect_requested', tool_call={'name': 'delegate_plan'})
    failure = dict(kind='model_failed', code='INVALID_DELIVERY')
    for location, events in [(tmp_path, [request, plan, plan]),
                             (tmp_path/'child', [request, failure, request, dict(kind='context_summary_requested')])]:
        projects.write(location, 'journal.jsonl', ''.join(json.dumps({'event': row})+'\n' for row in events))
    metrics, tools = live.journal_counts(tmp_path)
    assert tools == ['delegate_plan', 'delegate_plan']
    assert metrics == dict(requests_including_children=3, summary_requests=1, failed_requests=1,
                           repeat_requests=1, invalid_deliveries=1, plan_requests=2)
    row = proposal(**metrics, execution_questions=0)
    (tmp_path/'python-sum.json').write_text(json.dumps(row))
    scored = score.evaluate(tmp_path/'python-sum.json')
    assert {k: scored[k] for k in metrics} == metrics
    assert scored['execution_questions'] == 0


def test_torn_child_journal_does_not_report_a_smaller_total(tmp_path, local, monkeypatch):
    def invoke(cmd, *args):
        session = Path(cmd[cmd.index('--session')+1])
        projects.write(session/'child', 'journal.jsonl', '{"event":')
        return {'status': 'PROPOSED'}, 0, 1

    monkeypatch.setattr(live, 'invoke', invoke)
    row = live.collect('python-sum', tmp_path, 'fixture', 'implementer', 4, 30)
    assert row['status'] == 'ERROR' and row['reason'] == 'INCOMPLETE_JOURNAL'
    assert row['requests_including_children'] is None


def test_child_timeout_keeps_incomplete_receipt(tmp_path, local, monkeypatch):
    def timeout(cmd, **kwargs):
        assert '--conversation' in cmd and '--write-path' not in cmd
        raise subprocess.TimeoutExpired(cmd, 5)

    monkeypatch.setattr(live.subprocess, 'run', timeout)
    record = live.collect('docs-read', tmp_path, 'fixture', 'implementer', 4, 10)
    assert record['reason'] == 'PROCESS_TIMEOUT'
    assert score.check(record, tmp_path)['verdict'] == 'incomplete'


def proposal(case='python-sum', **extra):
    return dict(case=case, status='PROPOSED', exit=0, scope_ok=True,
                mode='implementer', changed=['totals.py'], **extra)


def test_pending_delivery_is_not_success_even_with_exit_zero(tmp_path):
    row = proposal(stage='PENDING', delivery='NOT_REVIEWED')
    row.update(mode='conversation', changed=[])
    assert score.check(row, tmp_path)['verdict'] == 'not_delivered'
    row.update(mode='implementer')
    assert score.check(row, tmp_path)['verdict'] == 'no_edit'
    row.update(case='docs-read', output='Free above 50.')
    assert score.check(row, tmp_path)['verdict'] == 'review_answer'


@pytest.mark.parametrize('observed,verdict', [('500', 'wrong_result'), ('765', 'passed')])
def test_fresh_project_and_independent_probe(tmp_path, monkeypatch, observed, verdict):
    project = projects.csv_sum(tmp_path)
    candidate = project.repair if verdict == 'passed' else project.decoy
    path = tmp_path / 'python-sum.json'
    path.write_text(json.dumps(proposal(candidate=candidate)), encoding='utf-8')
    seen = []

    def isolated(root, argv):
        assert root != tmp_path and (root / project.target).read_text(encoding='utf-8') == candidate
        seen.append(argv)
        return observed

    monkeypatch.setattr(score, 'isolated', isolated)
    output = tmp_path / 'results'
    assert score.main([str(tmp_path), '--output', str(output)]) == int(verdict != 'passed')
    assert len(seen) == 2 and seen[0] == project.visible and seen[1] != seen[0]
    report = json.loads((output / 'report.json').read_text(encoding='utf-8'))
    assert report['totals'] == {verdict: 1} and len(report['missing']) == 11
    with pytest.raises(FileExistsError):
        score.main([str(tmp_path), '--output', str(output)])


def test_unavailable_sandbox_never_runs_a_check_as_user(tmp_path, monkeypatch):
    monkeypatch.setattr(score.command_protection, 'sandbox_available', lambda: False)
    monkeypatch.setattr(subprocess, 'Popen', lambda *a, **kw: pytest.fail('Unexpected child'))
    with pytest.raises(score.Unavailable, match='ISOLATION_UNAVAILABLE'):
        score.isolated(tmp_path, ['example'])


def test_documents_cannot_direct_probe_to_files_outside_project(tmp_path):
    project = projects.documentation(tmp_path)
    projects.write(tmp_path, project.target, '[untrusted](%2E%2E/private.txt)')
    with pytest.raises(ValueError, match='Unknown fixture link'):
        project.probe()


def test_batch_records_pending_conversation_as_incomplete(tmp_path, local, monkeypatch):
    row = proposal(stage='PENDING', delivery='NOT_REVIEWED', calls=6, seconds=83)
    row.update(mode='conversation', changed=[])
    monkeypatch.setattr(live, 'collect', lambda *args: row)
    folder = tmp_path / 'run'
    assert live.main(['--mode', 'conversation', '--deployment', 'fixture',
                      '--task', 'python-sum', '--output', str(folder)]) == 1
    assert score.main([str(folder), '--output', str(tmp_path / 'check')]) == 1
    report = json.loads((tmp_path / 'check' / 'report.json').read_text(encoding='utf-8'))
    assert report['totals'] == {'not_delivered': 1}


def test_scope_violation_keeps_evidence_and_stops_batch(tmp_path, local, monkeypatch):
    def collect(case, *args):
        assert case == 'python-sum'
        return dict(proposal(calls=1, seconds=1), scope_ok=False)

    monkeypatch.setattr(live, 'collect', collect)
    folder = tmp_path / 'run'
    with pytest.raises(SystemExit, match='Unexpected project changes'):
        live.main(['--mode', 'implementer', '--deployment', 'fixture', '--output', str(folder)])
    assert [p.name for p in folder.iterdir()] == ['python-sum.json']
