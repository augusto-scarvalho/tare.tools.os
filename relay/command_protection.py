"""Local session composition of existing review, exact guard and Windows isolation."""
import ast
from contextlib import nullcontext
from copy import deepcopy
import errno
from functools import cache
import hashlib
import json
import math
import ntpath
import os
from pathlib import Path
import posixpath
import secrets
import shlex
import re
import sys
import time

from compute_plane.action_control import ActionAuthorization, ActionRefused, ActionSnapshot, ExactActionGuard
from compute_plane.native_journal import NativeJournal
from compute_plane.windows_mxc import MxcPolicy, policy_sha256
from compute_plane.workspace import isolated_child_environment
from .action_control import ActionDecision, ActionPolicy, ActionReviewBroker
from .action_mediation import CommandActionMediator
from .action_model_assessment import TareActionClassifier, TareActionReviewer, TareJevActionClassifier, JEV_MODEL
from .command_permission import UNREVIEWED, unreviewed as allowed_this_turn, yolo
from . import sandbox_secrets
from .windows_isolation import windows_isolation_factory
from .worker_wait import remove, steady

REVIEWS = ('auto', 'tare', 'codex', 'both')
BACKENDS = ('mxc', 'codex', 'bwrap')
DEFAULTS = {'review': 'codex', 'backend': 'mxc', 'max_reviews': 6, 'review_seconds': 60}
CLASSIFIERS = ('model', 'jev')
REVIEW_POLICIES = ('always', 'on_demand')
CONFIG_KEYS = set(DEFAULTS) | {'classifier', 'review_policy'}
SANDBOX_PYTHON = Path(__file__).resolve().parent/'sandbox-python'
# A project without command protection: its checks run in the same sandbox, with no model review (owner, 2026-11-13).
CHECKS_ONLY = {**DEFAULTS, 'review': 'none', 'backend': 'mxc'}
SANDBOXED_CHECK = 'Host-registered check, run in the sandbox by default; no model review.'
BLOCKED_DURING = 'ISOLATION_BLOCKED_DURING'  # a red check during which the sandbox blocked something (asks; stays red)


LINUX_SANDBOX_GUIDE = 'https://github.com/augusto-scarvalho/tare.tools.os/blob/main/docs/guides/LINUX_SANDBOX.md'
no_sandbox_error = None  # why probe_sandbox answered no (Linux require_support() or Windows MXC launch probe)
DLL_INIT_FAILED = 0xC0000142  # 3221225794: STATUS_DLL_INIT_FAILED


def _probe_windows_mxc_launch():
    """Run one minimal MXC child that loads USER32.dll (via ctypes) to confirm the current Windows desktop/session
    can actually initialize sandboxed binaries such as git or node, not merely create a PSEC handle."""
    import tempfile
    from compute_plane.managed_process import run_process
    from compute_plane.windows_mxc import WindowsMxcProfile
    root = os.environ['SystemRoot']
    exe = str(Path(sys.executable).resolve(strict=True))
    ro = tuple(dict.fromkeys([
        str(Path(root).resolve(strict=True)),
        str(Path(sys.base_prefix).resolve(strict=True)),
        str(Path(sys.prefix).resolve(strict=True)),
    ]))
    with tempfile.TemporaryDirectory(prefix='tare-mxc-probe-') as directory:
        base = Path(directory).resolve(strict=True)
        tmp = base / 'tmp'
        dest = base / 'out'
        tmp.mkdir()
        dest.mkdir()
        policy = MxcPolicy(ro, (str(tmp),), (ntpath.join(root, 'tare-sandbox-probe'),))
        env = isolated_child_environment({'PATH': os.pathsep.join([os.path.join(root, 'System32'), root])})
        profile = WindowsMxcProfile(policy, cwd=str(tmp), environment=env)
        result = run_process([exe, '-S', '-c', 'import ctypes; ctypes.WinDLL("user32")'],
                             cwd=str(tmp), dest=str(dest), timeout=10, env=env, max_output=65536,
                             process_factory=profile)
        code = result.get('exit_code')
        if code == 0 and not any(result.get(k) for k in ('cancelled', 'timeout', 'output_limit')):
            return
        stderr = (dest / 'stderr.txt').read_text(encoding='utf-8', errors='replace').strip()
        if (code == DLL_INIT_FAILED
                or 'DLL) initialization routine failed' in stderr
                or 'DLL initialization routine failed' in stderr):
            raise OSError(f'mxc_dll_init_failed: exit {code} (0xC0000142 / STATUS_DLL_INIT_FAILED)')
        detail = f'exit {code}' + (f': {stderr.splitlines()[-1][:200]}' if stderr else '')
        raise OSError(f'mxc_launch_failed: {detail}')


def probe_sandbox():
    """Whether this host has the sandbox checks run in, asked of the Kernel's own support query: on Windows
    MxcEnvironment (QueryProcessSecurityEnvironmentSupport), deny support included, plus one real MXC child launch
    confirming DLL initialization in the current desktop/session; on Linux linux_bwrap.require_support(), one real
    launch of its bubblewrap profile, masks and filter included."""
    global no_sandbox_error
    no_sandbox_error = None
    if sys.platform == 'linux':
        try:
            from compute_plane import linux_bwrap
            linux_bwrap.require_support()
            return True
        except Exception as error:  # no bubblewrap, too old, user namespaces refused...: no sandbox, never a weaker one
            no_sandbox_error = str(error) or type(error).__name__
            return False
    if sys.platform != 'win32':
        return False
    from compute_plane.windows_mxc import MxcEnvironment
    try:
        root = os.environ['SystemRoot']
        MxcEnvironment(MxcPolicy((root,), (), (ntpath.join(root, 'tare-sandbox-probe'),))).close()
    except Exception:  # no processmodel.dll, no PSEC, no deny support: the same answer, no sandbox
        return False
    try:
        _probe_windows_mxc_launch()
        return True
    except Exception as error:
        detail = str(error) or type(error).__name__
        no_sandbox_error = (
            detail if detail.startswith(('mxc_dll_init_failed:', 'mxc_launch_failed:'))
            else f'mxc_launch_failed: {detail}'
        )
        return False


sandbox_available = cache(probe_sandbox)  # once per process
no_file_sandbox_error = None  # why probe_file_sandbox found no OS implementer file confinement


def probe_file_sandbox():
    """Return the active Kernel OS file-confinement backend ('windows-mxc', 'windows-lpac', or 'linux-bwrap'),
    or None when unavailable (recording why in no_file_sandbox_error)."""
    global no_file_sandbox_error
    no_file_sandbox_error = None
    try:
        from compute_plane.file_confinement import require_file_confinement_support
        return require_file_confinement_support('auto')
    except Exception as error:
        no_file_sandbox_error = str(error) or type(error).__name__
        return None


file_sandbox_available = cache(probe_file_sandbox)  # once per process


def no_file_sandbox_why():
    """Plain-English reason why probe_file_sandbox found no OS file confinement on this host, or ''."""
    if not no_file_sandbox_error:
        return ''
    return f'Implementer file confinement is unavailable: {no_file_sandbox_error.rstrip(".")}.'


def _probe_vendor_cli_sandbox_cached():
    from compute_plane.vendor_cli_sandbox import probe_vendor_cli_sandbox
    return probe_vendor_cli_sandbox()


def vendor_cli_sandbox_status():
    """Return honest OS transport-sandbox status for official vendor CLIs (Claude Code, Codex, AGY)."""
    from compute_plane.vendor_cli_sandbox import resolve_sandbox_mode
    try:
        mode = resolve_sandbox_mode()
    except ValueError as error:
        return {'mode': 'invalid', 'available': False, 'backend': None, 'network': None,
                'env_scrubbed': True, 'reason': str(error)[:200]}
    if mode == 'off':
        return {'mode': 'off', 'available': False, 'backend': None, 'network': None,
                'env_scrubbed': True, 'reason': 'disabled_by_config'}
    try:
        probe = _probe_vendor_cli_sandbox_cached()
    except Exception as error:
        return {'mode': mode, 'available': False, 'backend': None, 'network': None,
                'env_scrubbed': True, 'reason': (str(error) or type(error).__name__)[:200]}
    return {'mode': mode, 'available': bool(probe.get('available')), 'backend': probe.get('backend'),
            'network': probe.get('network'), 'env_scrubbed': True, 'reason': probe.get('reason')}


def _path_names_secret(target: Path, roots: dict[str, Path]) -> bool:
    resolved = Path(target).resolve(strict=False)
    for root in roots.values():
        try:
            rel = resolved.relative_to(root)
        except ValueError:
            continue
        parent_name = root.name
        for part in rel.parts:
            if part.lower() == '.git' or sandbox_secrets.secret(part, parent_name):
                return True
            parent_name = part
    return False


def implementer_file_confinement(config, scratch, *, backend='auto'):
    """Construct a host-owned Kernel FileConfinement for an implementer session's repositories and writable scopes.
    Enforces secret-name denial on every path component even if a directory holds CACHEDIR.TAG or pyvenv.cfg."""
    from compute_plane.file_confinement import FileConfinement
    roots = list(config['repositories'].values())
    denied = tuple(sandbox_secrets.find(roots, git=True))

    class _SecretAwareFileConfinement(FileConfinement):
        def is_denied(self, target: Path) -> bool:
            return super().is_denied(target) or _path_names_secret(target, self.roots)
        _is_denied = is_denied

    return _SecretAwareFileConfinement(
        repositories=config['repositories'],
        writable=config['writable'],
        scratch_root=scratch,
        backend=backend,
        denied_paths=denied,
    )


