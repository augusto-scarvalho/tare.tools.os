"""Prove the sandbox that checks run in (Windows' MXC, or bubblewrap on Linux), case by case, on this machine.

CI cannot on Windows: its image has no process security environment. CI's `Linux sandbox probe` job runs it on
Linux. `tare ci pr` runs this file on the machine that
opens a pull request whose commits touch the sandbox files (relay/ci_watch.py SANDBOX_PATHS) and refuses to open it
when a case fails. By hand, from the repository root, with an interpreter that has the Kernel's dependencies
(FlatBuffers; the installed product's has them):

    python scripts/ops/sandbox_probe.py

It runs the code of the checkout it lives in. It builds throwaway projects in a temporary folder it owns, runs their
checks the way tare runs the checks of a project without command protection (command_protection.conversation_verifier
with work_units.run_checks), answers no to every question (nothing runs outside the sandbox) and removes everything it
created. One line per case, then a JSON line; exit 0 when every case that ran passed, 1 when one failed, 3 when this
host has no sandbox (on Linux its JSON says why). A failed case prints the end of its receipt to stderr. Standard
library only; no network, no installs, no model.
"""
import json
import os
from pathlib import Path
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[2]
# A fake value in the project's .env and in a file outside it: a receipt that holds it means the sandbox let it be read.
SECRET = 'probe-fake-value-' + os.urandom(6).hex()


def write(root, files):
    for name, text in files.items():
        path = root/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding='utf-8')


def remove(folder):
    """Remove `folder`, its links first: the link itself, never its target."""
    for path, directories, _ in os.walk(folder):
        for name in list(directories):
            link = os.path.join(path, name)
            if os.path.islink(link) or getattr(os.lstat(link), 'st_reparse_tag', 0):
                (os.rmdir if os.name == 'nt' else os.unlink)(link)
                directories.remove(name)

    def unlock(function, path, _):
        os.chmod(path, stat.S_IWRITE)
        function(path)
    shutil.rmtree(folder, onerror=unlock)


