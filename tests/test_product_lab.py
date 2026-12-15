"""Offline controls for the opt-in large-project lab. No model or generated application runs here."""
import json
from pathlib import Path
import subprocess

import pytest

from scripts.ops import run_product_lab as lab
from scripts.ops import check_pulso


def test_pulso_distinguishes_a_stale_summary_and_numbers_inside_ids():
    (_, _, first), (_, _, changed) = check_pulso.scenarios()
    text = 'R$\u00a02.277,81\n69 pagos\nR$ 37,30'
    assert check_pulso.missing(text, first) == []
    assert check_pulso.missing(text, changed) == ['net', 'payments', 'ticket']
    assert check_pulso.missing('V369 69,00 169 R$ 12.277,81 137,30', first) == list(first)


def test_sales_are_reproducible_and_include_refunds():
    rows = json.loads(lab.sales().removeprefix('window.VENDAS = ').removesuffix(';'))
    assert len(rows) == len({r['id'] for r in rows}) == 96
    assert {r['loja'] for r in rows} == {'Centro', 'Praia', 'Estação'}
    assert sum(r['valor_centavos'] * {'pago': 1, 'estornado': -1}.get(r['status'], 0)
               for r in rows) == 227781


@pytest.mark.parametrize('statuses,exit_code', [
    (['passed', 'passed'], 0),
    (['failed', 'passed', 'failed', 'passed'], 0),
    (['failed', 'failed'], 1),
    (['inconclusive'], 1),
    (['passed', 'inconclusive'], 1),
])
def test_browser_gate_checks_build_and_change_and_stops_on_repeat(tmp_path, monkeypatch, statuses, exit_code):
    base = tmp_path / 'lab'
    monkeypatch.setattr(lab, 'local_environment', lambda *a: {})
    runs = []

    def invoke(argv, root, env, seconds):
        if runs and statuses[len(runs)-1] == 'failed':
            assert '--resume' in argv and 'viewport' in argv[-1]
            assert (root / 'app.js').read_text() == str(len(runs))
        runs.append(argv)
        for name in lab.FILES['pulso']:
            (root / name).write_text(str(len(runs)))
        return {'status': 'PROPOSED', 'model_calls': len(runs)}, 0, 1

    def inspect(root, files, destination):
        assert lab.snapshot(root) == files
        return {'status': statuses[len(runs)-1], 'detail': 'viewport'}

    monkeypatch.setattr(lab, 'invoke', invoke)
    monkeypatch.setattr(lab, 'inspect_screen', inspect)
    assert lab.main(['pulso', '--output', str(base), '--deployment', 'local', '--browser', '--change']) == exit_code
    assert len(runs) == len(statuses)
    assert json.loads((base / 'build.json').read_text())['browser']['status'] == statuses[0]
    if not exit_code:
        assert (base / 'before-change/app.js').read_text() == str(statuses.index('passed') + 1)


def test_browser_gate_never_runs_an_unrelated_app(tmp_path):
    with pytest.raises(SystemExit):
        lab.main(['oficina', '--output', str(tmp_path/'x'), '--deployment', 'local', '--browser'])
    assert not (tmp_path / 'x').exists()


def test_python_preflight_detects_unstartable_server_without_importing_it(tmp_path):
    source = tmp_path / 'app.py'
    for name in lab.FILES['oficina']:
        (tmp_path / name).write_text('test')
    source.write_text('raise RuntimeError("do not execute")', encoding='utf-8')
    assert not lab.inspect_project('oficina', tmp_path, {})['issues']
    command = lab.visible_check('oficina')
    subprocess.run(command, cwd=tmp_path, check=True, timeout=10)
    source.write_text('message = b"não encontrado"', encoding='utf-8')
    assert 'ASCII' in lab.inspect_project('oficina', tmp_path, {})['issues'][0]
    failed = subprocess.run(command, cwd=tmp_path, capture_output=True, timeout=10)
    assert failed.returncode and b'SyntaxError' in failed.stderr


@pytest.mark.parametrize('defect', ['none', 'missing', 'input', 'extra', 'no_change', 'timeout', 'budget'])
def test_record_each_turn_and_keep_inputs_private(tmp_path, monkeypatch, defect, capsys):
    folder = tmp_path / 'lab'
    calls = []
    monkeypatch.setattr(lab, 'local_environment', lambda *a: {})
    def invoke(argv, root, env, seconds):
        calls.append(argv)
        assert '--terminal' not in argv
        assert Path(argv[argv.index('--session') + 1]) == folder / 'session'
        if len(calls) == 1:
            assert not (root / 'brief.txt').exists()
            assert 'vendas.js' not in argv
            assert argv.count('--write-path') == 3
            assert argv[argv.index('--verify-command') + 1:] == lab.visible_check('pulso')
            if defect == 'timeout':
                return {'status': 'ERROR'}, None, 60
            for name in lab.FILES['pulso']:
                if defect != 'missing' or name != 'app.js':
                    (root / name).write_text('first', encoding='utf-8')
            if defect in ('input', 'extra'):
                (root / ('vendas.js' if defect == 'input' else 'extra')).write_text('unexpected')
        else:
            assert '--resume' in argv and '--follow-up' in argv
            assert '--instruction-file' not in argv
            if defect == 'budget':
                return {'status': 'BLOCKED', 'reason': 'ValueError:native continuation execution budget exhausted'}, 2, 1
            if defect != 'no_change':
                (root / 'app.js').write_text('updated', encoding='utf-8')
        return {'status': 'PROPOSED', 'model_calls': 11 if len(calls) == 1 else 17}, 0, 1.2
    monkeypatch.setattr(lab, 'invoke', invoke)
    cmd = ['pulso', '--output', str(folder), '--deployment', 'local', '--change']
    assert lab.main(cmd) == int(defect != 'none')
    assert (folder / 'build.json').is_file()
    if defect in ('none', 'no_change', 'budget'):
        assert (folder / 'change.json').is_file() and len(calls) == 2
        assert (folder / 'before-change' / 'app.js').read_text() == 'first'
        assert json.loads((folder / 'build.json').read_text())['turn_calls'] == 11
        change = json.loads((folder / 'change.json').read_text())
        if defect == 'budget':
            assert change['turn_calls'] is None
            assert 'session budget ran out' in capsys.readouterr().out
        else:
            assert (change['turn_calls'], change['session_calls']) == (6, 17)
    else:
        assert len(calls) == 1
    with pytest.raises(FileExistsError):
        lab.main(cmd)