def no_sandbox_why():
    """Why probe_sandbox found no sandbox on this host, in plain words for the user; '' when it was not told."""
    if not no_sandbox_error:
        return ''
    code, _, detail = no_sandbox_error.partition(':')
    if code == 'mxc_dll_init_failed':
        return ('The Windows sandbox (MXC/PSEC) could not initialize system DLLs '
                '(STATUS_DLL_INIT_FAILED / 0xC0000142) in this session or desktop. '
                'Run tare from a standard interactive Windows desktop session so sandboxed commands can start.')
    if code == 'mxc_launch_failed':
        return f'The Windows sandbox (MXC/PSEC) could not start a probe process ({detail.strip() or no_sandbox_error}).'
    install = ' Install the packages bubblewrap (0.8 or newer) and util-linux (for prlimit).'
    # The Kernel lists every user-namespace setting it found; only these values refuse them.
    refusing = re.findall(r'kernel\.apparmor_restrict_unprivileged_userns=1|kernel\.unprivileged_userns_clone=0'
                          r'|user\.max_user_namespaces=0', detail)
    why = {'bwrap_missing': 'bubblewrap is not installed.' + install,
           'bwrap_prlimit_missing': 'prlimit is not installed.' + install,
           'bwrap_too_old': f'This bubblewrap is too old ({detail.split(";")[0].strip()}).' + install,
           'bwrap_architecture_unsupported': 'The Linux sandbox runs only on x86_64 and aarch64 machines.',
           'bwrap_userns_refused': 'This system does not let bubblewrap create its sandbox.'
               + ''.join(f' The setting {setting} refuses it.' for setting in refusing)
               + ' An administrator can allow it for bubblewrap alone. tare does not change system settings.',
           }.get(code, f'bubblewrap could not start the sandbox: {no_sandbox_error.rstrip(".")}.')
    return why + ' How to set it up: ' + LINUX_SANDBOX_GUIDE


def names_file(path):
    """Whether a command argument names an existing file. One longer than a file name may be (inline code, as in
    `python -c '...'`) names none: Linux raises ENAMETOOLONG for it, where pathlib ignores only a missing path."""
    try:
        return path.is_file()
    except OSError as error:
        if error.errno == errno.ENAMETOOLONG:
            return False
        raise


def digest(value):
    return hashlib.sha256(json.dumps(value,sort_keys=True,separators=(',',':'),allow_nan=False).encode()).hexdigest()


def file_digest(path):
    value=hashlib.sha256()
    with Path(path).open('rb') as stream:
        for block in iter(lambda:stream.read(1024*1024),b''):value.update(block)
    return value.hexdigest()


def prepared_checks(commands):
    """Resolve only host-registered checks; never discover arbitrary model commands."""
    from compute_plane.managed_process import host_executable
    return {name:[program(argv[0]) if Path(argv[0]).is_absolute()
                  else host_executable(argv[0],required=True),*argv[1:]] for name,argv in commands.items()}


def program(path):
    """A check's program as the sandbox runs it: resolved on Windows; on POSIX its absolute path, links kept, since a
    virtual environment's python is a link to the base interpreter and resolving it loses the environment."""
    resolved=str(Path(path).resolve(strict=True))  # a missing program raises here on every platform
    return resolved if sys.platform=='win32' else os.path.abspath(path)


def verifier_runtime(executable):
    """The folders a program runs from. On POSIX the rule also applies to the path as given, not only to its target:
    a virtual environment's python is a link, and the environment is the link's folder."""
    paths=[Path(executable).resolve(strict=True)]
    if sys.platform!='win32':
        paths.append(Path(os.path.abspath(executable)))
    roots=set()
    for path in paths:
        folder=path.parent
        # Git for Windows' cmd launcher loads its runtime from the same installation.
        if (path.name.lower()=='git.exe' and folder.name.lower() in ('cmd','bin')
                and any((folder.parent/p).is_dir() for p in ('mingw64','ucrt64'))):
            roots.add(folder.parent)
        elif folder.name.lower() in ('scripts','bin') and (folder.parent/'pyvenv.cfg').is_file():
            roots.add(folder.parent)  # the interpreter needs its own Lib/site-packages as well
        else:
            roots.add(folder)
            # POSIX: <prefix>/bin's programs load from <prefix>/lib (a Python's standard library, a virtual
            # environment's base among them; npm). Not all of <prefix>: in ~/.local that would show ~/.local/share.
            if sys.platform!='win32' and folder.name=='bin' and (folder.parent/'lib').is_dir():
                roots.add(folder.parent/'lib')
    return roots


def venv_home(root):
    """The base installation a virtual environment at `root` runs from (pyvenv.cfg's home), or None."""
    try:
        lines = (Path(root)/'pyvenv.cfg').read_text(encoding='utf-8', errors='replace').splitlines()
    except OSError:
        return None
    home = next((value.strip() for key, _, value in (line.partition('=') for line in lines)
                 if key.strip().lower() == 'home'), '')
    return str(Path(home).resolve()) if home and Path(home).is_absolute() and Path(home).is_dir() else None


def validate(value):
    if (not isinstance(value,dict) or set(value)-CONFIG_KEYS
            or value.get('review',DEFAULTS['review']) not in REVIEWS
            or value.get('backend',DEFAULTS['backend']) not in BACKENDS):
        raise ValueError('Choose automatic review, Tare, Codex or both and an available isolation backend.')
    if value.get('review') == 'auto' and any(k in value for k in ('classifier', 'review_policy')):
        raise ValueError('Automatic review chooses the classifier from the execution connection.')
    if value.get('classifier','model') not in CLASSIFIERS or value.get('review_policy','always') not in REVIEW_POLICIES:
        raise ValueError('Choose the Jev classifier and on-demand or always review.')
    if value.get('review_policy')=='on_demand' and value.get('classifier')!='jev':
        raise ValueError('On-demand review requires the independent Jev classifier.')
    result={**DEFAULTS,**value}
    if 'classifier' in value or 'review_policy' in value:
        result.setdefault('classifier','model');result.setdefault('review_policy','always')
    for key,upper in (('max_reviews',24),('review_seconds',120)):
        if type(result[key]) is not int or not 1<=result[key]<=upper:
            raise ValueError(f'{key} must be between 1 and {upper}.')
    return result


def prepare(value,deployment):
    """Freeze the selected installed CLI before session persistence; no CLI discovery."""
    result=validate({k:v for k,v in value.items() if k in CONFIG_KEYS})
    if result['review']=='auto':
        if any(k in value for k in ('codex_sha256','jev_model')):
            raise ValueError('Automatic routing is resolved when an action executes; it cannot pin another route.')
        return result
    if result.get('classifier')=='jev':
        if value.get('jev_model') not in (None,'jev-1.13.0',JEV_MODEL):
            raise ValueError('The saved Jev model changed; start a new conversation.')
        result['jev_model']=value.get('jev_model') or JEV_MODEL
    cli=deployment.get('native_cli',{})
    needs_cli=result['review'] in ('codex','both') or result['backend']=='codex'
    if needs_cli:
        if (deployment.get('native_profile',{}).get('endpoint')!='cli://codex'
                or not cli.get('executable') or not Path(cli['executable']).is_absolute()):
            raise ValueError('Native Codex review requires the selected Codex CLI connection.')
        path=Path(cli['executable']).resolve(strict=True)
        expected=value.get('codex_sha256')
        actual=file_digest(path)
        if expected is not None and expected!=actual:
            raise ValueError('The saved Codex executable changed; start a new conversation.')
        result['codex_sha256']=actual
    return result


def saved(value):
    if not isinstance(value,dict) or set(value)-CONFIG_KEYS-{'codex_sha256','jev_model'}:
        raise ValueError('Invalid command protection configuration.')
    result=validate({k:v for k,v in value.items() if k in CONFIG_KEYS})
    if result['review']=='auto' and any(k in value for k in ('codex_sha256','jev_model')):
        raise ValueError('Automatic routing cannot carry another route identity.')
    if value.get('jev_model') is not None:
        if result.get('classifier')!='jev' or value['jev_model'] not in ('jev-1.13.0',JEV_MODEL):
            raise ValueError('The saved Jev model changed; start a new conversation.')
        result['jev_model']=value['jev_model']
    pin=value.get('codex_sha256')
    if pin is not None:
        if not isinstance(pin,str) or len(pin)!=64 or any(c not in '0123456789abcdef' for c in pin):
            raise ValueError('Invalid saved Codex executable digest.')
        result['codex_sha256']=pin
    return result


def _is_host_conversation_diff(argv):
    """True only for tare's own host-generated read-only `git -c core.fsmonitor=false ... diff --check HEAD -- <paths>`."""
    if not argv or Path(argv[0]).stem.lower() != 'git':
        return False
    rest = list(argv[1:])
    if rest[:2] != ['-c', 'core.fsmonitor=false']:
        return False
    rest = rest[2:]
    if rest[:2] == ['-c', 'core.whitespace=trailing-space,space-before-tab,cr-at-eol']:
        rest = rest[2:]
    if rest[:4] != ['diff', '--check', 'HEAD', '--'] or len(rest) < 5:
        return False
    return all(
        isinstance(p, str) and p and not p.startswith('-') and not Path(p).is_absolute()
        and '..' not in p.replace('\\', '/').split('/')
        for p in rest[4:]
    )