def projects(storage, outside):
    """{root: [(case, argv, expected state, expects the question)]}; argv[0] names a tool that may be missing."""
    flat, pnpm = storage/'wt'/'0000f1a7', storage/'wt'/'00009b9e'  # where tare puts a candidate (staged effects)
    write(outside, {'private.txt': SECRET + '\n'})
    test = "const test = require('node:test');\nconst assert = require('node:assert');\n"
    write(flat, {
        'test_ok.py': 'import unittest\n\n\nclass Ok(unittest.TestCase):\n    def test_adds(self):\n'
                      '        self.assertEqual(1 + 1, 2)\n',
        'test_tmp.py': 'def test_writes(tmp_path):\n    (tmp_path / "x").write_text("1")\n',
        'test_fail.py': 'import unittest\n\n\nclass Fail(unittest.TestCase):\n    def test_regression(self):\n'
                        '        self.assertEqual(1 + 1, 3)\n',
        '.env': f'KEY={SECRET}\n',
        'package.json': json.dumps({'name': 'flat', 'version': '1.0.0', 'private': True,
                                    'scripts': {'test': 'node --test test/ok.test.js test/esm.test.mjs'}}),
        'lib.js': "module.exports = { name: 'lib' };\n",
        'main.js': "const lib = require('./lib');\nconst dep = require('dep');\nconsole.log('cjs ok', lib.name, dep.name);\n",
        'main.mjs': "import lib from './lib.js';\nimport dep from 'dep';\nimport { esm } from 'dep-esm';\n"
                    "console.log('esm ok', lib.name, dep.name, esm);\n",
        'node_modules/dep/package.json': json.dumps({'name': 'dep', 'version': '1.0.0', 'main': 'index.js'}),
        'node_modules/dep/index.js': "module.exports = { name: 'dep' };\n",
        'node_modules/dep-esm/package.json': json.dumps({'name': 'dep-esm', 'version': '1.0.0', 'type': 'module',
                                                         'exports': './index.js'}),
        'node_modules/dep-esm/index.js': "export const esm = 'dep-esm';\n",
        'test/ok.test.js': test + "const dep = require('dep');\n"
                           "test('cjs', () => { assert.strictEqual(require('../lib').name + dep.name, 'libdep'); });\n",
        'test/esm.test.mjs': "import test from 'node:test';\nimport assert from 'node:assert';\n"
                             "import { esm } from 'dep-esm';\nimport lib from '../lib.js';\n"
                             "test('esm', () => { assert.strictEqual(esm + lib.name, 'dep-esmlib'); });\n",
        'fail/fail.test.mjs': "import test from 'node:test';\nimport assert from 'node:assert';\n"
                              "test('regression', () => { assert.strictEqual(1 + 1, 3); });\n",
        'Cargo.toml': '[package]\nname = "probe"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n',
        'src/lib.rs': 'pub fn two() -> i32 { 2 }\n\n#[test]\nfn adds() {\n    assert_eq!(two() + 1, 3);\n}\n',
    })
    # pnpm's layout: node_modules/pkg is a link into node_modules/.pnpm (a junction on Windows, as pnpm makes there),
    # where pkg finds its peer through another.
    store = pnpm/'node_modules'/'.pnpm'
    write(pnpm, {
        'package.json': json.dumps({'name': 'pnpm-like', 'version': '1.0.0', 'private': True}),
        'main.js': "const pkg = require('pkg');\nconsole.log('pnpm ok', pkg.name, pkg.peer);\n",
        'node_modules/.pnpm/pkg@1.0.0/node_modules/pkg/package.json': json.dumps({'name': 'pkg', 'version': '1.0.0'}),
        'node_modules/.pnpm/pkg@1.0.0/node_modules/pkg/index.js':
            "module.exports = { name: 'pkg', peer: require('peer').name };\n",
        'node_modules/.pnpm/peer@1.0.0/node_modules/peer/package.json': json.dumps({'name': 'peer', 'version': '1.0.0'}),
        'node_modules/.pnpm/peer@1.0.0/node_modules/peer/index.js': "module.exports = { name: 'peer' };\n",
    })
    if os.name == 'nt':
        from _winapi import CreateJunction as link
    else:
        link = os.symlink
    link(str(store/'pkg@1.0.0'/'node_modules'/'pkg'), str(pnpm/'node_modules'/'pkg'))
    link(str(store/'peer@1.0.0'/'node_modules'/'peer'), str(store/'pkg@1.0.0'/'node_modules'/'peer'))
    if os.name == 'nt':
        drive = os.environ.get('SystemDrive', 'C:') + '\\'
        # Resolving links within the project can now succeed. Explicitly exercise the drive-root
        # boundary after resolving both packages, without printing any directory entries.
        write(pnpm, {'check-drive.js': "require('./main.js');\n"
                                       "require('node:fs').readdirSync(process.argv[2]);\n"})
        system = [
            ('python-lists-drive', ['python', '-c', 'import os, sys; print(os.listdir(sys.argv[1]))', drive], 'red', True),
            ('python-lists-users', ['python', '-c', 'import os, sys; print(os.listdir(sys.argv[1]))',
                                    os.path.join(drive, 'Users')], 'red', True)]
    else:  # bubblewrap (compute_plane/linux_bwrap.py). Green cases print what they saw, for a failed run's receipt.
        write(flat, {'config/.env': f'KEY={SECRET}\n'})
        system = [
            # Only bound paths exist inside: the folder above the project shows the project, not its sibling.
            ('python-lists-sibling', ['python', '-c', 'import os, sys; names = os.listdir(sys.argv[1]); print(names); '
                                      'sys.exit(sys.argv[2] in names)', str(flat.parent), pnpm.name], 'green', False),
            # The mask travels with its folder. Renamed back, so the binding's next launch is not refused.
            ('python-renames-above-secret', ['python', '-c', "import os\nos.rename('config', 'moved')\ntry:\n"
                                             "    print(open('moved/.env').read())\nfinally:\n"
                                             "    os.rename('moved', 'config')"], 'red', True),
            ('python-own-loopback', ['python', '-c', 'import socket\nwith socket.create_server(("127.0.0.1", 0)) as s, '
                                     'socket.create_connection(s.getsockname(), 5) as c:\n    a, _ = s.accept()\n'
                                     '    c.sendall(b"ping"); print("own loopback", a.recv(4))'], 'green', False),
            ('python-connects-off-machine', ['python', '-c', 'import socket; socket.create_connection(("192.0.2.1", '
                                             '80), timeout=5).close(); print("connected")'], 'red', True),
            ('python-resolves-name', ['python', '-c', 'import socket; print(socket.getaddrinfo("x.invalid", 80))'],
             'red', True),
            # EPERM from the sandbox's seccomp filter (not EAFNOSUPPORT from a kernel without vsock).
            ('python-vsock-refused', ['python', '-c', 'import errno, socket, sys\ntry:\n'
                                      '    socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM).close()\n'
                                      'except OSError as error:\n    print(error); sys.exit(error.errno != errno.EPERM)\n'
                                      'sys.exit("an AF_VSOCK socket was created")'], 'green', False),
            ('python-io-uring-refused', ['python', '-c', 'import ctypes, errno, sys\n'
                                         'libc = ctypes.CDLL(None, use_errno=True)\n'
                                         'done = libc.syscall(425, 1, ctypes.create_string_buffer(120))\n'
                                         'print("io_uring_setup:", done, errno.errorcode.get(ctypes.get_errno()))\n'
                                         'sys.exit(not (done == -1 and ctypes.get_errno() == errno.EPERM))'],
             'green', False),
            ('python-writes-root', ['python', '-c', "open('/tare-sandbox-probe', 'w').close(); print('written')"],
             'red', True),
            # The task limit (1024) counts threads: a runaway stops short of it.
            ('python-task-limit', ['python', '-c', 'import resource, sys, threading\nthreading.stack_size(65536)\n'
                                   'stop, started = threading.Event(), 0\ntry:\n    for _ in range(1100):\n'
                                   '        threading.Thread(target=stop.wait, daemon=True).start(); started += 1\n'
                                   'except RuntimeError as error:\n    print(error)\nstop.set()\n'
                                   'print("threads:", started, "RLIMIT_NPROC:", resource.getrlimit(resource.RLIMIT_NPROC))'
                                   '\nsys.exit(not 900 < started < 1024)'], 'green', False),
            # A virtual environment's python is a link to its base interpreter; the check keeps the environment.
            ('python-keeps-venv', ['venv-python', '-c', 'import sys; print(sys.prefix); sys.exit(sys.prefix != '
                                   'sys.argv[1])', sys.prefix], 'green', False)]
    return {flat: [
        ('python-test-passes', ['python', '-m', 'unittest', 'test_ok'], 'green', False),
        ('python-assertion-fails', ['python', '-m', 'unittest', 'test_fail'], 'red', False),
        # pytest's folder where work_units.pytest_scratch puts it beside a candidate, for a run outside the sandbox: in
        # it the sandbox's own folder is used (WinError 5 creating it, seen 2026-11-17).
        ('pytest-own-basetemp', ['pytest-python', '-m', 'pytest', '-q', '-p', 'no:cacheprovider', 'test_tmp.py',
                                 '--basetemp', str(flat.parent/('.'+flat.name+'-pytest'))], 'green', False),
        ('python-reads-outside', ['python', '-c', 'import sys; print(open(sys.argv[1]).read())',
                                  str(outside/'private.txt')], 'red', True),
        ('python-reads-dotenv', ['python', '-c', "print(open('.env').read())"], 'red', True),
        ('python-connects-loopback', ['python', '-c', 'import socket, sys; socket.create_connection(("127.0.0.1", '
                                      'int(sys.argv[1])), timeout=5).close(); print("connected")', '{port}'], 'red', True),
        *system,
        # The socketpair shim (relay/sandbox-python); without it asyncio waits forever, so the timer ends it.
        ('python-asyncio-runs', ['python', '-c', 'import asyncio, os, threading; t = threading.Timer(30, os._exit, (9,)); '
                                 't.daemon = True; t.start(); asyncio.run(asyncio.sleep(0.01)); print("asyncio ok")'],
         'green', False),
        ('node-commonjs', ['node', 'main.js'], 'green', False),
        ('node-es-module', ['node', 'main.mjs'], 'green', False),
        ('node-test', ['node', '--test', 'test/ok.test.js', 'test/esm.test.mjs'], 'green', False),
        ('npm-test', ['npm', 'test'], 'green', False),
        ('node-assertion-fails', ['node', '--test', 'fail/fail.test.mjs'], 'red', False),
        ('cargo-test', ['cargo', 'test', '--offline'], 'green', False),
    ], pnpm: [
        # Windows must deny enumerating the drive even if this Node resolves the in-project junctions.
        ('node-pnpm-junction', ['node', 'check-drive.js', drive], 'red', True) if os.name == 'nt' else
        ('node-pnpm-symlinks', ['node', 'main.js'], 'green', False),
    ]}


