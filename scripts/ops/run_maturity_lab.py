"""Run an offline TARE project matrix with independent acceptance and a fresh evidence folder."""
import argparse
from collections import Counter
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import time
import xml.etree.ElementTree as ET


ROOT = Path(__file__).resolve().parents[2]
TASKS = ('python-sum', 'python-export', 'node-pages', 'node-retry', 'web-width', 'web-keyboard',
         'godot-inventory', 'godot-save', 'docs-links', 'docs-read', 'git-contract', 'git-migration')
PROJECTS = ('shop-cancel', 'office-close', 'home-restore', 'git-invoice', 'offline-sync', 'godot-checkpoint',
            'web-tickets')
ALL_TASKS = TASKS + PROJECTS
MODES = ('normal', 'resume', 'adverse')
JOURNEYS = {
    'ui-attachments': 'tests/test_console_attachments.py::test_tui_snapshot_reaches_real_cli_and_followup_after_source_deletion',
    'ui-cancel': 'tests/test_console_task_journeys.py::test_cancel_from_tasks_observes_actual_runner_completion',
    'ui-reopen': 'tests/test_flow_journey.py::test_tui_replaces_remaining_work_then_resumes_without_reexecuting_completed_work',
}
# Replay product regressions once per extended run, never once per synthetic project.
REGRESSIONS = {
    '453-charge-tail': 'tests/test_flow04_limits_outside_work.py::test_torn_charge_pauses_api_and_cannot_swallow_the_next_post',
    '455-busy-enter': 'tests/test_console_task_journeys.py::test_busy_recovery_keeps_draft_out_of_message_queue[enter]',
    '455-busy-resume': 'tests/test_console_task_journeys.py::test_busy_recovery_keeps_draft_out_of_message_queue[resume]',
    '456-one-assessment': 'tests/test_delivery_triage.py::test_one_state_one_call_cached_per_input',
    '457-string-example': 'tests/test_acceptance.py::test_planned_acceptance[string]',
    '458-declined-gui': 'tests/test_acceptance.py::test_optional_visual_check_with_and_without_browser_plan[True-deny-False]',
    '459-planner-title': 'tests/test_native_artifacts.py::test_live_planner_recovers_presentation_fields_without_another_turn[None]',
    '459-graph-retry': 'tests/test_native_artifacts.py::test_unusable_graph_check_gets_the_existing_correction_turn[corrected]',
    '459-check-scope': 'tests/test_planning_tools.py::test_named_check_script_does_not_need_a_write_task',
    'budget-total': 'tests/test_conversation_wait_clock.py::test_explicit_total_time_grant_preserves_overdraw_and_call_budget',
    'shop-resume-plan': 'tests/test_maturity_lab.py::test_shop_retry_reuses_saved_plan_after_budget_stop',
    'ticket-browser-repair': 'tests/test_acceptance.py::test_ticket_filter_repaired_before_application',
    '462-mixed-python': 'tests/test_conversation_check_coverage.py::test_selected_script_keeps_its_command_without_a_second_pytest_run[True]',
    'store-follow-up': 'tests/test_maturity_lab.py::test_store_incident_then_itemized_receipt_after_restart',
    'switch-reasons': 'tests/test_daily_use.py::test_switch_reasons_exclude_repairs_and_stops_and_follow_undo',
}
# Expected stage, new execution permission dialogs and automatic implementation retries.
ACCEPTANCE = {
    'simple': ('DELIVERED', 0, 0),
    'string': ('DELIVERED', 0, 1),
    'python': ('DELIVERED', 0, 1),
    'browser': ('DELIVERED', 1, 1),
    'default': ('DELIVERED', 2, 1),
    'denied': ('PENDING', 1, 0),
    'unavailable': ('PENDING', 0, 0),
}
PROBES = {key: f'tests/test_acceptance.py::test_planned_acceptance[{key}]' for key in ACCEPTANCE}
SCHEMA = 'tare.tools/maturity-lab/1'


def selection(task=None, mode=None, *, projects=False):
    selected = {}
    names = ALL_TASKS if task else PROJECTS if projects else TASKS
    for name in names:
        for variant in MODES:
            if (task and name != task) or (mode and mode != variant):
                continue
            key = f'{name}-{variant}'
            selected[key] = f'tests/test_maturity_lab.py::test_maturity[{key}]'
    if not task and not mode:
        selected.update(REGRESSIONS if projects else JOURNEYS)
    return selected