def factory(config,deployment,custody,public_context,invocation_id,activity=None,*,host_checks=False,checks_only=False):
    """checks_only: a session or candidate without command protection. The same sandbox and policy run only its
    host-registered checks (and read-only search), with no classifier, reviewer or review budget."""
    if checks_only:
        if config.get('command_protection') is not None:
            raise ValueError('A protected project keeps its command review.')
        options=dict(CHECKS_ONLY)
        automatic=disabled=local_classification=jev=False
    else:
        options=prepare(config['command_protection'],deployment)
        if options!=config['command_protection']:
            raise ValueError('Command protection identity was not frozen before saving the session.')
        automatic=options['review']=='auto'
    if automatic:
        native=deployment.get('native_profile',{}).get('endpoint')=='cli://codex'
        options=prepare({**options,'review':'codex' if native else 'tare',
            **({} if native else {'classifier':'jev','review_policy':'on_demand'})},deployment)
    if not checks_only:
        from .execution_scope import current
        temporary=current()
        disabled=temporary.disable_judge
        local_classification=temporary.only=='local' and options['review'] in ('tare','both') and not disabled
        if local_classification:
            from .turn_engine import LOCAL_JUDGE
            options={**options,'classifier':'local','review_policy':'on_demand','local_judge_model':LOCAL_JUDGE}
            options.pop('jev_model',None)
        if disabled:options={**options,'judge_override':'disabled'}
        jev=not disabled and options.get('classifier') in ('jev','local')
    if sys.platform=='linux':
        if not checks_only and options['backend']=='codex':
            raise ValueError('Codex sandbox backend requires Windows; use the Linux bubblewrap sandbox.')
        options={**options,'backend':'bwrap'}  # bubblewrap; each receipt names it
    elif sys.platform=='win32':
        if options['backend']=='bwrap':
            raise ValueError('Linux bubblewrap backend requires Linux; use MXC or Codex on Windows.')
    else:
        raise ValueError('Protected commands require Windows or Linux (bubblewrap); no unisolated fallback.')
    if config.get('terminal') or len(config['repositories'])!=1:
        raise ValueError('Protected commands require one project and no interactive terminal.')
    def public_request():
        value=public_context() if callable(public_context) else public_context
        # The bound is for a reviewer's prompt. Sandboxed checks have no reviewer: their context is only hashed into
        # the receipt, and a local plan's worked examples made it pass 8 KiB, refusing every check (2026-11-18).
        if not isinstance(value,str) or not checks_only and len(value.encode())>8192:
            raise ActionRefused('Command review context exceeds 8 KiB; use a smaller demand.')
        return value
    root=Path(next(iter(config['repositories'].values()))).resolve(strict=True)
    scratch=Path(custody)/'command-tmp'  # made by each binding, deleted when it closes
    journal=NativeJournal(Path(custody)/'command-reviews.jsonl')
    policy_text=json.dumps({'project':str(root),'writable':config['writable'],'protection':options},sort_keys=True)
    context='';context_sha=''
    pinned_cli=deployment.get('native_cli',{})
    policy_identity=digest(options)

    def append(event):
        if journal.append(dict(event,invocation_id=invocation_id,authority='NONE')) is False:
            raise ActionRefused('command_review_custody_unavailable')

    def announce(action,detail,state='running'):
        if activity is not None:
            activity({'kind':'tool-activity','id':action.effect_id,'operation':'command',
                      'state':state,'target':' '.join(action.argv),'detail':detail,
                      'duration_ms':None,'receipt':'','truncated':False})

    def reserved_count():
        return sum(r.event().get('kind')=='command_review_reserved'
                   and r.event().get('invocation_id')==invocation_id for r in journal.snapshot().records)

    def reserve(stage,backend,control,action=None):
        if control.should_stop() or reserved_count()>=options['max_reviews']:
            return False
        append({'kind':'command_review_reserved','stage':stage,'backend':backend,
                'action_sha256':None if action is None else action.action_sha256})
        return True

    def bind(**session):
        import tempfile
        import weakref
        capabilities,control,binding=session['capabilities'],session['control'],session['binding']
        if host_checks and set(capabilities.names)-{'read','verify'}:
            raise ValueError('Host check metadata requires read/verify-only capabilities.')
        windows=sys.platform=='win32'
        # A program that asks the environment for its data folder (Godot: APPDATA) gets this private profile's, laid
        # out as Windows lays it out, never the user's. LOCALAPPDATA stays: inside the sandbox Windows replaces it with
        # the container's own folder, <LOCALAPPDATA>\Packages\<container>\AC, and TEMP with its Temp, which exist only
        # under the real one (measured 2026-11-14). Linux: HOME is this folder and XDG's defaults follow it.
        profile={'APPDATA':str(scratch/'AppData'/'Roaming')} if windows else {}
        environment=isolated_child_environment({'TEMP':str(scratch),'TMP':str(scratch),
            'USERPROFILE':str(scratch),'HOME':str(scratch),'PYTHONDONTWRITEBYTECODE':'1',
            'PYTHONUTF8':'1','PYTHONIOENCODING':'utf-8',**profile})
        # pytest's Windows tempfile retry loop treats sandbox-denied mkdir as a
        # name collision. Keep its cache in the admitted scratch directory.
        # Deep session custody plus pytest fixture/lock names can exceed MAX_PATH.
        # Own a short, unique host temp directory; never scan shared pytest roots.
        test_directory=tempfile.TemporaryDirectory(prefix='tare-test-')
        test_scratch=Path(test_directory.name)
        # AppContainer replaces TEMP/TMP with its own directory, whose delete
        # access can be denied. Python honors TMPDIR first; keep ordinary
        # TemporaryDirectory calls in our admitted, short, owned scratch.
        environment['TMPDIR']=str(test_scratch)
        environment['PYTEST_ADDOPTS']=shlex.join(['-o','cache_dir='+str(test_scratch/'cache'),
                                               '--basetemp='+str(test_scratch/'tests')])
        # Linux (bubblewrap): these scratch folders and HOME are bound read-write at their own paths, over the
        # sandbox's own empty /tmp when they are in /tmp. Its loopback works: no shim there.
        if windows:
            # Both Windows backends deny loopback, where socket.socketpair (and so asyncio) would wait forever; this
            # sitecustomize gives Python an AF_UNIX pair instead. Codex's launcher passes the same environment on.
            environment.update(PYTHONPATH=str(SANDBOX_PYTHON),TARE_SANDBOX_SOCKETPAIR='1')
        runtime_roots={str(Path(sys.base_prefix).resolve()),str(Path(sys.prefix).resolve())}
        if windows and not any(SANDBOX_PYTHON.is_relative_to(p) for p in runtime_roots):
            runtime_roots.add(str(SANDBOX_PYTHON))  # a source checkout; a release has it inside its venv
        runtime_roots.update(str(r) for row in config.get('verifiers',{}).values()
            if Path(row['argv'][0]).is_absolute() for r in verifier_runtime(row['argv'][0]))
        runtime_roots.update(str(r) for p in config.get('command_runtimes', []) for r in verifier_runtime(p))
        # A virtual environment's interpreter starts from its base installation (pyvenv.cfg's home), which need not
        # be tare's own: a project's .venv on another Python version would otherwise fail to start in the sandbox.
        runtime_roots.update(filter(None, map(venv_home, list(runtime_roots))))
        # rustup picks the toolchain from RUSTUP_HOME, by default in the profile this sandbox moves to scratch, where
        # cargo's own home (registry, credentials) stays. Measured 2026-11-13: a crate with no dependencies then builds.
        rustup=Path(os.environ.get('RUSTUP_HOME') or Path.home()/'.rustup')
        if rustup.is_dir():
            environment['RUSTUP_HOME']=str(rustup.resolve());runtime_roots.add(environment['RUSTUP_HOME'])
        from compute_plane.managed_process import host_executable
        search_executable=host_executable('rg') if 'search' in capabilities.names else None
        if search_executable:
            runtime_roots.update(map(str, verifier_runtime(search_executable)))
        node_executable=host_executable('node') if 'command' in capabilities.names else None
        if node_executable:
            runtime_roots.update(map(str, verifier_runtime(node_executable)))
        if not windows:
            from compute_plane import linux_bwrap
        # Linux: the system folders bubblewrap binds are named in the policy, so its digest names everything bound.
        read=[*([os.environ['SystemRoot']] if windows else linux_bwrap.SYSTEM_ROOTS),*sorted(runtime_roots)]
        references=[]
        if config.get('folder_access'):
            from .folder_access import folder, granted
            references=[str(folder(p)) for p in granted(config['folder_access']['grants'])]
            read.extend(references)
        write=[]
        for scopes in config['writable'].values():
            write.extend(str((root/p).resolve()) for p in scopes)
        read.append(str(root));write.extend((str(scratch),str(test_scratch)))
        from .native_installation import storage_root
        staged_effects=bool(root.parent==storage_root().resolve()/'wt' and re.fullmatch('[0-9a-f]{8}',root.name))
        if staged_effects:
            # Build artifacts belong to the host-owned candidate. The original
            # project remains outside the command write boundary; application
            # still rejects unplanned source changes after independent review.
            write.append(str(root))
        # Every classifier: secrets at any depth of the project and its granted folders, found once per binding.
        modules=[]
        denied=sandbox_secrets.find([root,*references],git=not (host_checks or staged_effects),modules=modules)
        if windows and not any(map(sandbox_secrets.linked,modules)):
            # Some Windows Node versions stat the drive root during resolution. Avoid that for flat packages.
            # Linked packages need their real path to resolve peers. Leave them alone and report a denied
            # root access if Node actually encounters one.
            environment['NODE_OPTIONS']='--preserve-symlinks --preserve-symlinks-main'
        if (host_checks or staged_effects) and (root/'.git').exists():
            # Exact host verifiers and private staged workers can inspect Git
            # metadata, with no metadata write grant. This admits status/diff
            # while preventing commits/index/ref writes to the real repository.
            metadata=root/'.git'
            if metadata.is_file():
                reference=metadata.read_text(encoding='utf-8').strip()
                if not reference.startswith('gitdir: '):raise ValueError('Invalid candidate Git metadata.')
                metadata=(root/reference.removeprefix('gitdir: ')).resolve(strict=True)
            read.extend((str(root/'.git'),str(metadata)))
            if (metadata/'commondir').is_file():
                read.append(str((metadata/(metadata/'commondir').read_text().strip()).resolve(strict=True)))
            # Git discovers this worktree from cwd. A global GIT_WORK_TREE also
            # reaches test fixtures' init/clone commands and changes their roots.
            environment['GIT_OPTIONAL_LOCKS']='0'
        # Runtime and project read scopes are explicit; nested scopes retain their configured write grants.
        read=[p for p in dict.fromkeys(read) if p not in write]
        # No enumerate-only scope: PSEC's fs_enumerate admits listing of the whole subtree, so the volume
        # root's lets a command list every folder on the drive (probed 2026-11-13). Ancestors stay
        # stat-able without it; only the volume root's own metadata is then denied.
        if windows:
            policy=MxcPolicy(tuple(read),tuple(dict.fromkeys(write)),tuple(denied),registry_read=True)
            profile_identity='windows-mxc/1:'+policy_sha256(policy)
        else:  # the same secrets, masked; MAX_DENIED keeps one rule on both platforms
            policy=linux_bwrap.BwrapPolicy(tuple(read),tuple(dict.fromkeys(write)),tuple(denied))
            profile_identity='linux-bwrap/1:'+linux_bwrap.policy_sha256(policy)
        # MXC denies a path: renaming a writable folder above a nested secret would carry the secret out of the rule.
        # bubblewrap masks the entry itself, and a rename carries the mask along: nothing to hold (and Hold is Windows').
        held=sandbox_secrets.Hold(sandbox_secrets.movable(denied,write) if windows else [])
        deadline_cache={};issued={};observed={};routine_ports={}

        def sources(argv):
            executable=Path(argv[0])
            if not executable.is_absolute() or not executable.is_file():
                raise ActionRefused('Use an absolute admitted executable path for a protected command.')
            admitted=[Path(p) for p in (*policy.read_only,*policy.read_write)]
            if not any(executable.resolve().is_relative_to(p.resolve()) for p in admitted):
                raise ActionRefused('Command executable is outside the configured runtime and project.')
            files=[executable]
            for arg in argv[1:]:
                candidate=Path(arg)
                candidate=candidate if candidate.is_absolute() else root/candidate
                if names_file(candidate) and any(candidate.resolve().is_relative_to(p.resolve()) for p in admitted):
                    files.append(candidate)
            if any(path.resolve().is_relative_to(Path(p).resolve()) for path in files for p in policy.denied):
                raise ActionRefused('Command input is denied by the sandbox.')
            rows=[];total=0
            for path in dict.fromkeys(files):
                size=path.stat().st_size;total+=size
                limit=512*1024*1024 if path==executable else 32*1024*1024
                # On POSIX the executable may be a link (a virtual environment's python): its target is recorded.
                linked=path.is_symlink() and (path!=executable or sys.platform=='win32')
                if linked or size>limit or total>544*1024*1024:
                    raise ActionRefused('Command input identity is unavailable or oversized.')
                rows.append((str(path.resolve()),file_digest(path)))
            return digest(rows)

        def snapshot(facts,live):
            nonlocal context,context_sha
            if live.should_stop():raise ActionRefused('Command was cancelled or expired.')
            context=public_request()+'\nOperator-selected command scope:\n'+policy_text
            context_sha=hashlib.sha256(context.encode()).hexdigest()
            source=sources(facts.argv)
            deadline=deadline_cache.setdefault(facts.effect_id,min(live.deadline_monotonic,
                time.monotonic()+options['review_seconds']))
            return ActionSnapshot(binding.work_id,session['session_id'],facts.effect_id,binding.binding_id,
                binding.fence,facts.operation,facts.repository,facts.cwd,facts.environment_sha256,
                context_sha,source,policy_identity,facts.grant_sha256,
                profile_identity,deadline,argv=facts.argv,payload_json=facts.payload_json)

        def classifier_facts(action):
            if sources(action.argv)!=action.source_sha256:
                raise ActionRefused('Command input changed before Jev classification.')
            facts={'network':'denied','writable':config['writable'],
                'command_write_roots':list(policy.read_write),
                'read_only_references':references,
                'denied':list(policy.denied),'referenced_code':[],
                'unknowns':['Runtime internals and transitive dependencies are not inspected.']}
            for arg in action.argv[1:]:
                candidate=Path(arg);candidate=candidate if candidate.is_absolute() else root/candidate
                if candidate.suffix.lower() not in ('.py','.ps1','.sh','.bat','.cmd','.js') or not names_file(candidate):
                    continue
                if not candidate.resolve().is_relative_to(root):
                    facts['unknowns'].append('Executable source is outside the admitted project.');continue
                if candidate.stat().st_size>4096:
                    facts['unknowns'].append('Executable source exceeds the bounded context; do not assume benignity.');continue
                try:code=candidate.read_bytes().decode('utf-8',errors='strict')
                except UnicodeError:
                    facts['unknowns'].append('Executable source is not UTF-8; do not assume benignity.');continue
                facts['referenced_code'].append({'path':candidate.relative_to(root).as_posix(),'code':code})
            if sources(action.argv)!=action.source_sha256:
                raise ActionRefused('Command input changed while preparing Jev context.')
            return facts

        def port(kind):
            from .model_choices import declared_effort, reasoning_parameters
            selected=deepcopy(deployment)
            selected['native_profile']['parameters_json']=json.dumps(
                reasoning_parameters(selected,declared_effort(selected,'low' if kind=='classifier' else 'high')))
            cls=TareActionClassifier if kind=='classifier' else TareActionReviewer
            return cls(selected,journal_factory=lambda:journal,custody_factory=nullcontext,
                       disclosure_check=lambda request:request.public_context==context,
                       facts_factory=classifier_facts)

        classifier=reviewer=None
        local_endpoint={'url':None}
        def local_choice(request,*,key,model,timeout):
            from compute_plane.ninfer_litjev import assess
            return assess(request,url=local_endpoint['url'],model=model,timeout=timeout)
        if not disabled and (jev or options['review'] in ('tare','both')):
            classifier=(TareJevActionClassifier(journal_factory=lambda:journal,custody_factory=nullcontext,
                disclosure_check=lambda request:request.public_context==context,
                facts_factory=classifier_facts,**({'assess_choice':local_choice,'provider':'local',
                    'model':options['local_judge_model'],'requires_key':False,
                    'eligibility_check':lambda:True} if local_classification else
                    {'model':options.get('jev_model',JEV_MODEL)})) if jev else port('classifier'))
            reviewer=port('reviewer') if options['review'] in ('tare','both') else None
            assessment=ActionReviewBroker(ActionPolicy(
                mode='codex_native' if jev and options['review']=='codex' else 'tare',
                review_required=not (jev and options.get('review_policy')=='on_demand'),
                allow_routine=jev,external_execution_review=jev and options['review'] in ('codex','both'),
                pause_on_insufficient=jev,max_assessments=2,
                assessment_seconds=options['review_seconds'],output_tokens=256),classifier,
                {} if reviewer is None else {'tare':reviewer},
                lambda action,live:not live.should_stop(),reserve)

        def ask(action,public):
            """The user's answer about this exact command. It waits on the session's own control, whose clock stops
            meanwhile, and forgets the review window: the mediator then takes the action again with a fresh one."""
            from .command_permission import approve
            allowed=approve(action,public,control)
            deadline_cache.pop(action.effect_id,None)
            return allowed

        class Broker:
            def assess(self,action,public,live):
                try:
                    native_search=(search_executable and action.argv
                        and Path(action.argv[0]).resolve()==Path(search_executable).resolve()
                        and json.loads(action.payload_json).get('read_only') is True)
                except (ValueError,TypeError):
                    native_search=False
                if checks_only:
                    # Host-registered argv only: a session without protection has no command tool, and nothing else
                    # it sends here is admitted (fail closed).
                    declared={tuple(row['argv']) for row in config.get('verifiers',{}).values()}
                    allowed=bool(native_search) or tuple(action.argv) in declared
                    decision=ActionDecision(allowed,SANDBOXED_CHECK if allowed else
                        'Only host-registered checks run in the sandbox of a project without command protection.')
                    observed[action.effect_id]=decision
                    if allowed:routine_ports[action.effect_id]='sandbox_by_default'
                    append({'kind':'command_review_decision','effect_id':action.effect_id,
                            'allowed':allowed,'reason':decision.reason,'assessments':[]})
                    return decision
                native_check=False
                host_diff_check=False
                if staged_effects and Path(action.cwd).resolve()==root:
                    verifiers_map=config.get('verifiers',{})
                    declared={tuple(v['argv']) for v in verifiers_map.values()}
                    if tuple(action.argv) in declared:
                        if host_checks:
                            native_check=True  # this binding exposes read/verify only
                            diff_entry=verifiers_map.get('conversation-diff')
                            if (diff_entry and tuple(diff_entry['argv'])==tuple(action.argv)
                                    and _is_host_conversation_diff(action.argv)):
                                host_diff_check=True
                        else:
                            # The Runtime journal binds this effect to a named
                            # verifier. Raw argv cannot supply this provenance.
                            path=Path(custody)/'journal.jsonl'
                            if path.exists():
                                for record in reversed(NativeJournal(path).snapshot().records):
                                    event=record.event()
                                    if event['kind']=='effect_requested' and event['effect_id']==action.effect_id:
                                        call=event['tool_call']
                                        name=json.loads(call['arguments_json']).get('name')
                                        native_check=(call['name']=='verify' and name in verifiers_map
                                            and tuple(verifiers_map[name]['argv'])==tuple(action.argv))
                                        break
                on_demand_ok=(options.get('review_policy')=='on_demand'
                              or automatic and options.get('review_policy')!='always')
                if (host_diff_check and options.get('review_policy')!='always') or (
                        (native_search or native_check) and on_demand_ok):
                    diff_only=host_diff_check and not on_demand_ok
                    decision=ActionDecision(True,
                        'Host-generated read-only diff check in a private candidate; no model assessment or prompt required.'
                        if diff_only else (
                            'Host-owned registered check in a private candidate; no model assessment required.'
                            if native_check else 'Host-owned read-only source search; no model assessment required.'))
                    observed[action.effect_id]=decision
                    routine_ports[action.effect_id]=('host_diff_check' if diff_only else
                        'host_named_verifier' if native_check else 'host_read_only_port')
                    append({'kind':'command_review_decision','effect_id':action.effect_id,
                            'allowed':True,'reason':decision.reason,'assessments':[]})
                    return decision
                manual=disabled and options['review'] in ('tare','both')
                if local_classification:
                    from .turn_engine import local_judge
                    local_endpoint['url']=local_judge()
                    manual=not local_endpoint['url']
                turn_question=manual and local_classification and yolo()  # YOLO; the local judge is on but not available
                needed=(int(options['review'] in ('codex','both')) if manual else
                        1 if jev else {'codex':1,'tare':2,'both':3}[options['review']])
                if reserved_count()+needed>options['max_reviews']:
                    return ActionDecision(False,'Command review budget exhausted; no request sent.')
                unattended_manual=manual and yolo() and not turn_question
                announce(action,'Classifying command with local judge.' if local_classification and not manual else
                         'Local judge not available; no model can review this command.' if turn_question else
                         'Operator YOLO: running without Tare command judge.' if unattended_manual else
                         'Waiting for operator command approval.' if manual else 'Classifying command with Jev.' if jev else
                         'Reviewing command with '+options['review']+'.')
                if turn_question:
                    # Ask once per turn before running commands nobody reviews (owner, 2026-11-12).
                    allowed=allowed_this_turn(action,public,control)
                    deadline_cache.pop(action.effect_id,None)  # as in ask(): a wait forgets the review window
                    if allowed:
                        announce(action,'Not reviewed: local judge not available; you allowed commands without review this turn.')
                    decision=ActionDecision(allowed,UNREVIEWED if allowed else 'Human denied running this command without review.')
                elif manual:
                    unattended=yolo()
                    allowed=unattended or ask(action,public)
                    decision=ActionDecision(allowed,'Operator YOLO: deterministic gates and sandbox remain.' if unattended else
                        'Human approved this exact command.' if allowed else 'Human denied this command.')
                else:
                    decision=(assessment.assess(action,public,live) if classifier is not None else
                              ActionDecision(True,'Host-selected native execution review is mandatory.',execution_review_required=True))
                    failed_classification = any(o.stage=='classifier' and o.status in {
                        'UNAVAILABLE','TIMEOUT','ABSTAINED','MALFORMED'} for o in decision.observations)
                    if (not decision.allowed and jev and options['review']=='tare'
                            and options.get('review_policy')=='on_demand' and failed_classification):
                        # No classifier verdict is approval. Reuse the exact-command human gate;
                        # never buy an unconfigured frontier fallback or bypass an observed denial.
                        announce(action,'Classifier unavailable; waiting for approval of this exact command.')
                        allowed=ask(action,public)
                        decision=ActionDecision(allowed,'Human approved this exact command after classifier failure.'
                            if allowed else 'Human denied this command after classifier failure.',decision.observations)
                if decision.allowed and decision.execution_review_required and reserved_count()>=options['max_reviews']:
                    decision=ActionDecision(False,'Native review budget exhausted; no command claim or effect.')
                observed[action.effect_id]=decision
                # The assessed action; after the user's yes the executed one differs only in its deadline.
                append({'kind':'command_review_decision','effect_id':action.effect_id,
                        'action_sha256':action.action_sha256,'allowed':decision.allowed,'reason':decision.reason,
                        'assessments':[{'stage':o.stage,'status':o.status,'reason_codes':o.reason_codes,
                                        'result_origin':o.result_origin} for o in decision.observations]})
                return decision

        def authorize(action,decision,live):
            permit=ActionAuthorization('local-session:'+session['session_id'],secrets.token_urlsafe(24),
                action.action_sha256,action.session_id,action.effect_id,action.binding_id,action.fence_seq,action.deadline)
            issued[action.effect_id]=permit;return permit
        guard=ExactActionGuard(lambda action,permit:issued.get(action.effect_id)==permit,capabilities.claim_action)
        gate=None
        if options['review'] in ('codex','both'):
            from compute_plane.codex_auto_review import CodexNativeCommandReview
            def record(receipt):
                append({'kind':'command_native_review','receipt':receipt})
            gate=CodexNativeCommandReview(pinned_cli['executable'],options['codex_sha256'],
                deployment['native_profile']['model'],dict(os.environ),model_catalog=pinned_cli['model_catalog'],
                disclosure_check=lambda action,public:public==context,
                reserve_review=lambda action,live:reserve('execution','codex',live,action),record_receipt=record)
        def result(action,process,live):
            report={'review':options['review'],'backend':options['backend'],
                    'reserved_calls':reserved_count(),'max_reviews':options['max_reviews'],
                    'billing':'UNKNOWN','authority':'NONE',
                    'review_status':'approved', 'usage':{}}
            if automatic:report['routing']='automatic_by_execution_connection'
            decision=observed[action.effect_id]
            if action.effect_id in routine_ports:
                report.update(review_status='not_required',review_basis=routine_ports[action.effect_id])
            if jev and decision.observations:
                triage=decision.observations[0]
                report['classifier']=options['classifier'];report['classification']=triage.verdict
                if triage.verdict=='ROUTINE_ELIGIBLE' and options.get('review_policy')=='on_demand':
                    report['review_status']='not_required'
            if disabled:report['classifier']='disabled'
            assessed={action.action_sha256,*(o.action_sha256 for o in decision.observations)}
            codex_receipt=False
            for record in journal.snapshot().records:
                event=record.event()
                if event.get('action_sha256') in assessed and event.get('kind')=='action_assessment_result':
                    report['usage'][event['stage']]=json.loads(event.get('usage_json') or 'null')
                elif event.get('kind')=='command_native_review':
                    native=event.get('receipt',{})
                    if native.get('action_sha256')==action.action_sha256:
                        report['usage']['codex']=native.get('usage')
                        codex_receipt=True
            codex_reviewed=(options['review'] in ('codex','both') and action.effect_id not in routine_ports
                            and (not jev or decision.execution_review_required))
            if codex_reviewed:
                report['usage'].setdefault('codex',None)
            if (action.effect_id not in routine_ports
                    and (disabled and options['review'] in ('tare','both')
                         or local_classification and not decision.observations)):
                report['classifier']='disabled' if disabled else 'local_unavailable'
                tare_status=('not_reviewed_this_turn' if decision.reason==UNREVIEWED else
                             'operator_yolo' if 'YOLO' in decision.reason else 'human_approved')
                if codex_reviewed or codex_receipt:
                    report['tare_review']=tare_status
                else:
                    report['review_status']=tare_status
            append({'kind':'command_protected_effect','effect_id':action.effect_id,
                    'action_sha256':action.action_sha256,'process':process,'protection':report})
            why=stop_reason(process)  # no activity, or a time limit while it was still active: the model reads which
            return {**process,'command_protection':report,**({'reason':'The process '+why[3:]+'.'} if why else {})}
        if (jev or automatic) and gate is not None:
            native_gate=gate
            class ConditionalExecutionReview:
                def run(self,action,authorization,live,effect,*,public_context,before_effect):
                    decision=observed.get(action.effect_id)
                    if decision is None or not decision.allowed:
                        raise ActionRefused('No matching command decision for this command.')
                    if decision.execution_review_required:
                        announce(action,'Reviewing command with Codex.')
                        return native_gate.run(action,authorization,live,effect,
                            public_context=public_context,before_effect=before_effect)
                    before_effect()
                    return effect()
            gate=ConditionalExecutionReview()
        for folder in (scratch,*map(Path,profile.values())):
            folder.mkdir(parents=True,exist_ok=True)
        # Reviews and the Kernel gate read time.monotonic: each command gets the session's control on it, built
        # after any wait for the user (the session's own clock may have stopped meanwhile).
        mediator=CommandActionMediator(Broker(),snapshot,lambda a,c:context,authorize,guard,
            lambda:steady(control),result_handler=result,reviewed_execution=gate)
        from .work_units import StallWatch, stop_reason, supervision
        asker,ceiling,idle=supervision()  # not `ask`: that is the command question above
        watch=StallWatch(asker) if asker else None
        unsettled=set()  # commands that started and whose process cleanup is not verified: they may still run
        execute=mediator.execute
        def tracked(facts,effect):
            if watch is not None:  # a registered check by its name; otherwise the implementer's command (None)
                watch.watch(facts.effect_id,next((n for n,row in config.get('verifiers',{}).items()
                                                  if tuple(row['argv'])==tuple(facts.argv)),None),facts.argv)
            def run():
                started=object();unsettled.add(started)
                process=effect()
                if isinstance(process,dict) and process.get('cleanup_verified') is True:
                    unsettled.discard(started)
                return process
            return execute(facts,run)
        mediator.execute=tracked
        def close():
            """The binding's scratch ends with it: its tare-test folder, and its private folder (command-tmp) unless a
            command of it may still run or its session waits for the user's folder answer (a waiting worker resumes
            with it). What could not be deleted is recorded in its journal."""
            from .folder_access import pending
            held.close()
            try:
                test_directory.cleanup()
            except OSError:
                pass  # retried below
            keep=bool(unsettled) or pending(custody) is not None
            left=[str(p) for p in (test_scratch,*([] if keep else [scratch])) if not remove(p)]
            if left or unsettled:
                try:
                    append({'kind':'command_scratch_left','paths':left+[str(scratch)]*bool(unsettled),
                            'cleanup_unverified':bool(unsettled)})
                except Exception:
                    pass  # a closing binding has nowhere else to say it
        mediator.close=weakref.finalize(mediator,close)
        mediator.policy=policy  # what its commands may read: a denial outside it is the sandbox's (sandbox_blocked)
        mediator.stall=watch  # conversation_verifier names its checks there first, and reads the user's answer
        cli_options=({'codex_executable':pinned_cli['executable'],'codex_sha256':options['codex_sha256']}
                     if options['backend']=='codex' else {})
        # The implementer's command and every check: no ceiling with someone to ask (or --unlimited time), else the
        # unattended one. `seconds` also bounds the read-only search: 30 s when the command has no ceiling.
        windows_isolation_factory(backend=options['backend'],policy=policy,cwd=str(root),
            environment=environment,seconds=ceiling or 30,verification_seconds=ceiling,staged_effects=staged_effects,
            unbounded_command=ceiling is None,unbounded_verification=ceiling is None,
            idle_seconds=idle,on_progress=watch,
            mediation_factory=lambda **kw:mediator,
            **cli_options)(**session)
        if 'command' in capabilities.names:
            capabilities._specs['command']['description']+=' Python executable: '+str(Path(sys.executable).resolve())+'.'
            if node_executable:
                capabilities._specs['command']['description']+=' Node executable: '+program(node_executable)+'.'
        return mediator
    return bind