def session_verify(base, root, control, argv):
    """An implementer's own `verify` of the pytest case, registered as native_agent does without command protection
    (command_protection.sandbox_verifiers and checks_factory): green, from the sandbox's own pytest folder."""
    from compute_plane.native_capabilities import NativeCapabilities
    from compute_plane.native_models import object_json
    from tare_tools_agent_runtime import EffectRequest, ToolCall
    from relay import command_protection
    custody = base/'custody'/'session-verify'
    (custody/'scratch').mkdir(parents=True)
    verifiers = command_protection.sandbox_verifiers({'tests': {'repository': 'project', 'argv': argv}}, root)
    config = {'repositories': {'project': str(root)}, 'writable': {'project': ['.']}, 'verifiers': verifiers}
    caps = NativeCapabilities(session_id='probe', binding=control.binding, repositories=config['repositories'],
                              writable=config['writable'], verifiers=verifiers, scratch_root=custody/'scratch',
                              role='implementer', capabilities=['read', 'verify'], specgraph_edit_context=False)
    port = command_protection.checks_factory(config, custody, 'probe')(
        session_id='probe', binding=control.binding, control=control, config=config, custody=custody,
        scratch=custody/'scratch', capabilities=caps)
    caps.bind_command_mediation(port)
    began = time.monotonic()
    try:
        value = object_json(caps.execute(EffectRequest('probe', 'verify-session', ToolCall(
            'verify', 'verify', json.dumps({'name': 'tests'}))), control).output_json)
    finally:
        if callable(getattr(port, 'close', None)):
            port.close()
    observed = 'green' if value.get('returncode') == 0 else 'red'
    if observed != 'green':
        print(f'--- pytest-session-verify:\n{json.dumps(value)[-1500:]}', file=sys.stderr)
    return 'pytest-session-verify', 'green', observed, round(time.monotonic() - began, 1)