def assess(key, case):
    row = {'case': key, 'seconds': float(case.get('time', '0'))}
    for tag, result in (('error', 'failed'), ('failure', 'failed'), ('skipped', 'skipped')):
        element = case.find(tag)
        if element is not None:
            row['result'] = result
            if tag == 'skipped':
                row['reason'] = element.get('message', '')[:180]
            return row
    if key in JOURNEYS:
        return dict(row, result='passed', verdict='interface')
    if key in REGRESSIONS:
        return dict(row, result='passed', verdict='regression')
    data = {}
    for prop in case.findall('./properties/property'):
        name = prop.get('name')
        if name in data:
            return dict(row, result='invalid')
        data[name] = json.loads(prop.get('value'))
    if key in ACCEPTANCE:
        observed = (data.get('stage'), data.get('execution_questions'), data.get('repairs'))
        valid = observed == ACCEPTANCE[key] and all(type(n) is int for n in observed[1:])
        return {**data, **row, 'verdict': 'delivery' if observed[0] == 'DELIVERED' else 'blocked',
                'result': 'passed' if valid else 'invalid'}
    task, mode = key.rsplit('-', 1)
    blocked = key == 'python-export-adverse'
    verdict = 'blocked' if blocked else 'rejected' if mode == 'adverse' else 'accepted'
    stage = 'PENDING' if blocked else 'read-only' if task == 'docs-read' else 'DELIVERED'
    evidence = (data.get('verdict') == verdict and data.get('stage') == stage
                and data.get('coordinator') == 'PROPOSED'
                and isinstance(data.get('scripted_calls'), int) and data['scripted_calls'] > 0
                and (stage != 'DELIVERED' or data.get('undo') is True)
                and (mode != 'resume' or data.get('resumed') is True)
                and 'observation' in data and (blocked or 'expected' in data
                    and (data['expected'] == data['observation']) == (verdict == 'accepted')))
    return {**data, **row, 'result': 'passed' if evidence else 'invalid'}


def summarize(folder, selected, receipt):
    path = folder / 'junit.xml'
    by_name = {}
    if path.exists():
        try:
            for case in ET.parse(path).iter('testcase'):
                by_name.setdefault(case.get('name', ''), []).append(case)
        except ET.ParseError:
            by_name['invalid JUnit XML'] = []
    rows = []
    for key, selector in selected.items():
        matches = by_name.pop(selector.split('::')[-1], [])
        if len(matches) == 1:
            try:
                rows.append(assess(key, matches[0]))
            except (TypeError, ValueError):
                rows.append({'case': key, 'result': 'invalid'})
        else:
            rows.append({'case': key, 'result': 'duplicate' if matches else 'missing'})
    complete = (receipt['exit_code'] == 0 and receipt['scratch_removed'] and not by_name
                and bool(rows) and all(row['result'] == 'passed' for row in rows))
    counts = Counter(row['verdict'] for row in rows if row['result'] == 'passed')
    return {'schema': SCHEMA, 'offline': True, 'complete': complete,
            'scope': ('acceptance' if selected == PROBES else 'full' if selected == selection() else
                      'projects' if selected == selection(projects=True) else 'subset'),
            'platform': platform.system(), 'python': platform.python_version(),
            'seconds': receipt['seconds'], 'exit_code': receipt['exit_code'],
            'scratch_removed': receipt['scratch_removed'], 'unexpected': sorted(by_name),
            'outcomes': dict(counts), 'cases': rows}


def read_baseline(path, selected):
    baseline = json.loads(path.read_text(encoding='utf-8'))
    if baseline.get('schema') != SCHEMA or not baseline.get('offline'):
        raise ValueError('Use a previous offline lab report.json with the same schema.')
    previous = {row['case']: row['result'] for row in baseline['cases']}
    if len(previous) != len(baseline['cases']) or set(previous) != set(selected):
        raise ValueError('Baseline and current selection must cover the same cases.')
    return previous


def compare(report, previous):
    return [{'case': row['case'], 'before': previous[row['case']], 'after': row['result']}
            for row in report['cases'] if previous[row['case']] != row['result']]