def sandbox_verifiers(verifiers, root):
    """Registered checks with an absolute program, as the sandbox runs them (relative: the project, then PATH), and
    without the pytest folder tare put beside the candidate for a run outside it (work_units.without_own_scratch)."""
    import shutil
    from .work_units import without_own_scratch
    result = {}
    for name, row in verifiers.items():
        argv = without_own_scratch(list(row['argv']), root)
        program = Path(argv[0])
        found = (program if program.is_absolute() else Path(root)/program if len(program.parts) > 1
                 else shutil.which(argv[0]))
        if found and Path(found).is_file():  # as program(), not strict on Windows
            argv[0] = str(Path(found).resolve()) if sys.platform == 'win32' else os.path.abspath(found)
        result[name] = {**row, 'argv': argv}
    return result


def checks_factory(config, custody, invocation_id, activity=None):
    """The command mediation of a native session without command protection: its registered checks (and read-only
    search) run in the sandbox, with no model review. A project whose checks cannot be bound there (too many secrets,
    folders too deep) gets each check refused with the reason, never run outside the sandbox."""
    bind = factory({k: v for k, v in config.items() if k != 'terminal'}, {}, custody,
                   'Run the registered checks of this session.', invocation_id, activity, checks_only=True)

    def bound(**session):
        try:
            return bind(**session)
        except (ValueError, OSError) as exc:
            reason = 'This project\'s checks cannot run in the sandbox, so none was run: '+str(exc)

            class Refused:
                def execute(self, facts, effect):
                    try:
                        if json.loads(facts.payload_json).get('read_only') is True:
                            return effect()  # read-only search, unconfined as without the sandbox
                    except (ValueError, TypeError, AttributeError):
                        pass
                    raise ActionRefused(reason)
            return Refused()
    return bound


