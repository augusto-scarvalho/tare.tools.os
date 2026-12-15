"""Declared pytest coverage avoids a duplicate runner, without accepting filters as full coverage."""
import os
import subprocess
import sys
import pytest
from relay import work_units


def project_python(tmp_path):
    runner=tmp_path/'.venv/Scripts/python.exe'
    runner.parent.mkdir(parents=True)
    runner.write_bytes(b'Compiler fixture only; never executed.')
    return str(runner)


@pytest.mark.parametrize('local,contents,configured', [
    (None, '', False),
    ('setup.cfg', '[metadata]\nname = shop\n', False),
    ('tests/setup.cfg', '[metadata]\n# [tool:pytest]\nname = shop\n', False),
    ('tox.ini', '[tox]\nenvlist = py\n', False),
    ('pyproject.toml', '[project]\nname = "shop"\n', False),
    ('pytest.ini', '[pytest]\npython_functions = scenario_*\n', True),
    ('tests/pytest.ini', '[pytest]\npython_functions = scenario_*\n', True),
    ('setup.cfg', '[tool:pytest]\npython_functions = scenario_*\n', True),
    ('tests/tox.ini', '[pytest]\npython_functions = scenario_*\n', True),
    ('pyproject.toml', '[tool.pytest.ini_options]\npython_functions = "scenario_*"\n', True),
])
def test_automatic_pytest_stays_in_the_candidate(tmp_path, monkeypatch, local, contents, configured):
    monkeypatch.setattr('relay.turn_engine.project_python', lambda path: sys.executable)
    (tmp_path/'pyproject.toml').write_text('[tool.pytest.ini_options]\naddopts = "--unrelated-project"\n')
    (tmp_path/'conftest.py').write_text("raise AssertionError('unrelated project')\n")
    root = tmp_path/'candidate'
    (root/'tests').mkdir(parents=True)
    if local:
        (root/local).write_text(contents)
    scope = (root/local).parent if configured else root
    (scope/'conftest.py').write_text("import pytest\n@pytest.fixture\ndef value(): return 42\n")
    name = 'scenario_order' if configured else 'test_order'
    path = 'tests/test_order.py'
    (root/path).write_text(f'def {name}(value): assert value == 42\n')
    config = {'conversation_flow': True, 'repositories': {'repo': str(root)}, 'verifiers': {}}
    commands = work_units.checks(config, {'verifiers': [], 'test_paths': [path+'::'+name]}, 'repo', root)
    argv = commands['pytest-tests:'+path]
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTEST_ADDOPTS='')
    result = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0 and '1 passed' in result.stdout, result.stdout + result.stderr


