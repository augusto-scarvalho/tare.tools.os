"""A candidate bump is not qualified by testing the previous committed pins."""
import importlib.util
from pathlib import Path
import subprocess
import sys

import pytest


spec=importlib.util.spec_from_file_location('bump_satellite',Path(__file__).resolve().parents[1]/'scripts/ops/bump_satellite.py')
bump=importlib.util.module_from_spec(spec)
spec.loader.exec_module(bump)


def test_native_diagnostic_encoding_does_not_hide_process_failure(tmp_path):
    code,out,err=bump.run_cmd([sys.executable,'-c',
        "import sys;sys.stdout.buffer.write(b'bad\\xea');sys.stderr.buffer.write(b'failure\\xff');sys.exit(7)"],tmp_path)
    assert code==7 and out.startswith('bad') and err.startswith('failure')


def fixture_bump(tmp_path,monkeypatch,*,gate=0,commit=0):
    name='tare.tools.backlog-graph'
    sat_dir=tmp_path/name
    (sat_dir/'.git').mkdir(parents=True)
    monkeypatch.setattr(bump,'SATELLITES_DIR',tmp_path)
    monkeypatch.setattr(bump,'get_current_pinned_sha',lambda _: 'a'*40)
    calls=[]; pins=[]; committed=False
    monkeypatch.setattr(bump,'update_readme_pin',lambda *args:pins.append(args))
    def run(args,cwd):
        nonlocal committed
        if args==['git','rev-parse','--show-toplevel']:return 0,str(sat_dir),''
        calls.append(args)
        if args==['git','rev-parse','HEAD']:return 0,'b'*40,''
        if args==['git','rev-parse','HEAD:satellites/'+name]:return 0,('b' if committed else 'a')*40,''
        if args[:2]==['git','commit']:
            committed=commit==0
            return commit,'','commit refused' if commit else ''
        if 'pytest' in args or '-m' in args:return gate,'','gate failed' if gate else ''
        return 0,'',''
    monkeypatch.setattr(bump,'run_cmd',run)
    return name,calls,pins


def test_uncommitted_bump_reports_pending_without_running_legacy_gate(tmp_path,monkeypatch,capsys):
    name,calls,pins=fixture_bump(tmp_path,monkeypatch)
    bump.cmd_bump(name,target_ref='b'*40)
    assert pins==[(name,'b'*7)]
    assert not any('pytest' in call or '-m' in call for call in calls)
    assert 'pending' in capsys.readouterr().out.lower()


def test_committed_bump_checks_current_federation_with_its_python(tmp_path,monkeypatch):
    name,calls,_=fixture_bump(tmp_path,monkeypatch)
    bump.cmd_bump(name,target_ref='b'*40,auto_commit=True)
    gate=[sys.executable,'-m','pytest','tests/test_federation_submodules.py']
    assert gate in calls
    assert next(i for i,call in enumerate(calls) if call[:2]==['git','commit']) < calls.index(gate)
    assert not any('tests/test_harness_adapter.py' in call for call in calls)


@pytest.mark.parametrize('failed_step',['commit','gate'])
def test_failed_committed_candidate_is_retained_for_repair(tmp_path,monkeypatch,failed_step):
    name,calls,pins=fixture_bump(tmp_path,monkeypatch,
        gate=1 if failed_step=='gate' else 0,commit=1 if failed_step=='commit' else 0)
    with pytest.raises(SystemExit) as error:
        bump.cmd_bump(name,target_ref='b'*40,auto_commit=True)
    assert error.value.code==1
    assert pins==[(name,'b'*7)]
    assert ['git','checkout','a'*40] not in calls
    if failed_step=='commit':assert not any('-m' in call and 'pytest' in call for call in calls)


def _git(cwd: Path, *args: str) -> str:
    return subprocess.check_output(
        ['git', '-C', str(cwd), '-c', 'user.name=Test', '-c', 'user.email=test@users.noreply.github.com', *args],
        text=True,
    ).strip()