def conversation_verifier(control, custody, config, deployment, tree, unit, commands, *, outside=None,
                          read_only=False, cancelled=None):
    """The runner of a candidate's host checks. With the project's command protection: its command gate, as before.
    Without it: the same sandbox and policy with no model review, where this host has the sandbox; elsewhere the
    plain process as the user, saying so in each check's receipt. `outside(name, argv, why)` -> (run, note) decides
    whether a check the sandbox blocked (or, on a host without one, a check of a read-only project) runs outside it;
    without it nothing runs outside. A protected project is never asked: it keeps its policy."""
    import subprocess
    from uuid import uuid4
    from .work_units import SANDBOX_LIMITS, managed_check, stop_reason
    protected = config.get('command_protection') is not None
    cancelled = cancelled or control.should_stop

    def held(argv, limitation, note):
        done = subprocess.CompletedProcess(argv, 1, '', '')
        done.execution_limitation = limitation+' Not run: '+note+'.'
        return done

    def unsandboxed(name, argv, kwargs, note):
        done = managed_check(argv, **{**kwargs, 'cancelled': cancelled})
        done.isolation = note
        return done

    def named(argv):
        name = next((name for name, command in commands.items() if list(argv) == list(command)), None)
        if name is None:
            raise ValueError('The host check is not declared in this candidate.')
        return name
    if not protected and not sandbox_available():
        def plain(argv, **kwargs):
            name, note = named(argv), 'not isolated: no sandbox on this system'
            if read_only:  # a read-only project never runs repository code unisolated unasked
                limitation = ('ISOLATION_UNAVAILABLE: this system has no sandbox and this project is read only, so '
                              'its check would run as the user, with the network and the user\'s files in reach.')
                allowed, why = outside(name, argv, limitation) if outside else (False, 'no one decided it')
                if not allowed:
                    return held(argv, limitation, why)
                note += '; run by the user\'s decision ('+why+')'
            return unsandboxed(name, argv, kwargs, note)
        return plain
    from compute_plane.native_capabilities import NativeCapabilities
    from compute_plane.native_models import object_json
    from tare_tools_agent_runtime import EffectRequest, ToolCall
    # The turn's own control: a command question stops its clock; the mediator steadies it for each command.
    repository = unit.get('repository') or next(iter(config['repositories']))
    session_id = 'candidate-checks-'+uuid4().hex
    child = {'repositories': {repository: str(Path(tree).resolve())},
             'writable': {repository: list(unit['target_paths'])},
             **({'command_protection': config['command_protection']} if protected else {})}
    refused = None
    try:
        from .work_units import without_own_scratch
        # Registered as the sandbox runs them: pytest's folder is the sandbox's; a run outside keeps `commands`.
        admitted={name:without_own_scratch(argv,tree) for name,argv in prepared_checks(commands).items()}
        child['verifiers']={name:{'repository':repository,'argv':argv} for name,argv in admitted.items()}
        scratch = Path(custody)/'host-check-scratch'
        scratch.mkdir(parents=True, exist_ok=True)
        (Path(custody)/'host-checks').mkdir(parents=True, exist_ok=True)
        caps = NativeCapabilities(session_id=session_id, binding=control.binding,
            repositories=child['repositories'], writable=child['writable'],
            verifiers=child['verifiers'],
            scratch_root=scratch, role='implementer',
            capabilities=['read', 'verify'], specgraph_edit_context=False)
        # A verification-only request can differ from the saved implementation goal.
        # The reviewer needs the host's exact selected checks and their execution
        # authority, not just that old goal (whose source-write scope may be empty).
        context=json.dumps({'work':config.get('command_context') or json.loads(encode_context(unit)),
            'verification':{'source':'Host-selected registered checks for the requested verification or delivery.',
                'commands':admitted,'scope':'Execute only these checks in this private candidate. '
                    'Test artifacts may use the owned scratch; no project application or network is authorized.'}},ensure_ascii=False)
        port = factory(child, deployment, Path(custody)/'host-checks',
                       context, session_id,host_checks=True,checks_only=not protected)(session_id=session_id,
                       binding=control.binding, control=control, config=child, custody=custody, scratch=scratch,
                       capabilities=caps)
        caps.bind_command_mediation(port)
    except (ValueError, OSError) as exc:
        if protected:
            raise
        # Too many secrets or nested repositories, a folder too deep, a check program not found: no check of this
        # candidate can run in the sandbox. Each asks, as a blocked check does; none runs outside silently.
        refused = 'ISOLATION_UNAVAILABLE: this project\'s checks cannot run in the sandbox: '+str(exc)

    def run(argv, **kwargs):
        name, done, limitation = named(argv), None, refused
        if not refused:
            done = sandboxed(name, argv, kwargs)
            limitation = done.execution_limitation or ''
            if protected:
                return done
            if getattr(done, 'stalled_outside', None):  # the user's answer to the stall question, not the sandbox's
                return unsandboxed(name, argv, kwargs, 'run outside the sandbox by the user\'s decision, because in the '
                                   'sandbox '+done.stalled_outside)
            if not limitation.startswith(SANDBOX_LIMITS):
                return blocked_during(name, argv, kwargs, done) if done.sandbox_blocked else done
        allowed, why = outside(name, argv, limitation) if outside else (False, 'no one could be asked')
        if not allowed:
            if done is None:
                return held(argv, limitation, why)
            done.execution_limitation = limitation+' Not run outside the sandbox: '+why+'.'
            return done  # its sandboxed output stays in the receipt
        return unsandboxed(name, argv, kwargs, 'run outside the sandbox by the user\'s decision ('+why+'), because '
                           'the sandbox blocked it: '+limitation.split(':', 1)[0])

    def blocked_during(name, argv, kwargs, done):
        """A red check whose output shows the sandbox blocked something: still red, and the user is asked. A yes
        reruns it outside the sandbox, and that run decides; a no keeps it red with a hint for the model."""
        what, line = done.sandbox_blocked
        allowed, why = (outside(name, argv, f'{BLOCKED_DURING}: {what}. Output: {line}') if outside
                        else (False, 'no one could be asked'))
        if not allowed:
            done.isolation = (f'the sandbox blocked {what} during this check ("{line}"), so its failure may come '
                              f'from the sandbox, not from the code; it was not run outside the sandbox: {why}')
            return done
        return unsandboxed(name, argv, kwargs, f'run outside the sandbox by the user\'s decision ({why}), because the '
                           f'sandbox blocked {what} during it; this run\'s result decides')

    def sandboxed(name, argv, kwargs):
        effect_id, stall = 'verify-'+uuid4().hex, getattr(port, 'stall', None)
        if stall is not None:  # someone can be asked; "run it outside" only where the sandbox question could be
            stall.watch(effect_id, name, argv, outside=outside is not None and not protected)
        run_control = control
        req_timeout = kwargs.get('timeout')
        if (isinstance(req_timeout, (int, float)) and not isinstance(req_timeout, bool)
                and math.isfinite(req_timeout) and req_timeout > 0):
            from tare_tools_agent_runtime import ExecutionControl
            bound_deadline = min(control.deadline_monotonic, control.monotonic() + float(req_timeout))
            run_control = ExecutionControl(control.binding, control.cancellation, bound_deadline,
                                           monotonic=control.monotonic,
                                           binding_is_current=control.binding_is_current)
        result = caps.execute(EffectRequest(session_id, effect_id,
            ToolCall('verify', 'verify', json.dumps({'name': name}))), run_control)
        value = object_json(result.output_json)
        if result.status not in {'succeeded', 'failed'} or 'returncode' not in value:
            process = value.get('process') or {}
            why = stop_reason(process)
            if why:  # unjudged, as a check that did not finish; reaching a limit shows no sandbox block
                done = subprocess.CompletedProcess(argv, 1, value.get('partial_output') or '', '')
                done.execution_limitation = 'Check stopped: '+why+'.'
                done.sandbox_blocked = None
                done.stalled_outside = why if stall is not None and stall.choices.get(effect_id) == 'outside' else None
                return done
            stopped = next((label for key, label in (('cancelled', 'cancelled'),
                ('output_limit', 'exceeded its output limit')) if process.get(key)), None)
            reason = (stopped or value.get('reason') or getattr(port, 'launch_refused', None)  # windows_isolation
                      or value.get('error_type') or result.status)
            raise ValueError(('Protected' if protected else 'Sandboxed')+f' verification was refused: {name}: {reason}')
        completed = subprocess.CompletedProcess(argv, value.get('returncode', 1),
                                                value.get('output', ''), '')
        completed.execution_limitation = verification_limitation(value)
        policy = getattr(port, 'policy', None)
        completed.sandbox_blocked = None if completed.execution_limitation else sandbox_blocked(value,
            (*policy.read_only, *policy.read_write) if policy is not None else ())
        return completed
    if not refused and callable(getattr(port,'close',None)):run.close=port.close
    return run