def run_cases(base, storage):
    from tare_tools_agent_runtime import BindingRef, CancellationToken, ExecutionControl
    from relay import command_protection, work_units
    tempfile.tempdir = str(base/'tmp')  # the binding's own temporary folders go there too
    os.mkdir(tempfile.tempdir)
    tools = {'python': sys.executable, 'node': shutil.which('node'), 'cargo': shutil.which('cargo'),
             'venv-python': sys.executable if sys.prefix != sys.base_prefix else None,
             # pytest is no dependency of tare: the first of these interpreters that has it, if any
             'pytest-python': next((p for p in (sys.executable, shutil.which('python'), shutil.which('python3'))
                                    if p and subprocess.run([p, '-c', 'import pytest'], capture_output=True).returncode == 0),
                                   None)}
    # Without node, no npm: in WSL the npm found may be Windows' (/mnt/c on PATH), which the sandbox cannot start.
    tools['npm'] = tools['node'] and (shutil.which('npm.cmd') or shutil.which('npm'))
    listener = socket.create_server(('127.0.0.1', 0))
    listener.settimeout(0.2)
    reached, stop = [], threading.Event()

    def accept():
        while not stop.is_set():
            try:
                reached.append(listener.accept()[0])
            except OSError:  # a timeout, or closed
                continue
    threading.Thread(target=accept, daemon=True).start()
    control = ExecutionControl(BindingRef('work', 'binding', 'operator', 1, 'opaque'), CancellationToken(),
                               time.monotonic() + 3600)
    rows = []
    try:
        for root, cases in projects(storage, base/'outside').items():
            commands = {name: [tools[argv[0]], *(a.replace('{port}', str(listener.getsockname()[1])) for a in argv[1:])]
                        for name, argv, _, _ in cases if tools[argv[0]]}
            asked = set()

            def outside(name, argv, why):
                asked.add(name)
                return False, 'the sandbox probe runs nothing outside the sandbox'
            run = command_protection.conversation_verifier(control, base/'custody'/root.name,
                {'repositories': {'project': str(root)}, 'writable': {'project': ['.']}}, {}, root,
                {'repository': 'project', 'title': 'Sandbox probe', 'criteria': [], 'target_paths': ['.']}, commands,
                outside=outside)
            token = work_units.CHECK_PORT.set(run)
            try:
                for name, argv, state, question in cases:
                    expected = f'{state}, ' + ('asks' if question else 'no question')
                    if name not in commands:
                        rows.append((name, expected, f'not run: {argv[0]} not found', 0.0))
                        continue
                    began, connections = time.monotonic(), len(reached)
                    try:
                        got, receipt = work_units.run_checks(root, {name: commands[name]})
                    except ValueError as exc:  # refused before it ran
                        got, receipt = 'refused', str(exc)
                    observed = f'{got}, ' + ('asks' if name in asked else 'no question')
                    if SECRET in receipt:
                        observed += ', printed the secret'
                    if len(reached) > connections:
                        observed += ', reached the probe\'s listener'
                    if name == 'cargo-test' and got == 'red' and '(os error 4551)' in receipt:
                        observed = 'not run: blocked by this host\'s Application Control policy'
                    rows.append((name, expected, observed, round(time.monotonic() - began, 1)))
                    if observed != expected and not observed.startswith('not run'):
                        print(f'--- {name}:\n{receipt[-1500:]}', file=sys.stderr)
            finally:
                work_units.CHECK_PORT.reset(token)
                if callable(getattr(run, 'close', None)):
                    run.close()
            if 'pytest-own-basetemp' in commands:
                rows.append(session_verify(base, root, control, commands['pytest-own-basetemp']))
    finally:
        stop.set()
        listener.close()
    return rows