def test_uninitialized_worktree_submodule_never_reports_parent_os_main(tmp_path, monkeypatch, capsys):
    os_origin = tmp_path / 'os-origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(os_origin)], check=True, capture_output=True)
    os_repo = tmp_path / 'os-worktree'
    subprocess.run(['git', 'init', '-b', 'main', str(os_repo)], check=True, capture_output=True)
    (os_repo / 'README.md').write_text('os\n', encoding='utf-8')
    _git(os_repo, 'add', 'README.md')
    _git(os_repo, 'commit', '-m', 'os init')
    _git(os_repo, 'remote', 'add', 'origin', str(os_origin))
    _git(os_repo, 'push', '-u', 'origin', 'main')
    os_main_sha = _git(os_repo, 'rev-parse', 'origin/main')

    sat_dir = os_repo / 'satellites' / 'tare.tools.kernel'
    sat_dir.mkdir(parents=True)

    sat_origin = tmp_path / 'kernel-origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(sat_origin)], check=True, capture_output=True)
    sat_seed = tmp_path / 'kernel-seed'
    subprocess.run(['git', 'init', '-b', 'main', str(sat_seed)], check=True, capture_output=True)
    (sat_seed / 'kernel.py').write_text('v = 1\n', encoding='utf-8')
    _git(sat_seed, 'add', 'kernel.py')
    _git(sat_seed, 'commit', '-m', 'kernel init')
    _git(sat_seed, 'remote', 'add', 'origin', str(sat_origin))
    _git(sat_seed, 'push', '-u', 'origin', 'main')
    sat_main_sha = _git(sat_seed, 'rev-parse', 'HEAD')
    assert sat_main_sha != os_main_sha

    monkeypatch.setattr(bump, 'REPO_ROOT', os_repo)
    monkeypatch.setattr(bump, 'SATELLITES_DIR', os_repo / 'satellites')
    monkeypatch.setattr(bump, 'CANONICAL_SATELLITES', {'tare.tools.kernel': str(sat_origin)})
    monkeypatch.setattr(bump, 'get_current_pinned_sha', lambda name: sat_main_sha)

    assert bump.is_initialized_submodule(sat_dir) is False
    got = bump.get_remote_head_sha('tare.tools.kernel')
    assert got == sat_main_sha
    assert got != os_main_sha

    bump.cmd_status()
    out = capsys.readouterr().out
    assert sat_main_sha[:7] in out
    assert os_main_sha[:7] not in out
    assert '(submodule uninitialized)' in out

    monkeypatch.setattr(bump, 'CANONICAL_SATELLITES', {'tare.tools.kernel': str(tmp_path / 'missing-origin.git')})
    assert bump.get_remote_head_sha('tare.tools.kernel') is None

    subprocess.run(['git', 'clone', str(sat_origin), str(sat_dir)], check=True, capture_output=True)
    assert bump.is_initialized_submodule(sat_dir) is True
    assert bump.get_remote_head_sha('tare.tools.kernel') == sat_main_sha


