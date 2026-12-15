"""Declared pytest coverage avoids a duplicate runner, without accepting filters as full coverage."""
import sys
import pytest
from relay import work_units


def project_python(tmp_path):
    runner=tmp_path/'.venv/Scripts/python.exe'
    runner.parent.mkdir(parents=True)
    runner.write_bytes(b'Compiler fixture only; never executed.')
    return str(runner)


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


def test_selected_script_keeps_its_command_without_a_second_pytest_run(tmp_path):
    python = project_python(tmp_path)
    (tmp_path/'checks').mkdir()
    (tmp_path/'checks'/'stock.py').write_text('from orders import stock\nassert stock() == 5\n')
    argv = [python, '-I', '-B', 'checks/stock.py']
    config = {'conversation_flow': True, 'repositories': {'repo': str(tmp_path)},
              'verifiers': {'stock': {'repository': 'repo', 'argv': argv}}}
    unit = {'verifiers': ['stock'], 'test_paths': ['checks/stock.py', 'other.py::test_order']}
    planned = {}
    commands = work_units.checks(config, unit, 'repo', tmp_path, planned)
    assert set(commands) == {'stock', 'pytest-tests:other.py'}
    assert commands['stock'] == argv
    assert planned == {'pytest-tests:other.py': ['other.py']}
    assert unit['test_paths'][0] == 'checks/stock.py'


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