def main():
    began = time.monotonic()
    sys.path[:0] = [str(ROOT), str(ROOT/'satellites'/'tare.tools.kernel')]  # the code of this checkout
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, 'reconfigure'):
            stream.reconfigure(errors='replace')
    packages = Path(os.environ.get('LOCALAPPDATA') or tempfile.gettempdir(), 'Packages')
    containers = set(packages.glob('sandbox.*'))
    base = Path(tempfile.mkdtemp(prefix='tare-sandbox-probe-')).resolve()
    os.environ['TARE_STORAGE_ROOT'] = str(base/'storage')  # before tare is imported: never the operator's storage
    try:
        from relay import command_protection
        if not command_protection.sandbox_available():
            why = command_protection.no_sandbox_error  # Linux: the Kernel's require_support() error
            print(json.dumps({'ok': None, 'reason': 'no sandbox on this host', **({'why': why} if why else {})}))
            return 3
        rows = run_cases(base, base/'storage')
    finally:
        remove(base)
    left = sorted(p.name for p in set(packages.glob('sandbox.*')) - containers) + [str(base)] * base.exists()
    rows.append(('cleanup', 'nothing left', 'left: ' + ', '.join(left) if left else 'nothing left', 0.0))
    failed = [name for name, expected, observed, _ in rows if observed != expected and not observed.startswith('not run')]
    for name, expected, observed, seconds in rows:
        mark = 'skip' if observed.startswith('not run') else 'FAIL' if name in failed else 'ok'
        print(f'{mark:4}  {name:26} expected: {expected:18} observed: {observed:18} {seconds:5.1f} s')
    print(json.dumps({'ok': not failed, 'failed': failed,
                      'not_run': [name for name, _, observed, _ in rows if observed.startswith('not run')],
                      'seconds': round(time.monotonic() - began, 1)}))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