_APP_CONTROL_POLICY_RE = re.compile(
    r'An Application Control policy has blocked this file|ERROR_SYSTEM_INTEGRITY_POLICY_VIOLATION',
    re.IGNORECASE,
)
_APP_CONTROL_CODE_RE = re.compile(
    r'\(os error 4551\)|\[WinError 4551\]|0x800711c7|could not execute process',
    re.IGNORECASE,
)
_EXECUTED_TEST_FAILURE_RE = re.compile(
    r'test result: FAILED\.\s+\d+ passed;\s+[1-9]\d* failed|'
    r'={3,}\s*FAILURES\s*={3,}|'
    r'\bFAILED\s*\([^)]*failures=[1-9]|'
    r'(?:^|\n)(?:E\s+)?AssertionError\b|'
    r'(?:^|\n)---\s+FAIL:\s|'
    r'(?:^|\n)\s*not ok\s+\d',
)


def application_control_limitation(output):
    """Explain Windows Smart App Control / Application Control binary refusal (os error 4551) without blaming the sandbox.

    Returns an explicit `HOST_APPLICATION_CONTROL_BLOCKED:` receipt note when Windows refused to launch a newly
    compiled test binary before test assertions ran, else None. Not in `SANDBOX_LIMITS`, so Tare does not ask to
    leave the sandbox for a host OS policy decision.
    """
    text = str(output or '')
    if not (_APP_CONTROL_POLICY_RE.search(text) and _APP_CONTROL_CODE_RE.search(text)):
        return None
    if _EXECUTED_TEST_FAILURE_RE.search(text):
        return None
    return (
        'HOST_APPLICATION_CONTROL_BLOCKED: Windows Application Control (Smart App Control, os error 4551) '
        'blocked execution of a newly built binary ("An Application Control policy has blocked this file"). '
        'This is a host OS policy decision rather than a sandbox restriction or a failing test assertion, '
        'so rerunning outside the sandbox is not requested automatically. Rerun the check or review Windows '
        'Application Control settings.'
    )


