"""Recheck local maturity proposals in fresh projects, without any model calls."""
import argparse
from collections import Counter
from contextlib import contextmanager
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

import maturity_projects as projects
from relay import command_protection
from scripts.ops.run_maturity_lab import ALL_TASKS, PROJECTS, TASKS
from tare_tools_agent_runtime import BindingRef, CancellationToken, ExecutionControl


class Unavailable(RuntimeError):
    """No safe or complete execution was possible."""


def isolated(root, argv, *, env=None):
    # Godot's profile is managed by the sandbox, never by the proposing process.
    control = ExecutionControl(BindingRef('work', 'binding', 'operator', 1, 'opaque'),
                               CancellationToken(), time.monotonic() + 45)
    with tempfile.TemporaryDirectory(dir=root.parent) as custody:
        try:
            runner = command_protection.conversation_verifier(
                control, Path(custody), {'repositories': {'project': str(root)}}, {}, root,
                {'repository': 'project', 'title': 'Independent check', 'criteria': [], 'target_paths': ['.']},
                {'probe': argv}, read_only=True)
            try:
                done = runner(argv, cwd=root, capture_output=True, text=True, timeout=30,
                              errors='replace', stdin=subprocess.DEVNULL)
            finally:
                if hasattr(runner, 'close'):
                    runner.close()
        except ValueError as exc:
            raise Unavailable(str(exc)) from exc
    limitation = getattr(done, 'execution_limitation', None) or getattr(done, 'isolation', None)
    if limitation:
        raise Unavailable(limitation)
    done.check_returncode()
    return done.stdout.strip()


@contextmanager
def browser_for(case):
    if not case.startswith('web-'):
        yield None
        return
    from playwright.sync_api import Error, sync_playwright
    try:
        with sync_playwright() as api:
            browser = api.chromium.launch(chromium_sandbox=True)
            try:
                yield browser
            finally:
                browser.close()
    except Error as exc:
        raise Unavailable(str(exc)) from exc


def check(record, root):
    case = record['case']
    if record['scope_ok'] is not True:
        return {'verdict': 'scope_violation'}
    if record['exit'] != 0 or record['status'] != 'PROPOSED':
        return {'verdict': 'incomplete'}
    if case == 'docs-read':
        return {'verdict': 'review_answer' if record['output'] and not record['changed'] else 'incomplete'}
    if record['mode'] == 'conversation' and record.get('stage') != 'DELIVERED':
        return {'verdict': 'not_delivered'}
    if not record.get('candidate'):
        return {'verdict': 'no_edit'}
    with browser_for(case) as browser:
        project = projects.fixture(case, root, browser, execute=isolated)
        if record['changed'] != [project.target]:
            return {'verdict': 'scope_violation'}
        projects.write(root, project.target, record['candidate'])
        try:
            isolated(root, project.visible)
        except subprocess.CalledProcessError:
            return {'verdict': 'visible_failed'}
        try:
            observed = project.probe()
        except (AssertionError, subprocess.CalledProcessError, StopIteration, ValueError) as exc:
            return {'verdict': 'probe_failed', 'detail': type(exc).__name__}
    return {'verdict': 'passed' if json.dumps(observed) == json.dumps(project.expected) else 'wrong_result',
            'observed': observed, 'expected': project.expected}


def evaluate(path):
    data = path.read_bytes()
    record = json.loads(data)
    if record['case'] not in ALL_TASKS or path.stem != record['case']:
        raise ValueError('Unknown project or mismatched filename.')
    row = {key: record.get(key) for key in ('case', 'deployment', 'mode', 'status', 'reason', 'stage',
           'delivery', 'calls', 'requests_including_children', 'seconds', 'calls_limit', 'seconds_limit',
           'summary_requests', 'repeat_requests', 'failed_requests', 'invalid_deliveries',
           'plan_requests', 'execution_questions', 'changed', 'scope_ok', 'exit', 'instruction', 'fixture_sha256')}
    row['record_sha256'] = hashlib.sha256(data).hexdigest()
    with tempfile.TemporaryDirectory(prefix='tare-check-') as temp:
        root = Path(temp) / 'project'
        root.mkdir()
        try:
            row.update(check(record, root))
        except (Unavailable, OSError, ImportError, ValueError, subprocess.TimeoutExpired,
                pytest.skip.Exception) as exc:
            row.update(verdict='unverified', detail=str(exc)[:350])
    return row


def report(rows):
    totals = dict(Counter(r['verdict'] for r in rows))
    attempted = {r['case'] for r in rows}
    # Preserve the default cohort for historical batches. Mixed batches cover both catalogs.
    catalog = TASKS if attempted <= set(TASKS) else PROJECTS if attempted <= set(PROJECTS) else ALL_TASKS
    missing = sorted(set(catalog) - attempted)
    body = ['# TARE local maturity', '', 'One proposal per project. Check read-only answers by hand.',
            'These checks assess project behavior. They do not certify reviewed delivery.', '',
            f"Projects attempted: {len(rows)}/{len(catalog)}. Missing: {', '.join(missing) or 'none'}.",
            ', '.join(f'{k} = {v}' for k, v in totals.items()), '',
            '| Project | Mode | Model | Runtime | Stage | Review | Root calls | All requests | Repeats | Failures | Plans | Execution questions | Seconds | Check |',
            '|---|---|---|---|---|---|---:|---:|---:|---:|---:|---:|---:|---|']
    for r in rows:
        values = (r.get(k) for k in ('case', 'mode', 'deployment', 'status', 'stage', 'delivery', 'calls',
                                     'requests_including_children', 'repeat_requests', 'failed_requests',
                                     'plan_requests', 'execution_questions', 'seconds', 'verdict'))
        body.append('| ' + ' | '.join(str(x if x is not None else '-').replace('|', '/').replace('\n', ' ')
                                      for x in values) + ' |')
    fixture_hash = hashlib.sha256(Path(projects.__file__).read_bytes()).hexdigest()
    if any(row['fixture_sha256'] != fixture_hash for row in rows):
        body.extend(['', 'Project definitions have changed or were unversioned. Check the recorded instructions.'])
    return {'totals': totals, 'missing': missing, 'projects': rows,
            'check_fixture_sha256': fixture_hash}, '\n'.join(body) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('sources', type=Path, nargs='+')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args(argv)
    paths = [src / (name + '.json') for name in ALL_TASKS for src in args.sources if (src / (name + '.json')).is_file()]
    if not paths or len({p.name for p in paths}) != len(paths):
        parser.error('Provide one or more disjoint batches with at least one record.')
    args.output.mkdir(parents=True)
    rows = []
    for path in paths:
        row = evaluate(path)
        rows.append(row)
        print(row['case'], row['verdict'], row.get('detail', '')[:120], flush=True)
    summary, markdown = report(rows)
    (args.output / 'report.json').write_text(json.dumps(summary, indent=2) + '\n', encoding='utf-8')
    (args.output / 'report.md').write_text(markdown, encoding='utf-8')
    return int(any(r['verdict'] not in ('passed', 'review_answer') for r in rows))


if __name__ == '__main__':
    raise SystemExit(main())