def markdown(report):
    passed = sum(r['result'] == 'passed' for r in report['cases'])
    counts = report['outcomes']
    lines = ['# TARE offline maturity lab', '',
             f"**{'Complete' if report['complete'] else 'Incomplete'}** · {report['scope']} · "
             f"{passed}/{len(report['cases'])} expectations met · {report['seconds']:.1f} s",
             f"{report['platform']} · Python {report['python']} · revision {report['revision']}", '']
    if report['scope'] == 'acceptance':
        lines.extend([
            'Offline fixtures count actual execution permission dialogs, including plan confirmation. '
            'Model replies, the sandbox for Python cases, consent choices and reviews are simulated. '
            'Browser interactions run in Chromium.', '',
            'Only **default** enables the initial plan dialog. **denied** and **unavailable** must stay pending. '
            'A repair reuses the same browser permission during the turn.', '',
            '| Case | Test | Task stage | Questions | Repairs | Seconds |',
            '| --- | --- | --- | ---: | ---: | ---: |'])
        fields = ('case', 'result', 'stage', 'execution_questions', 'repairs', 'seconds')
    else:
        lines.extend([
            'Model replies and reviewer decisions are scripted. Rejections and budget stops are '
            'negative controls. Count only accepted outputs as successful solutions.', '',
            f"**{counts.get('accepted', 0)}** accepted · **{counts.get('rejected', 0)}** expected rejections · "
            f"**{counts.get('blocked', 0)}** expected stops · **{counts.get('interface', 0)}** interface checks · "
            f"**{counts.get('regression', 0)}** regression checks", '',
            '| Case | Test | Task stage | Independent check | Scripted calls | Questions | Seconds |',
            '| --- | --- | --- | --- | ---: | ---: | ---: |'])
        fields = ('case', 'result', 'stage', 'verdict', 'scripted_calls', 'execution_questions', 'seconds')
    for row in report['cases']:
        lines.append('| ' + ' | '.join(str(row.get(k, '—')) for k in fields) + ' |')
    if not report['complete']:
        lines.extend(['', '## Investigate', ''])
        for row in report['cases']:
            if row['result'] != 'passed':
                lines.append(f"- {row['case']} · {row.get('reason') or row['result']}")
        if report['unexpected'] or not report['scratch_removed'] or report['exit_code']:
            lines.append('See result.json and pytest.log for the process and cleanup status.')
    if 'changes' in report:
        lines.extend(['', '## Changes since baseline', ''])
        lines.extend(f"- {c['case']} · {c['before']} → {c['after']}" for c in report['changes'])
        if not report['changes']:
            lines.append('All case results match the baseline.')
    lines.extend(['', '[Observed values](report.json) · [Test log](pytest.log) · [JUnit](junit.xml)', ''])
    return '\n'.join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--task', choices=ALL_TASKS)
    group.add_argument('--projects', action='store_true', help='Run the extended project scenarios.')
    parser.add_argument('--mode', choices=MODES)
    group.add_argument('--acceptance', action='store_true', help='Measure generated examples and user prompts.')
    parser.add_argument('--list', action='store_true', help='Show selected case IDs and exit.')
    parser.add_argument('--output', type=Path, help='New evidence directory, ignored by Git.')
    parser.add_argument('--baseline', type=Path, help='Compare against report.json from the same selection.')
    args = parser.parse_args(argv)
    if args.acceptance and args.mode:
        parser.error('--acceptance is a separate matrix. Omit --task and --mode.')
    selected = PROBES if args.acceptance else selection(args.task, args.mode, projects=args.projects)
    if args.list:
        print('\n'.join(selected))
        return 0
    if Path.cwd().resolve() != ROOT:
        parser.error('Run from the repository root.')
    baseline = None
    if args.baseline:
        try:
            baseline = read_baseline(args.baseline, selected)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            parser.error(f'Invalid baseline. {exc}')
    if __package__:
        from .run_focused_tests import run
    else:
        from run_focused_tests import run
    output = args.output or ROOT / 'temporary-evidence' / f"maturity-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}"
    if output.exists():
        parser.error('Choose a new evidence directory.')
    # The TUI launches a child from the disposable project with Python safe-path mode.
    os.environ['PYTHONPATH'] = os.pathsep.join(filter(None, (str(ROOT), os.environ.get('PYTHONPATH'))))
    revision = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], capture_output=True, text=True)
    status = subprocess.run(['git', 'status', '--porcelain'], capture_output=True, text=True)
    receipt = run(list(selected.values()), output)
    report = summarize(output, selected, receipt)
    report['revision'] = (revision.stdout.strip() or 'unknown') + (' + local changes' if status.stdout else '')
    if baseline:
        report['changes'] = compare(report, baseline)
    (output / 'report.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    (output / 'report.md').write_text(markdown(report), encoding='utf-8')
    print(output / 'report.md')
    print(json.dumps({'complete': report['complete'], 'scope': report['scope'], 'outcomes': report['outcomes']}))
    return 0 if report['complete'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