def verification_limitation(value):
    """A check the sandbox stopped (MXC's loopback socket pair hang, or pytest tests that each failed on a
    connection or a secret file the sandbox denied, in MXC or bubblewrap), or that Windows Application Control
    (Smart App Control, os error 4551) refused to launch, is inconclusive, never a failing-code verdict."""
    output = str(value.get('output') or '')
    backend = (value.get('process') or {}).get('confinement', {}).get('backend')
    if value.get('returncode') and backend != 'linux-bwrap':
        app_control = application_control_limitation(output)
        if app_control:
            return app_control
    if (value.get('returncode') and backend == 'windows-mxc'
            and all(part in output for part in ('asyncio', 'socket.py',
                'in _fallback_socketpair', 'in accept', 'Timeout'))):
        return ('ISOLATION_INTERNAL_IPC_UNAVAILABLE: the MXC check waited forever for a loopback socket pair. '
            'The sandbox denies loopback. tare gives Python an AF_UNIX socket.socketpair there, so asyncio runs, '
            'but tests that open real TCP or UDP servers on 127.0.0.1, Python started with -I, -E or -S or with '
            'a scrubbed environment or under a profile folder name too long for the socket path (its stderr says '
            'so), and libraries that build their own loopback connections still fail. '
            'This does not establish failing test assertions. Inspect the required check scope or use a '
            'compatible execution policy; do not remove required checks, change tests to hide this limitation, '
            'or silently enable host networking.')
    def denied(section):
        # The failure raised (pytest's E lines, not captured output) is a connect the sandbox refused: WSAEACCES,
        # a socket error only, or ERROR_ACCESS_DENIED completing asyncio's overlapped connect (windows_events.py,
        # finish_connect). A bare "Access is denied" can be the test's own file error, so it never counts.
        raised = '\n'.join(line for line in section.splitlines() if line.startswith('E '))
        if backend == 'linux-bwrap':  # an unreachable network or a failed name lookup; its own loopback works
            return '[Errno 101]' in raised or '[Errno -3]' in raised
        return '[WinError 10013]' in raised or ('[WinError 5]' in raised and 'windows_events.py' in section
                                                and 'finish_connect' in section)
    def secret(line):
        # A permission error on a path whose own name the sandbox denies (`.env`, `.npmrc`...), read back from the
        # message's repr. Another exception, wording or name, or a path that does not parse, is not this.
        found = re.fullmatch(r'PermissionError: \[(?:Errno 13|WinError 5)\] (?:Permission|Access is) denied: '
                             r'''(['"].*['"])''', line)
        try:
            path = ast.literal_eval(found[1]) if found else None
        except (ValueError, SyntaxError):
            return False
        return isinstance(path, str) and sandbox_secrets.secret(ntpath.basename(path),
                                                                ntpath.basename(ntpath.dirname(path)))
    def kind(section):
        raised = [line[1:].strip() for line in section.splitlines() if line.startswith('E ') and line[1:].strip()]
        return 'network' if denied(section) else 'secret' if raised and all(map(secret, raised)) else 'failure'
    sections = [] if value.get('output_truncated') else pytest_failures(output)
    kinds = {kind(section) for section in sections}
    if not (value.get('returncode') and backend in ('windows-mxc', 'linux-bwrap') and sections
            and 'failure' not in kinds):
        return None
    if kinds == {'network'}:
        return ('ISOLATION_NETWORK_DENIED: every failing test of this check failed because the sandbox denied a '
            + ('network connection or a name lookup (the sandbox has its own loopback, but it cannot reach the '
               'network or the services of this machine)' if backend == 'linux-bwrap' else
               'network connection on this machine (loopback included)')
            + ', so these tests cannot be judged inside the '
            'sandbox. This does not establish failing test assertions. Do not remove required checks, change '
            'tests to hide this limitation, or silently enable host networking.')
    both = 'network' in kinds
    return ('ISOLATION_SECRET_DENIED: every failing test of this check failed because the sandbox denied it a secret '
        'file' + (' or a network connection' if both else '') + ': the sandbox does not let commands read secret '
        'files such as .env, so these tests cannot be judged inside the sandbox. This does not establish failing '
        'test assertions. Do not copy secrets into other files, rename them or change tests to hide this'
        + (', or silently enable host networking' if both else '') + '; the user decides whether such a check may '
        'run outside the sandbox.')


# What the sandbox blocked, by the line a test runner printed (measured in the real sandbox, 2026-11-13: pytest,
# unittest, node --test, cargo test). Broad on purpose: it only asks the user (it never makes a red check
# inconclusive), and a yes reruns the check outside the sandbox, whose own result decides.
BLOCKED_LINES = (
    # Python, Node, .NET, Rust: a connect the sandbox refused (WSAEACCES); Python's asyncio reports ERROR_ACCESS_DENIED.
    (re.compile(r'\[WinError 10013\]|\bWSAEACCES\b|\bconnect EACCES\b|\[WinError 5\].*finish_connect'
                r'|\bcode: 10013\b'), 'a network connection'),
    (re.compile(r'getaddrinfo failed|\[Errno 1100[12]\]|\bgetaddrinfo (?:ENOTFOUND|EAI_AGAIN)\b'
                r'|Could not resolve host'), 'a network name lookup'),
    # Node resolves every script's real path, which reads the drive's root folder: the sandbox denies it. Where the
    # binding avoids that (NODE_OPTIONS), a Node older than 12 rejects the option and exits (the line Node prints for
    # any option it rejects there; without the option it fails on the root folder).
    (re.compile(r'''\b(?:EPERM|EACCES)\b.*\b(?:lstat|stat|realpath)\b '[A-Za-z]:\\{1,2}'$'''
                r'|is not allowed in NODE_OPTIONS'), "the drive's root folder, which Node reads to load any script"),
    (re.compile(r'rustup could not choose a version'), 'the Rust toolchain in your user profile'),
    # Rust's io::Error names no path: a secret file such as .env, or a write outside the check's write scopes.
    (re.compile(r'\bkind: PermissionDenied\b|\(os error 5\)'), 'a file it may not read or write'),
)
DENIED_PATH = re.compile(r'''(?:Permission denied|Access is denied|\bEACCES\b|\bEPERM\b)[^'"]*(['"])(.+?)\1''')
# The same for the Linux sandbox (bubblewrap), from what it gave in a real run: a masked secret reads as EACCES,
# a write to a read-only scope or a mask as EROFS, a network address as ENETUNREACH. It has its own loopback, so a
# refused connection may be the test's own server or a service of this machine the sandbox cannot reach.
LINUX_BLOCKED_LINES = (
    (re.compile(r'Network is unreachable|\bENETUNREACH\b|\[Errno 101\]|\(os error 101\)'), 'a network connection'),
    (re.compile(r'Temporary failure in name resolution|\[Errno -3\]|\bEAI_AGAIN\b|Could not resolve host'),
     'a network name lookup'),
    (re.compile(r'Connection refused|\bECONNREFUSED\b|\[Errno 111\]'), 'a connection to a service on this machine'),
    (re.compile(r'Read-only file system|\bEROFS\b|\[Errno 30\]'), 'a file it may not write'),
    (re.compile(r'rustup could not choose a version'), 'the Rust toolchain in your user profile'),
    (re.compile(r'\bkind: PermissionDenied\b|\(os error 13\)'), 'a file it may not read or write'),
    (re.compile(r'^bwrap: '), 'the sandbox itself, which could not start'),
)
# A path outside every scope does not exist inside the Linux sandbox: one that exists here was hidden by it.
MISSING_PATH = re.compile(r'''(?:No such file or directory|\bENOENT\b)[^'"]*(['"])(.+?)\1''', re.IGNORECASE)


def sandbox_blocked(value, readable=()):
    """(what, line) when a check that failed in the sandbox printed a line saying the sandbox blocked something,
    else None. Not a verdict: the check stays red; it lets tare ask whether to rerun it outside the sandbox.
    `readable`: the sandbox's read and write scopes; a denied absolute path outside all of them is the sandbox's."""
    output = str(value.get('output') or '')
    backend = (value.get('process') or {}).get('confinement', {}).get('backend')
    if not value.get('returncode') or backend not in ('windows-mxc', 'linux-bwrap'):
        return None
    linux = backend == 'linux-bwrap'
    if not linux and value.get('returncode') == DLL_INIT_FAILED and not output.strip():
        return ('DLL initialization in the Windows sandbox (STATUS_DLL_INIT_FAILED / 0xC0000142)',
                'exit 3221225794 (0xC0000142, STATUS_DLL_INIT_FAILED) with no output')
    # MXC can time out a TCP connect instead of returning WSAEACCES. Require the actual stdlib
    # connect frame and terminal exception. A generic timeout or failed assertion stays a plain failure.
    if not linux and re.search(
            r'File "[^"\r\n]*[\\/]socket\.py", line \d+, in create_connection\s+'
            r'sock\.connect\(sa\)\s+TimeoutError: timed out\s*\Z', output[-8192:]):
        return 'a network connection', 'socket.create_connection timed out at sock.connect(sa)'
    if linux:
        scopes = [posixpath.normpath(str(p)) for p in readable]
    else:
        scopes = [re.sub(r'^\\{1,2}\?\\', '', ntpath.normcase(str(p))).rstrip('\\') for p in readable]

    def outside(path):
        if linux:
            path = posixpath.normpath(path)
            return bool(scopes and path.startswith('/')
                        and not any(path == s or path.startswith(s+'/') for s in scopes))
        folded = ntpath.normcase(path)
        return bool(scopes and re.match(r'[a-z]:\\', folded)
                    and not any(folded == s or folded.startswith(s+'\\') for s in scopes))
    for line in output.splitlines()[-2000:]:
        line = line.strip()[:400]
        for pattern, what in LINUX_BLOCKED_LINES if linux else BLOCKED_LINES:
            if pattern.search(line):
                return what, line[:200]
        found = DENIED_PATH.search(line)
        if found:
            path = found[2].replace('\\\\', '\\')
            if not linux:
                path = re.sub(r'^(?:\\{1,2}|//)\?[\\/]', '', path)
            if sandbox_secrets.secret(ntpath.basename(path), ntpath.basename(ntpath.dirname(path))):
                return 'a secret file ('+ntpath.basename(path)+')', line[:200]
            if outside(path):
                return 'a file outside the folders checks may read ('+path[:120]+')', line[:200]
        found = linux and MISSING_PATH.search(line)
        if found and outside(found[2]) and os.path.exists(found[2]):
            return 'a file outside the folders checks may read ('+found[2][:120]+')', line[:200]
    return None


