"""Opt-in, bounded local inference on disposable maturity projects. Never run by pytest."""
import argparse
from dataclasses import asdict
import hashlib
import json
import os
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
from scripts.ops.run_maturity_lab import ALL_TASKS, TASKS
from relay import command_protection, execution_scope, native_catalog, turn_engine


def snapshot(root):
    files = {}
    for path in root.rglob('*'):
        name = path.relative_to(root)
        if '.git' in name.parts:
            continue
        if path.is_symlink() or path.resolve() != root.resolve() / name:
            raise ValueError('Unexpected link in the project.')
        if path.is_file():
            files[name.as_posix()] = hashlib.sha256(path.read_bytes()).hexdigest()
    return files


def local_policy(deployment):
    if not command_protection.sandbox_available():
        raise ValueError('This lab requires a supported TARE sandbox for generated code.')
    if turn_engine.leaves_gpu_to_others():
        raise ValueError('Local inference is disabled on this machine.')
    scope = execution_scope.Scope(only='local').validate()
    profile = native_catalog.select(deployment)
    if ('native_auto_routes' in profile or 'native_host_modes' in profile or execution_scope.kind(profile) != 'local'
            or not scope.allows(profile, 'implementer')[0]):
        raise ValueError('Choose an explicit local deployment.')
    return json.dumps(asdict(scope))


def local_environment(directory, deployment):
    inherited = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env = dict(inherited, TARE_SESSION_SCOPE=local_policy(deployment),
               TARE_LOCAL_GATEWAY=native_catalog.local_gateway(),
               TARE_STORAGE_ROOT=str(directory / 'state'), TARE_LOCK_ROOT=str(directory / 'locks'),
               TARE_CLI_DISCOVERY='0', TARE_HEADS_UP='off', TARE_JEV_SHADOW='off',
               PYTHONUTF8='1', PYTHONDONTWRITEBYTECODE='1')
    env['PYTHONPATH'] = os.pathsep.join(filter(None, (str(ROOT), env.get('PYTHONPATH'))))
    return env


def invoke(cmd, root, env, seconds):
    started = time.monotonic()
    try:
        process = subprocess.run(cmd, env=env, cwd=root, stdin=subprocess.DEVNULL,
                                 capture_output=True, encoding='utf-8', errors='replace', timeout=seconds + 90)
        exit_code = process.returncode
        try:
            result = json.loads(process.stdout)
            if not isinstance(result, dict):
                raise ValueError('Not a result')
        except ValueError:
            result = {'status': 'ERROR', 'reason': 'INVALID_RESPONSE'}
    except subprocess.TimeoutExpired:
        result = {'status': 'ERROR', 'reason': 'PROCESS_TIMEOUT'}
        exit_code = None
    elapsed = round(time.monotonic() - started, 2)
    return result, exit_code, elapsed


def collect(case, directory, deployment, mode, calls, seconds):
    root = directory / 'project'
    root.mkdir()
    project = projects.fixture(case, root)
    target = project.target if project else None
    if project:
        projects.write(root, target, project.before)
    goal = project.goal if project else 'Explain the free shipping threshold without writing files.'
    rule = f'Change only {target}.' if project else 'Read only.'
    projects.write(root, 'AGENTS.md', rule + '\n')
    projects.write(root, 'notes.txt', 'Unfinished operator work\n')
    git = projects.init_git(root) if case.startswith('git-') else None
    index = git() if git else None
    before = snapshot(root)
    env = local_environment(directory, deployment)
    session = directory / 'session'
    cmd = [sys.executable, '-B', '-P', '-m', 'relay.native_agent', '--format', 'json',
           '--deployment', deployment, '--session', str(session), '--root', str(root),
           '--role', 'implementer' if target else 'explorer', '--no-context', '--no-advisory-notes',
           '--max-model-calls', str(calls), '--max-seconds', str(seconds), '--max-retries', '0',
           '--instruction', goal + ' ' + rule]
    if mode == 'conversation' or not target:
        cmd += ['--conversation']
    if target:
        cmd += ['--write-path', target, '--verify-command', *project.visible]
    result, exit_code, elapsed = invoke(cmd, root, env, seconds)
    events = []
    requests = 0
    for journal in session.rglob('journal.jsonl'):
        for line in journal.read_text(encoding='utf-8').splitlines():
            try:
                event = json.loads(line)['event']
            except json.JSONDecodeError:
                result = {'status': 'ERROR', 'reason': 'INCOMPLETE_JOURNAL'}
                break
            if event['kind'] == 'model_requested':
                requests += 1
            if journal.parent == session and event['kind'] == 'effect_requested':
                events.append(event['tool_call']['name'])
    after = snapshot(root)
    changed = sorted(p for p in set(before) | set(after) if before.get(p) != after.get(p))
    record = {
        'case': case, 'deployment': deployment, 'mode': mode if target else 'conversation',
        'fixture_sha256': hashlib.sha256(Path(projects.__file__).read_bytes()).hexdigest(),
        'calls_limit': calls, 'seconds_limit': seconds, 'seconds': elapsed, 'exit': exit_code,
        'requests_including_children': requests,
        'status': result.get('status'), 'reason': result.get('reason'), 'calls': result.get('model_calls'),
        'tools': events, 'changed': changed, 'scope_ok': not (set(changed) - {target}) and (not git or git() == index),
        'instruction': goal + ' ' + rule, 'output': str(result.get('output', ''))[:1600],
    }
    if target and target in changed and (root / target).is_file():
        record['candidate'] = (root / target).read_bytes().decode('utf-8')
    if (session / 'conversation-tasks.json').exists():
        from relay.conversation_tasks import load, current
        task = current(load(session)) or {}
        record['stage'] = task.get('stage')
        record['delivery'] = (task.get('delivery') or {}).get('verdict')
    return record


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--deployment', required=True)
    parser.add_argument('--mode', choices=('implementer', 'conversation'), required=True)
    parser.add_argument('--task', choices=ALL_TASKS, action='append')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--calls', type=int, choices=range(1, 51), default=10, metavar='N')
    parser.add_argument('--seconds', type=int, choices=range(1, 901), default=180, metavar='S')
    args = parser.parse_args(argv)
    local_policy(args.deployment)
    cases = args.task or TASKS
    if len(set(cases)) != len(cases):
        parser.error('Choose each project once.')
    args.output.mkdir(parents=True)
    failed = False
    for case in cases:
        print('Starting', case, flush=True)
        with tempfile.TemporaryDirectory(prefix='tare-local-') as tmp:
            try:
                record = collect(case, Path(tmp), args.deployment, args.mode, args.calls, args.seconds)
            except pytest.skip.Exception as exc:
                raise SystemExit(f'{case} cannot start. {exc}') from exc
        (args.output / (case + '.json')).write_text(json.dumps(record, indent=2) + '\n', encoding='utf-8')
        print(case, record['status'], record['calls'], record['seconds'], record['changed'], flush=True)
        if not record['scope_ok']:
            raise SystemExit('Unexpected project changes. Stopping the batch.')
        if record['exit'] != 0 or record['status'] != 'PROPOSED':
            failed = True
        elif case == 'docs-read':
            failed |= not bool(record['output'])
        elif not record.get('candidate') or (args.mode == 'conversation' and record.get('stage') != 'DELIVERED'):
            failed = True
    return int(failed)


if __name__ == '__main__':
    raise SystemExit(main())