def test_planned_setup_cfg_is_isolated_before_and_after_adding_pytest_settings(tmp_path):
    (tmp_path/'pytest.ini').write_text('[pytest]\naddopts = --unrelated-project\n')
    root = tmp_path/'candidate'
    root.mkdir()
    (root/'setup.cfg').write_text('[metadata]\nname = shop\n')
    (root/'test_order.py').write_text('def test_order(): pass\ndef scenario_price(): pass\n')
    unit = {'target_paths': ['setup.cfg']}
    argv = work_units._candidate_pytest(root, unit, sys.executable, ['test_order.py'])
    env = dict(os.environ, PYTEST_DISABLE_PLUGIN_AUTOLOAD='1', PYTEST_ADDOPTS='')
    for count in (1, 2):
        if count == 2:
            (root/'setup.cfg').write_text('[tool:pytest]\npython_functions = test_* scenario_*\n')
        result = subprocess.run(argv, cwd=root, env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0 and f'{count} passed' in result.stdout, result.stdout + result.stderr


def test_planned_pytest_config_only_affects_its_suite(tmp_path):
    unit = {'target_paths': ['other/pytest.ini']}
    for suite in ('tests', 'other'):
        argv = work_units._candidate_pytest(tmp_path, unit, sys.executable, [suite+'/test_order.py'])
        assert ('-c' in argv) == (suite == 'tests')


@pytest.mark.parametrize('tail,duplicate',[
    (['tests/test_a.py','-q','--basetemp=.pytest_cache'],True),
    (['--quiet','tests/test_a.py'],True),
    (['tests/test_a.py','--basetemp','owned-scratch'],True),
    (['tests/test_a.py','-k','one_case'],False),
    (['tests/test_a.py','-m','slow'],False),
    (['tests/test_a.py','--ignore=tests/test_a.py'],False),
    (['tests/test_a.py::test_one'],False),
    (['tests/test_b.py'],False),
    (['tests/test_a.py','--basetemp'],False),
    (['tests/test_a.py','--some-plugin-option'],False),
])
def test_only_a_declared_unfiltered_matching_scope_replaces_the_automatic_check(tmp_path,tail,duplicate):
    explicit=[project_python(tmp_path),'-B','-m','pytest',*tail]
    config={'conversation_flow':True,'repositories':{'repo':str(tmp_path)},
            'verifiers':{'check':{'repository':'repo','argv':explicit}}}
    unit={'verifiers':['check'],'test_paths':['tests/test_a.py']}
    compiled=work_units.checks(config,unit,'repo',tmp_path)
    assert ('pytest-tests:tests/test_a.py' not in compiled)==duplicate
    # Original configured commands remain authoritative, including their flags.
    assert compiled['check'][:len(explicit)]==explicit


def test_explicitly_requested_checks_and_nonpytest_commands_are_preserved(tmp_path):
    argv=[project_python(tmp_path),'-B','-m','pytest','tests/test_a.py','-q']
    config={'conversation_flow':True,'repositories':{'repo':str(tmp_path)},'verifiers':{
        'first':{'repository':'repo','argv':argv},'second':{'repository':'repo','argv':argv},
        'lint':{'repository':'repo','argv':[sys.executable,'-m','ruff','check','tests/test_a.py']}}}
    unit={'verifiers':['first','second','lint'],'test_paths':['tests/test_a.py']}
    assert set(work_units.checks(config,unit,'repo',tmp_path))=={'first','second','lint'}


def test_another_python_environment_does_not_supply_the_automatic_check(tmp_path):
    project_python(tmp_path)
    config={'conversation_flow':True,'repositories':{'repo':str(tmp_path)},'verifiers':{
        'check':{'repository':'repo','argv':[sys.executable,'-m','pytest','tests/test_a.py']}}}
    unit={'verifiers':['check'],'test_paths':['tests/test_a.py']}
    assert set(work_units.checks(config,unit,'repo',tmp_path))=={'check','pytest-tests:tests/test_a.py'}


@pytest.mark.parametrize('with_suite', [False, True])
def test_selected_script_keeps_its_command_without_a_second_pytest_run(tmp_path, with_suite):
    python = project_python(tmp_path)
    (tmp_path/'checks').mkdir()
    (tmp_path/'checks'/'stock.py').write_text('from orders import stock\nassert stock() == 5\n')
    other = 'tests/test_other.py' if with_suite else 'other.py'
    if with_suite:
        (tmp_path/'tests').mkdir()
    (tmp_path/other).write_text('def test_order(): assert True\n')
    argv = [python, '-I', '-B', 'checks/stock.py']
    config = {'conversation_flow': True, 'repositories': {'repo': str(tmp_path)},
              'verifiers': {'stock': {'repository': 'repo', 'argv': argv}}}
    unit = {'verifiers': ['stock'], 'test_paths': ['checks/stock.py', other + '::test_order']}
    planned = {}
    commands = work_units.checks(config, unit, 'repo', tmp_path, planned)
    assert set(commands) == {'stock', 'pytest-tests:' + other}
    assert commands['stock'] == argv
    assert other + '::test_order' in commands['pytest-tests:' + other]
    assert planned == {'pytest-tests:' + other: [other]}
    assert unit['test_paths'][0] == 'checks/stock.py'
    unselected = work_units.checks(config, {**unit, 'verifiers': []}, 'repo', tmp_path)
    assert set(unselected) == {'pytest-tests:checks/stock.py', 'pytest-tests:' + other}


@pytest.mark.parametrize('include_test', [False, True])
def test_scoped_session_suite_does_not_restore_a_script_covered_by_the_unit(tmp_path, include_test):
    python = project_python(tmp_path)
    (tmp_path/'verify.py').write_text('assert 2 + 2 == 4\n')
    (tmp_path/'tests').mkdir()
    (tmp_path/'tests/test_other.py').write_text('def test_other(): assert True\n')
    config = {'conversation_flow': True, 'repositories': {'repo': str(tmp_path)}, 'verifiers': {
        'check': {'repository': 'repo', 'argv': [python, '-B', 'verify.py']},
        'tests': {'repository': 'repo', 'argv': [python, '-m', 'pytest', '-q']}}}
    unit = {'verifiers': ['check', 'tests'], 'test_paths': ['verify.py']}
    expected = {'check'}
    if include_test:
        unit['test_paths'].append('tests/test_other.py')
        expected.add('pytest-tests:tests/test_other.py')
    scoped = work_units.scoped_verifiers(config, unit, 'repo', tmp_path)
    assert set(work_units.session_suite(scoped, 'repo')) == expected
    assert set(work_units.checks(config, unit, 'repo', tmp_path)) == expected


def test_plan_can_run_an_existing_assertion_script_without_registering_it(tmp_path):
    python = project_python(tmp_path)
    (tmp_path/'check stock.py').write_text('from orders import stock\nassert stock() == 5\n')
    config = {'conversation_flow': True, 'repositories': {'repo': str(tmp_path)}, 'verifiers': {}}
    unit = {'verifiers': [], 'target_paths': ['orders.py'], 'test_paths': ['check stock.py']}
    planned = {}
    commands = work_units.checks(config, unit, 'repo', tmp_path, planned)
    assert commands == {'python-script:check stock.py': [python, '-B', './check stock.py']}
    assert planned == {'python-script:check stock.py': ['check stock.py']}
    assert config['verifiers'] == {} and not (tmp_path/'.tare').exists()


@pytest.mark.parametrize('case', [
    'not-selected', 'another-python', 'argument', 'optimized', 'other-file', 'selector',
    'has-tests', 'configured', 'conftest', 'changed', 'missing', 'test-name', 'invalid',
    'imported-test', 'assigned-test', 'no-assertion', 'main-guard',
])
def test_ambiguous_script_coverage_keeps_pytest(tmp_path, case):
    python = project_python(tmp_path)
    script = 'test_stock.py' if case == 'test-name' else 'stock.py'
    body = {'has-tests': 'assert True\ndef test_stock(): assert False\n',
            'imported-test': 'from other import test_stock\nassert True\n',
            'assigned-test': 'test_stock = lambda: False\nassert True\n',
            'main-guard': 'assert True\nif __name__ == "__main__": raise SystemExit(0)\n',
            'no-assertion': 'print(5)\n'}.get(case, 'assert True\n')
    if case != 'missing':
        (tmp_path/script).write_text('assert (' if case == 'invalid' else body)
    if case in ('configured', 'conftest'):
        (tmp_path/('pytest.ini' if case == 'configured' else 'conftest.py')).touch()
    argv = {
        'another-python': [sys.executable, script], 'argument': [python, 'runner.py', script],
        'optimized': [python, '-O', script], 'other-file': [python, 'other.py'],
    }.get(case, [python, script])
    config = {'conversation_flow': True, 'repositories': {'repo': str(tmp_path)},
              'verifiers': {'stock': {'repository': 'repo', 'argv': argv}}}
    unit = {'verifiers': [] if case == 'not-selected' else ['stock'],
            'target_paths': [script] if case == 'changed' else ['orders.py'],
            'test_paths': [script + ('::test_stock' if case == 'selector' else '')]}
    commands = work_units.checks(config, unit, 'repo', tmp_path)
    assert unit['test_paths'][0] in commands['pytest-tests:' + script]
    if case in ('has-tests', 'configured', 'conftest', 'changed', 'missing', 'test-name', 'invalid',
                'imported-test', 'assigned-test', 'no-assertion', 'main-guard', 'selector'):
        commands = work_units.checks({**config, 'verifiers': {}}, {**unit, 'verifiers': []}, 'repo', tmp_path)
        assert unit['test_paths'][0] in commands['pytest-tests:' + script]


@pytest.mark.parametrize('extra',[[],['-k','one_case']])
def test_an_explicit_automatic_style_name_is_neither_replaced_nor_dropped(tmp_path,extra):
    python=project_python(tmp_path)
    explicit=[python,'-B','-m','pytest','tests/test_a.py','-q',*extra]
    config={'conversation_flow':True,'repositories':{'repo':str(tmp_path)},'verifiers':{
        'check':{'repository':'repo','argv':[python,'-B','-m','pytest','tests/test_a.py','-q']},
        'pytest-tests':{'repository':'repo','argv':explicit}}}
    unit={'verifiers':['check','pytest-tests'],'test_paths':['tests/test_a.py']}
    compiled=work_units.checks(config,unit,'repo',tmp_path)
    assert set(compiled)=={'check','pytest-tests'}
    assert compiled['pytest-tests'][:len(explicit)]==explicit