def test_bump_refuses_uninitialized_submodule_leaving_parent_head_index_and_readmes_intact(tmp_path, monkeypatch, capsys):
    # Create a bare satellite repo and a parent repo with a real pinned submodule that is NOT initialized.
    sat_origin = tmp_path / 'kernel-origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(sat_origin)], check=True, capture_output=True)
    sat_seed = tmp_path / 'kernel-seed'
    subprocess.run(['git', 'init', '-b', 'main', str(sat_seed)], check=True, capture_output=True)
    (sat_seed / 'kernel.py').write_text('v = 1\n', encoding='utf-8')
    _git(sat_seed, 'add', 'kernel.py')
    _git(sat_seed, 'commit', '-m', 'kernel init')
    _git(sat_seed, 'remote', 'add', 'origin', str(sat_origin))
    _git(sat_seed, 'push', '-u', 'origin', 'main')
    sat_pin = _git(sat_seed, 'rev-parse', 'HEAD')

    os_origin = tmp_path / 'os-origin.git'
    subprocess.run(['git', 'init', '--bare', '-b', 'main', str(os_origin)], check=True, capture_output=True)
    os_seed = tmp_path / 'os-seed'
    subprocess.run(['git', 'init', '-b', 'main', str(os_seed)], check=True, capture_output=True)
    readme_en_text = f'Kernel: `satellites/tare.tools.kernel/` (@ {sat_pin[:7]})\n'
    readme_pt_text = f'Kernel: `satellites/tare.tools.kernel/` (@ {sat_pin[:7]})\n'
    (os_seed / 'README.md').write_text(readme_en_text, encoding='utf-8')
    (os_seed / 'README.pt-BR.md').write_text(readme_pt_text, encoding='utf-8')
    subprocess.run(
        ['git', '-C', str(os_seed), '-c', 'protocol.file.allow=always',
         'submodule', 'add', str(sat_origin), 'satellites/tare.tools.kernel'],
        check=True, capture_output=True,
    )
    _git(os_seed, 'add', 'README.md', 'README.pt-BR.md', '.gitmodules', 'satellites/tare.tools.kernel')
    _git(os_seed, 'commit', '-m', 'os init with submodule')
    _git(os_seed, 'remote', 'add', 'origin', str(os_origin))
    _git(os_seed, 'push', '-u', 'origin', 'main')

    # Clone parent WITHOUT --recursive so satellites/tare.tools.kernel is an empty uninitialized folder,
    # then create a local working branch ahead of origin/main to detect accidental checkout/detach.
    os_work = tmp_path / 'os-work'
    subprocess.run(['git', 'clone', str(os_origin), str(os_work)], check=True, capture_output=True)
    _git(os_work, 'checkout', '-b', 'feat/work')
    (os_work / 'work.txt').write_text('in progress\n', encoding='utf-8')
    _git(os_work, 'add', 'work.txt')
    _git(os_work, 'commit', '-m', 'work commit')

    sat_dir = os_work / 'satellites' / 'tare.tools.kernel'
    assert sat_dir.is_dir() and list(sat_dir.iterdir()) == []
    before_head = _git(os_work, 'rev-parse', 'HEAD')
    before_branch = _git(os_work, 'symbolic-ref', '--short', 'HEAD')
    before_pin = _git(os_work, 'rev-parse', 'HEAD:satellites/tare.tools.kernel')
    before_index = _git(os_work, 'ls-files', '--stage', 'satellites/tare.tools.kernel')

    monkeypatch.setattr(bump, 'REPO_ROOT', os_work)
    monkeypatch.setattr(bump, 'SATELLITES_DIR', os_work / 'satellites')
    monkeypatch.setattr(bump, 'README_FILES', (os_work / 'README.md', os_work / 'README.pt-BR.md'))

    with pytest.raises(SystemExit) as exc:
        bump.cmd_bump('tare.tools.kernel', target_ref='origin/main', auto_test=False, auto_commit=False)
    assert exc.value.code == 1
    out = capsys.readouterr().out
    assert 'uninitialized' in out.lower()

    # Parent branch, HEAD, gitlink index, working tree, and both READMEs must be completely untouched.
    assert _git(os_work, 'symbolic-ref', '--short', 'HEAD') == before_branch == 'feat/work'
    assert _git(os_work, 'rev-parse', 'HEAD') == before_head
    assert _git(os_work, 'rev-parse', 'HEAD:satellites/tare.tools.kernel') == before_pin == sat_pin
    assert _git(os_work, 'ls-files', '--stage', 'satellites/tare.tools.kernel') == before_index
    assert _git(os_work, 'status', '--porcelain') == ''
    assert (os_work / 'README.md').read_text(encoding='utf-8') == readme_en_text
    assert (os_work / 'README.pt-BR.md').read_text(encoding='utf-8') == readme_pt_text
