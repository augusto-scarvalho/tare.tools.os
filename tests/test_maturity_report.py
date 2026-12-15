"""The lab must distinguish missing evidence and controls from a successful solution."""
import json
import xml.etree.ElementTree as ET

import pytest

from scripts.ops import run_maturity_lab as lab


@pytest.mark.parametrize('questions,repairs,valid', [(1, 1, True), (2, 1, False), (1, 2, False),
                                                    (True, 1, False), (None, 1, False)])
def test_browser_prompt_budget(questions, repairs, valid):
    case = ET.Element('testcase')
    props = ET.SubElement(case, 'properties')
    for key, value in dict(stage='DELIVERED', execution_questions=questions, repairs=repairs).items():
        ET.SubElement(props, 'property', name=key, value=json.dumps(value))
    assert (lab.assess('browser', case)['result'] == 'passed') is valid


def test_matrix_and_filters_are_stable():
    cases = lab.selection()
    assert len(cases) == 39
    assert len(set(cases.values())) == len(cases)
    assert len(lab.selection(mode='adverse')) == 12
    assert len(lab.selection(task='git-contract')) == 3
    assert len(lab.selection('node-retry', 'resume')) == 1
    assert all(key.startswith('ui-') for key in lab.JOURNEYS)


def test_project_journeys_are_opt_in_and_allow_individual_replay():
    cases = lab.selection(projects=True)
    assert not set(cases) & set(lab.selection())
    assert len(cases) == 33 and len(lab.REGRESSIONS) == 12
    assert len({selector.split('::')[-1] for selector in cases.values()}) == len(cases)
    assert all(len(lab.selection(mode=mode, projects=True)) == 7 for mode in lab.MODES)
    assert set(lab.TASKS).isdisjoint(lab.PROJECTS)
    assert len(set(lab.ALL_TASKS)) == len(lab.ALL_TASKS)
    for task in lab.PROJECTS:
        assert len(lab.selection(task)) == len(lab.MODES)
        for mode in lab.MODES:
            key = f'{task}-{mode}'
            assert lab.selection(task, mode) == {key: cases[key]}
            assert lab.selection(mode=mode, projects=True)[key] == cases[key]


def test_project_regressions_are_distinct_from_solutions_and_cannot_skip():
    for key in lab.REGRESSIONS:
        case = ET.Element('testcase')
        assert lab.assess(key, case)['verdict'] == 'regression'
        ET.SubElement(case, 'skipped', message='not installed')
        assert lab.assess(key, case)['result'] == 'skipped'


def fixture(tmp_path, mode, *, damage=None):
    selected = lab.selection('python-sum', mode)
    name = next(iter(selected.values())).split('::')[-1]
    props = dict(verdict='accepted', stage='DELIVERED', observation=765, expected=765, undo=True,
                 coordinator='PROPOSED', scripted_calls=12)
    if mode == 'adverse':
        props.update(observation=500, verdict='rejected')
    if mode == 'resume':
        props['resumed'] = True
    if damage == 'mismatch':
        props['observation'] = 500
    if damage in ('undo', 'resumed', 'stage', 'expected'):
        props.pop(damage)
    path = tmp_path / 'junit.xml'
    suite = ET.Element('testsuite')
    case = ET.SubElement(suite, 'testcase', name=name, time='1.2')
    properties = ET.SubElement(case, 'properties')
    for key, value in props.items():
        ET.SubElement(properties, 'property', name=key, value=json.dumps(value))
    if damage in ('failure', 'skipped', 'error'):
        ET.SubElement(case, damage, message='No browser installed.')
    if damage == 'duplicate':
        suite.append(case)
    if damage == 'unexpected':
        ET.SubElement(suite, 'testcase', name='other')
    if damage == 'property':
        properties[0].set('value', '{')
    if damage == 'truncated':
        path.write_text('<testsuite>')
    elif damage != 'missing':
        ET.ElementTree(suite).write(path)
    receipt = dict(exit_code=int(damage == 'exit'), scratch_removed=damage != 'cleanup', seconds=3)
    return lab.summarize(tmp_path, selected, receipt)


@pytest.mark.parametrize('damage', [
    'missing', 'unexpected', 'duplicate', 'truncated', 'property', 'mismatch', 'skipped', 'failure',
    'error', 'exit', 'cleanup', 'undo', 'resumed', 'stage', 'expected',
])
def test_partial_or_contradictory_evidence_never_passes(tmp_path, damage):
    report = fixture(tmp_path, 'resume', damage=damage)
    assert not report['complete']
    assert 'Incomplete' in lab.markdown({**report, 'revision': 'fake'})


def test_control_and_repeat_have_separate_outcomes(tmp_path):
    report = fixture(tmp_path, 'adverse')
    assert report['complete'] and report['scope'] == 'subset'
    assert report['outcomes'] == {'rejected': 1}
    assert fixture(tmp_path, 'normal')['outcomes'] == {'accepted': 1}
    baseline = tmp_path / 'report.json'
    baseline.write_text(json.dumps(report))
    before = lab.read_baseline(baseline, lab.selection('python-sum', 'adverse'))
    assert not lab.compare(report, before)
    assert lab.compare(fixture(tmp_path, 'adverse', damage='failure'), before) == [
        {'case': 'python-sum-adverse', 'before': 'passed', 'after': 'failed'}]
    with pytest.raises(ValueError, match='same cases'):
        lab.read_baseline(baseline, lab.selection())
    baseline.write_text(json.dumps({**report, 'offline': False}))
    with pytest.raises(ValueError, match='offline'):
        lab.read_baseline(baseline, lab.selection('python-sum', 'adverse'))