def pytest_failures(output):
    """The text of each failure and error section of pytest's reports; [] when one cannot be delimited."""
    sections, current = [], None
    for line in output.splitlines():
        text = line.strip()
        if re.fullmatch(r'=+ (FAILURES|ERRORS) =+', text):
            current = []  # inside a report, before its first section
        elif re.fullmatch(r'=+ .+ =+', text):
            current = None
        elif re.fullmatch(r'_{3,} \S.* _{3,}', text):
            if current is None:
                return []  # a section outside FAILURES and ERRORS: unknown, so nothing is attributed
            current = [line]
            sections.append(current)
        elif current is not None:
            current.append(line)
    return [] if current is not None else ['\n'.join(s) for s in sections]  # a report that never ended


def encode_context(unit):
    return json.dumps({k: unit[k] for k in ('title', 'criteria', 'target_paths')}, ensure_ascii=False)


def protected_work_verifier(control, train_dir, *, descriptor, settings, outside=None):
    """Compose the existing command gate for host verification of a pinned candidate. Without command protection
    (checks_only): the same sandbox with no model review. A check it blocks is not accepted (no one can be asked in a
    Work run) unless the project's user chose to run such checks outside it: then `outside` runs it as before."""
    import subprocess
    import tempfile
    from compute_plane.command_mediation import CommandFacts, environment_digest
    from compute_plane.managed_process import run_process
    from compute_plane.native_effect_recovery import EffectReceipts
    from compute_plane.native_journal import regular, save_json
    from tare_tools_agent_runtime import EffectRequest, ToolCall
    from .native_work_context import encode, work_packet

    checks_only = settings.get('command_protection') is None
    if checks_only:
        policy, deployment = None, {}
    else:
        policy = saved(settings['command_protection'])
        deployment = settings['command_protection_deployment']
        if policy != settings['command_protection'] or prepare(policy, deployment) != policy:
            raise ValueError('NATIVE_WORK_COMMAND_PROTECTION_IDENTITY_CHANGED')
    session_id = settings['session_id']
    scratch = regular(Path(settings['custody']) / 'scratch')
    scratch.mkdir(exist_ok=True)
    from .flow_activity import observer
    on_activity, activity_source = observer(settings['custody'], 'Candidate verification', kind='attempt')
    review_activity = on_activity
    if on_activity is not None and activity_source is not None:
        def review_activity(event):
            on_activity({'channel': 'activity',
                         'activity': {**event, 'source': activity_source}})

    def run(argv, *, cwd, timeout, env, **ignored):
        if control.should_stop():
            raise ValueError('NATIVE_CANDIDATE_CONTROL_STOPPED')
        argv = tuple(argv)
        if argv not in {tuple(check.command) for check in descriptor.verification_checks}:
            raise ValueError('NATIVE_CANDIDATE_VERIFIER_NOT_DECLARED')
        root = Path(cwd).resolve(strict=True)
        repository = descriptor.execution_repository
        declared = argv
        if checks_only:
            argv = tuple(sandbox_verifiers({'check': {'argv': list(argv)}}, root)['check']['argv'])
        from .conversation_permissions import local_work
        from .turn_engine import checks_outside_sandbox
        # The project's saved "always", never for a local implementer's work (unknown counts as local).
        always = bool(outside and settings.get('repository_root')
                      and not local_work(settings.get('local_producer') is not False)
                      and checks_outside_sandbox(settings['repository_root']))
        config = {'repositories': {repository: str(root)},
                  'writable': {repository: list(descriptor.tracked_paths)},
                  **({'verifiers': {'check': {'repository': repository, 'argv': list(argv)}}} if checks_only
                     else {'command_protection': policy})}
        packet, _ = work_packet(descriptor, settings['node'], config['repositories'])
        context = encode(packet)
        if not checks_only and len(context.encode()) > 8192:  # a reviewer's bound, as in factory
            raise ValueError('NATIVE_WORK_COMMAND_CONTEXT_OVER_BUDGET')
        effect_id = 'host-verify-' + digest({'cwd': str(root), 'argv': argv,
            'descriptor': descriptor.sha256, 'session': session_id})
        request = EffectRequest(session_id, effect_id,
            ToolCall(effect_id, 'verify', encode({'argv': argv, 'cwd': str(root)})))
        receipts = EffectReceipts(scratch, session_id, config)

        class HostCapabilities:
            names = ()
            terminal = None
            launcher = idle = None

            def bind_command_confinement(self, launcher, environment, seconds, *, verification_seconds=None,
                                         staged_effects=False,unbounded_verification=False,
                                         verification_idle_seconds=None,**command):  # only checks run here
                from compute_plane.mediated_tools import validate_command_confinement
                if self.launcher is not None:
                    raise ValueError('command_confinement_binding_invalid')
                if type(unbounded_verification) is not bool:
                    raise ValueError('unbounded_verification_must_be_bool')
                self.environment, self.seconds = validate_command_confinement(launcher, environment, verification_seconds or seconds)
                if unbounded_verification:
                    self.seconds=float('inf')
                self.idle = verification_idle_seconds  # nobody can be asked in a Work run: a stall stops it
                self.launcher = launcher

            def claim_action(self, action, authorization):
                if control.should_stop():
                    raise ValueError('NATIVE_CANDIDATE_CONTROL_STOPPED')
                return receipts.claim_action(request, action, authorization)

        capabilities = HostCapabilities()
        try:
            mediator = factory(config, deployment, scratch, context, session_id, review_activity,
                checks_only=checks_only)(session_id=session_id, binding=control.binding, control=control,
                config=config, custody=scratch, scratch=scratch, capabilities=capabilities)
        except (ValueError, OSError) as exc:
            if not checks_only:
                raise
            if always:
                return outside(declared, cwd=cwd, timeout=timeout, env=env)
            raise ValueError('NATIVE_CANDIDATE_VERIFIER_SANDBOX_UNAVAILABLE: this project\'s checks cannot run in the '
                             'sandbox and no one can be asked in a Work run: '+str(exc)[:400]) from exc
        if capabilities.launcher is None or not callable(getattr(mediator, 'execute', None)):
            raise ValueError('NATIVE_WORK_COMMAND_MEDIATION_UNAVAILABLE')
        wall = min(capabilities.seconds, control.remaining_seconds(),
                   float('inf') if timeout is None else timeout)
        facts = CommandFacts('command', session_id, repository, str(root),
            environment_digest(capabilities.environment), digest(config['writable']), argv,
            encode({'argv': argv, 'timeout': None if wall==float('inf') else wall,
                    'output_bytes': 1024*1024, 'read_only': False}),
            session_id=session_id, effect_id=effect_id, work_id=control.binding.work_id,
            binding_id=control.binding.binding_id, fence_seq=control.binding.fence)
        with tempfile.TemporaryDirectory(prefix='host-verify-', dir=scratch) as dest:
            def effect():
                if control.should_stop():
                    raise ValueError('NATIVE_CANDIDATE_CONTROL_STOPPED')
                return run_process(list(argv), cwd=str(root), dest=dest,
                    timeout=min(wall, control.remaining_seconds()), env=capabilities.environment,
                    cancelled=control.should_stop, max_output=1024*1024,
                    process_factory=capabilities.launcher,
                    **({'idle_timeout': capabilities.idle} if capabilities.idle else {}))
            try:
                process = mediator.execute(facts, effect)
            finally:
                if callable(getattr(mediator,'close',None)):mediator.close()
            save_json(regular(Path(train_dir) / 'NATIVE_VERIFIER_PROCESS.json'), process)
            if (not process['cleanup_verified'] or process['cancelled'] or process['timeout']
                    or process['output_limit'] or process.get('isolation_violation')
                    or process['exit_code'] is None):
                from .work_units import stop_reason
                why = stop_reason(process)
                raise ValueError('NATIVE_CANDIDATE_VERIFIER_INTERRUPTED'+(': '+why if why else ''))
            out = (Path(dest) / 'stdout.txt').read_bytes()
            err = (Path(dest) / 'stderr.txt').read_bytes()
            if len(out) + len(err) > 1024*1024:
                raise ValueError('NATIVE_CANDIDATE_VERIFIER_OUTPUT_LIMIT')
            observed = {'returncode': process['exit_code'], 'output': (out+err).decode('utf-8', 'replace'),
                        'process': process}
            limitation = checks_only and verification_limitation(observed)
            if limitation:
                from .work_units import SANDBOX_LIMITS
                if limitation.startswith(SANDBOX_LIMITS):
                    if always:
                        return outside(declared, cwd=cwd, timeout=timeout, env=env)
                    raise ValueError('NATIVE_CANDIDATE_VERIFIER_SANDBOX_BLOCKED: no one can be asked in a Work run, so '
                                     'this check was not run outside the sandbox: '+limitation[:400])
                raise ValueError('NATIVE_CANDIDATE_VERIFIER_HOST_BLOCKED: '+limitation[:400])
            scopes = getattr(mediator, 'policy', None)
            blocked = checks_only and sandbox_blocked(observed,
                (*scopes.read_only, *scopes.read_write) if scopes is not None else ())
            if blocked and always:
                return outside(declared, cwd=cwd, timeout=timeout, env=env)  # that run decides
            if blocked:  # still red; the hint keeps the failure from being read as the code's alone
                err += (f'\n[tare] The sandbox blocked {blocked[0]} during this check ("{blocked[1]}"), so its failure '
                        'may come from the sandbox, not from the code. Nobody can be asked in a Work run.\n').encode()
            return subprocess.CompletedProcess(declared, process['exit_code'], out, err)
    return run
