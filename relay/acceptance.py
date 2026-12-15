"""Compile bounded planner examples. They grant no paths, commands or write authority."""
import json
from pathlib import Path
import subprocess

from .browser_acceptance import MIME

BROWSER = 'tare-browser'
PYTHON = 'tare-examples'


def guidance(*, browser):
    from .command_protection import sandbox_available
    text = ('Reuse relevant test_paths and available checks first. Skip examples for wording, docs, or covered '
            'changes. For uncovered behavior give one small plan-level example with synthetic data if available. ')
    text += ('Use python_examples for a pure function in a planned file. Each outer args_json item is one '
             'positional argument. For a single list use [[20,3]]. For two numbers use '
             '[{"path":"totals.py","function":"net","args_json":"[20,3]","expected_json":"17"}]. '
             if sandbox_available() else 'No sandbox. Omit python_examples. ')
    text += ('For self-contained static index.html use browser_steps, e.g. '
             '[{"action":"click","text":"Pay"},{"action":"expect","text":"Paid"}]. Use exact UI text. '
             'No servers or external assets. Cite existing local inputs. '
             if browser else 'Omit browser_steps. ')
    return text + ('Do not add scope, files or persistent checks just for these examples. '
                   'Leave unsupported checks in remaining. ')


def compile_plan(plan, unit):
    """Examples are scoped to the aggregate delivery. Never widen a split unit's authority."""
    targets = set(unit['target_paths']) - set(unit.get('delete_paths', ()))
    examples = {}
    if cases := plan.get('python_examples'):
        if any(c['path'] not in targets for c in cases):
            raise ValueError('Python examples must address retained files in the plan.')
        examples['python'] = list({json.dumps(c, sort_keys=True): c for c in cases}.values())
    if steps := plan.get('browser_steps'):
        reads = {s['path'] for s in plan.get('sources', []) if s['repository'] == unit['repository']}
        files = sorted(p for p in (targets | reads) - set(unit.get('delete_paths', ()))
                       if Path(p).suffix.lower() in MIME and not any(s.startswith('.') for s in p.split('/')))
        if 'index.html' not in files or not targets.intersection(files) or len(files) > 32:
            raise ValueError('Browser steps require a planned static change with index.html and up to 32 assets.')
        examples['browser'] = {'files': files, 'steps': steps}
    if len(json.dumps(examples)) > 8000:
        raise ValueError('Keep the executable examples and static inputs within 8000 characters.')
    return examples


def browser_check(root, spec):
    from .turn_engine import project_python
    runner = str(Path(__file__).with_name('browser_acceptance.py').resolve())
    return {'argv': [project_python(root), '-I', '-B', '-X', 'utf8', runner,
                     json.dumps(spec, separators=(',', ':'), sort_keys=True)],
            'description': 'Run the planned offline Chromium journey at 1280 and 360 px on the candidate. '
                           'Save two screenshots. Requires Playwright.',
            'timeout_seconds': 45, 'repair_on_failure': True}


# The payload is a separate argument. Only this fixed program is executable and only inside
# the host's sandbox. Distinguish an early sys.exit(0) from a completed comparison.
_PROGRAM = """import contextlib, json, os, runpy, sys
cases = json.loads(sys.argv.pop())
# -I ignores PYTHONPATH and the working directory. Restore only the sandboxed project root.
sys.path.insert(0, os.getcwd())
def canonical(value):
    return json.dumps(value, sort_keys=True, allow_nan=False)
for i, case in enumerate(cases, 1):
    try:
        with contextlib.redirect_stdout(None), contextlib.redirect_stderr(None):
            scope = runpy.run_path(case['path'])
            actual = scope[case['function']](*json.loads(case['args_json']))
            passed = canonical(actual) == canonical(json.loads(case['expected_json']))
    except (ImportError, OSError, SystemExit):
        raise SystemExit(2)
    except Exception as error:
        print('EXAMPLE', i, type(error).__name__)
        raise SystemExit(1)
    if not passed:
        # Keep strings and structured values out of diagnostics. A numeric difference helps with totals.
        observed = str(actual)[:48] if type(actual) in (int, float) else 'mismatch'
        print('EXAMPLE', i, observed)
        raise SystemExit(1)
print('PASSED', len(cases))
"""


def python_check(cases, *, root, tree, job, config, unit, deployment, control, stop):
    """After ordinary checks only. No red baseline dialog, worker verifier or outside-sandbox fallback."""
    from .command_protection import conversation_verifier, sandbox_available
    from .turn_engine import project_python
    if not control or not sandbox_available() or stop():
        return 'inconclusive', 'Python examples require an active sandbox.'
    argv = [project_python(root), '-I', '-B', '-c', _PROGRAM, json.dumps(cases, separators=(',', ':'))]
    run = None
    try:
        # Ordinary checks resume after review. Their open journal and scratch must
        # not be shared with this separate verifier while its checks run.
        run = conversation_verifier(control, Path(job)/'python-examples', config, deployment, tree, unit,
                                    {PYTHON: argv}, read_only=True, cancelled=stop)
        done = run(argv, cwd=tree, timeout=12, stdin=subprocess.DEVNULL, capture_output=True,
                   text=True, errors='replace')
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        return 'inconclusive', f'Sandboxed examples could not finish ({type(exc).__name__}).'
    finally:
        if callable(getattr(run, 'close', None)):
            run.close()
    if (getattr(done, 'execution_limitation', None) or getattr(done, 'sandbox_blocked', None)
            or getattr(done, 'isolation', None) or stop()):
        return 'inconclusive', 'The sandbox could not complete the examples.'
    marker = done.stdout.strip()
    if done.returncode == 0 and marker == f'PASSED {len(cases)}':
        return 'green', f'{len(cases)} Python examples passed in the sandbox.'
    if done.returncode == 1:
        for i, case in enumerate(cases, 1):
            if marker.startswith(f'EXAMPLE {i} '):
                outcome = marker.split()[-1][:60]
                args = json.loads(case['args_json'])
                # Show the same positional call as the sandbox. A list of rows and several
                # row arguments must never be confused or silently retried as each other.
                call = case['function'] + '(' + ', '.join(map(repr, args)) + ')'
                return 'red', (f'Python example {i} failed for {call} ({len(args)} positional arguments). '
                               f'Expected {case["expected_json"]}, observed {outcome}.')
    return 'inconclusive', 'No complete example result. Check the Python environment and module imports.'
