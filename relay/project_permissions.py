"""Project permission defaults and observations of immutable session scope."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import sys

from compute_plane.native_journal import custody_lock, regular, save_json
from tare_tools_agent_runtime import ConversationRejected
from .native_agent import read_json, project_instructions

from . import project_admission

DEFAULTS = {'mode': 'read', 'write_paths': [], 'project_admission': dict(project_admission.QUARANTINE)}
DEFAULT_SCHEMA = 'tare.tools/permission-defaults/1'


def validate_defaults(value):
    if not isinstance(value, dict) or set(value) - {'mode', 'write_paths', 'command_protection', 'project_admission', 'show_plan', 'checks_outside_sandbox', 'gui_checks_allowed'} or not {'mode', 'write_paths'} <= set(value) or not isinstance(value['mode'], str) or value['mode'] not in {'read', 'edit', 'commands'}:
        raise ValueError('Choose read only, edit files, or edit with system commands.')
    if type(value.get('show_plan', True)) is not bool:
        raise ValueError('Choose whether to see the plan before implementing.')
    if type(value.get('checks_outside_sandbox', False)) is not bool:
        raise ValueError('Choose whether checks the sandbox blocks run outside it.')
    if type(value.get('gui_checks_allowed', False)) is not bool:
        raise ValueError('Choose whether remembered GUI checks run on your desktop without asking.')
    paths = value['write_paths']
    if not isinstance(paths, list) or len(paths) > 32 or not paths and value['mode'] != 'read':
        raise ValueError('Enter 1–32 project-relative edit paths, or . for the whole project.')
    cleaned = []
    for path in paths:
        if isinstance(path, str):
            path = path.strip()
        if (not isinstance(path, str) or not path.strip() or len(path) > 512
                or any(c in path for c in '\\:*?[]\0\r\n') or PurePosixPath(path).is_absolute()
                or '..' in PurePosixPath(path).parts
                or any(p.endswith((' ', '.')) and p != '.' for p in PurePosixPath(path).parts)
                or '.git' in [p.casefold() for p in PurePosixPath(path).parts]):
            raise ValueError('Use relative edit paths without globs, parent traversal, .git, or trailing dots/spaces.')
        name = PurePosixPath(path.strip()).as_posix()
        if name not in cleaned:
            cleaned.append(name)
    result = {'mode': value['mode'], 'write_paths': cleaned}
    if 'show_plan' in value:  # absent: the owner's default for every project (shows_plan)
        result['show_plan'] = value['show_plan']
    if 'checks_outside_sandbox' in value:  # kept per machine (turn_engine), never in this file
        result['checks_outside_sandbox'] = value['checks_outside_sandbox']
    if 'gui_checks_allowed' in value:  # kept per machine (turn_engine), exact-argv bound, never in this file
        result['gui_checks_allowed'] = value['gui_checks_allowed']
    if 'project_admission' in value:
        result['project_admission'] = project_admission.validate(value['project_admission'])
    if value.get('command_protection') is not None:
        if value['mode'] != 'commands':
            raise ValueError('Choose Edit + system commands before enabling command protection.')
        from .command_protection import validate
        result['command_protection'] = validate(value['command_protection'])
    if len(json.dumps(result).encode()) > 16384:
        raise ValueError('Edit paths exceed the 16 KiB preferences budget.')
    return result


def preference_path(directory, project, control_root):
    project, control = str(Path(project).resolve()), str(Path(control_root).resolve())
    directory = regular(Path(directory))
    if directory.resolve().is_relative_to(Path(project)):
        raise ValueError('Project preferences must be stored outside the project.')
    key = hashlib.sha256((os.path.normcase(project)+'\0'+os.path.normcase(control)).encode()).hexdigest()
    return regular(directory/'project-permissions'/key/'preferences.json'), project, control


def default_path(directory):
    """The owner's choices for every project, beside each project's own preferences."""
    return regular(Path(directory)/'project-permissions'/'defaults.json')


def show_plan_default(directory):
    """The owner's "Before implementing" for projects without a choice of their own; never chosen: show and ask."""
    path = default_path(directory)
    if not path.exists():
        return True
    try:
        value = read_json(path, 4096)
    except ConversationRejected as exc:
        raise ValueError('Saved defaults for every project contain invalid JSON; the file was preserved.') from exc
    if set(value) != {'schema', 'show_plan'} or value['schema'] != DEFAULT_SCHEMA or type(value['show_plan']) is not bool:
        raise ValueError('Saved defaults for every project have another format; the file was preserved.')
    return value['show_plan']


def save_show_plan_default(directory, show_plan):
    if type(show_plan) is not bool:
        raise ValueError('Choose whether to see the plan before implementing.')
    path = default_path(directory)
    path.parent.mkdir(parents=True, exist_ok=True)
    save_json(path, {'schema': DEFAULT_SCHEMA, 'show_plan': show_plan})


def shows_plan(directory, defaults):
    """Before implementing: the project's own choice, else the owner's default, else show me the plan and ask."""
    return defaults['show_plan'] if 'show_plan' in defaults else show_plan_default(directory)


def read_defaults(directory, project, control_root):
    """The TUI's defaults for a project; the permission mode itself is the one every frontend shares
    (turn_engine.project_permission_mode), while the edit paths stay in this scope's file."""
    defaults, revision = stored_defaults(directory, project, control_root)
    # Inspection preserves stale consent; save and session use validate source pins.
    from .turn_engine import project_permission_mode
    mode = project_permission_mode(preference_path(directory, project, control_root)[1])
    if mode and mode != defaults['mode']:
        defaults = validate_defaults({**{k: v for k, v in defaults.items() if k != 'command_protection' or mode == 'commands'},
                                      'mode': mode, 'write_paths': defaults['write_paths'] or ['.']})
    policy = defaults.get('project_admission') or {}
    repo = project_admission.repository(project) if policy.get('mode') in ('quarantine', 'trusted') else None
    if repo is not None:  # in Git the repository's record decides, for every worktree of it
        trust = repository_trust(directory, repo, control_root)
        if trust is None and policy['mode'] == 'trusted':  # untrusted from another worktree
            defaults = {**defaults, 'project_admission': dict(project_admission.QUARANTINE)}
        elif trust is not None and policy['mode'] == 'quarantine':  # no second review of the same history
            defaults = {**defaults, 'project_admission': {'mode': 'trusted', 'root_sha256': None,
                                                          'nested': trust['nested']}}
    from .turn_engine import checks_outside_sandbox, gui_checks_allowed_entries
    if checks_outside_sandbox(project):  # the sandbox question's "always", shared like the mode
        defaults = {**defaults, 'checks_outside_sandbox': True}
    if gui_checks_allowed_entries(project):
        defaults = {**defaults, 'gui_checks_allowed': True}
    return defaults, revision


def trust_path(directory, repository, control_root):
    key = hashlib.sha256((repository+'\0'+os.path.normcase(str(Path(control_root).resolve()))).encode()).hexdigest()
    return regular(Path(directory)/'repository-trust'/(key+'.json'))


def repository_trust(directory, repo, control_root):
    """The record of a repository the operator trusted from any of its worktrees, or None."""
    path = trust_path(directory, repo, control_root)
    if not path.exists():
        return None
    try:
        value = read_json(path, 4096)
    except ConversationRejected:
        return None
    return value if value.get('repository') == repo and type(value.get('nested')) is bool else None


def stored_defaults(directory, project, control_root):
    path, project, control = preference_path(directory, project, control_root)
    if not path.exists():
        return {**DEFAULTS, 'write_paths': [], 'project_admission': dict(project_admission.QUARANTINE)}, 'missing'
    try:
        value = read_json(path, 32768)
    except ConversationRejected as exc:
        raise ValueError('Saved project preferences contain invalid JSON; the file was preserved.') from exc
    if (set(value) != {'schema', 'project', 'control_root', 'defaults'}
            or value['schema'] != 'tare.tools/project-permissions/1'
            or Path(value['project']) != Path(project) or Path(value['control_root']) != Path(control)):
        raise ValueError('Saved project preferences have a different scope; the file was preserved.')
    defaults = validate_defaults(value['defaults'])
    return defaults, hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def save_defaults(directory, project, control_root, defaults, expected_revision):
    defaults = validate_defaults(defaults)
    outside = defaults.pop('checks_outside_sandbox', None)  # absent: unchanged
    gui_allowed = defaults.pop('gui_checks_allowed', None)  # absent: unchanged; False clears remembered exact GUI checks
    path, project, control = preference_path(directory, project, control_root)
    if not Path(project).is_dir():
        raise ValueError('Project directory is unavailable.')
    path.parent.mkdir(parents=True, exist_ok=True)
    with custody_lock(path.parent):
        _, revision = stored_defaults(directory, project, control)
        if not expected_revision or revision != expected_revision:
            raise ValueError('Project defaults changed. Refresh before saving again.')
        if 'project_admission' in defaults:
            project_admission.check(project, defaults['project_admission'])
        save_json(path, {'schema': 'tare.tools/project-permissions/1', 'project': project,
                         'control_root': control, 'defaults': defaults})
        admission = defaults.get('project_admission')
        repo = None if admission is None else project_admission.repository(project)
        if repo is not None:  # trust belongs to the repository: every worktree of it shares the choice
            trust = trust_path(directory, repo, control)
            if admission['mode'] == 'trusted':
                trust.parent.mkdir(parents=True, exist_ok=True)
                save_json(trust, {'schema': 'tare.tools/repository-trust/1', 'repository': repo,
                                  'nested': admission['nested']})
            elif admission['mode'] == 'quarantine' and trust.exists():
                trust.unlink()
        from .turn_engine import clear_gui_checks_allowed, set_checks_outside_sandbox, set_project_permission_mode
        set_project_permission_mode(project, defaults['mode'])  # tare serve's /mode reads the same choice
        if outside is not None:
            set_checks_outside_sandbox(project, outside)
        if gui_allowed is False:
            clear_gui_checks_allowed(project)
        return read_defaults(directory, project, control)


def admission_status(defaults):
    """Absent policy is legacy saved consent, not retroactive project adoption."""
    return defaults.get('project_admission', {}).get('mode', 'legacy')


def preview_admission(project):
    return project_admission.preview(project)


def configure_admission(defaults, project, reviewed=None, *, load_instructions=False, nested=False):
    """Permissions are an independent explicit choice, including edit in quarantine."""
    if nested and not load_instructions:
        raise ValueError('Nested instructions require explicit instruction adoption.')
    policy = (project_admission.configure(project, reviewed, nested=nested) if load_instructions
              else dict(project_admission.QUARANTINE))
    return validate_defaults({**defaults, 'project_admission': policy})


def profile_values(defaults):
    defaults = validate_defaults(defaults)
    return ('explorer' if defaults['mode'] == 'read' else 'implementer',
            defaults['mode'] == 'commands' and 'command_protection' not in defaults, list(defaults['write_paths']))


def check_isolation(defaults, protection, saved=False, read_only=None):
    """Where the checks tare runs for a model's work run, whatever the System commands line says. `saved`: a saved
    conversation's view, which the project's later mode does not change (its checks read the mode when they run).
    `read_only`: the viewed draft's own role when there is one, so a concurrent save does not change what it shows."""
    gui_note = (['Remembered exact GUI checks (.tare/checks.json mode="gui"): run on your desktop without asking '
                 '(uncheck in /permissions to ask again; never for a local model\'s work or headless runs).']
                if defaults.get('gui_checks_allowed') else [])
    if protection:
        return ['Checks: in the Windows sandbox, under this project\'s command protection.', *gui_note]
    from .command_protection import no_sandbox_why, sandbox_available
    if not sandbox_available():
        read_only = defaults['mode'] == 'read' if read_only is None else read_only
        why = no_sandbox_why()  # Linux: what is missing, from the Kernel's support query
        return ['Checks: not isolated: no sandbox on this system. They run as you, with network access and your '
                'files in reach' + ('; in a read-only project tare asks you first.' if saved else
                '.' if not read_only else '; in this read-only project they run '
                'without asking, as you chose (clear "Run checks the sandbox blocks outside it" above to be asked).'
                if defaults.get('checks_outside_sandbox') else '; in this read-only project tare asks you first.'),
                *(['Why there is no sandbox: ' + why] if why else []),
                'A local implementer is refused on this system: a local model runs only where its checks are isolated.',
                *([LOCAL_WORK_ASKED] if defaults.get('checks_outside_sandbox') else []), *gui_note]
    return ['Checks: in the '+('Linux' if sys.platform == 'linux' else 'Windows')+' sandbox, in every mode: no '
            'network, the project and its runtimes read only, '
            'writes only to the edit paths and scratch, secret files denied. No model reviews them: tare registered '
            'them, no model typed them.',
            'Checks the sandbox blocks: ' + ('run outside it without asking (saved for this project; clear "Run '
            'checks the sandbox blocks outside it" above to be asked again).' if defaults.get('checks_outside_sandbox')
            else 'tare asks you before running one outside it (it would then reach the network and your files); '
            'without the TUI it stays unjudged and its change is not applied.'),
            *([LOCAL_WORK_ASKED] if defaults.get('checks_outside_sandbox') else []), *gui_note]


# Beside the project's saved "always" (conversation_permissions.local_work).
LOCAL_WORK_ASKED = ("This does not apply to checks of a local model's work (local-only mode, --prefer_local, a local "
                    'implementer): those are asked about each turn, and never run outside without the TUI.')


def vendor_cli_isolation():
    """Honest transport-sandbox status line for official vendor inference CLIs (Claude Code, Codex, AGY)."""
    from .command_protection import vendor_cli_sandbox_status
    status = vendor_cli_sandbox_status()
    mode = status.get('mode', 'auto')
    reason = status.get('reason')
    if mode == 'off':
        return ['Vendor CLIs (Claude Code, Codex, AGY): OS sandbox off (TARE_VENDOR_CLI_SANDBOX=off); '
                'environment scrubbed (ambient secrets stripped).']
    if status.get('available'):
        backend = status.get('backend')
        req_note = ' Mode: required (fails closed if unavailable).' if mode == 'required' else ''
        if backend == 'windows-mxc':
            return ['Vendor CLIs (Claude Code, Codex, AGY): in the Windows sandbox (windows-mxc, public-egress; '
                    'loopback, LAN and Tailscale blocked, credentials and cross-vendor folders denied, '
                    'environment scrubbed).' + req_note]
        if backend == 'linux-bwrap':
            return ['Vendor CLIs (Claude Code, Codex, AGY): in the Linux sandbox (linux-bwrap, host-egress; '
                    'mount allowlist, credential and cross-vendor masks, seccomp/namespaces, '
                    'environment scrubbed).' + req_note]
        return [f'Vendor CLIs (Claude Code, Codex, AGY): in the OS sandbox ({backend}, {status.get("network")}; '
                'environment scrubbed).' + req_note]
    if mode == 'required':
        detail = f': {reason}' if reason else '.'
        return ['Vendor CLIs (Claude Code, Codex, AGY): OS sandbox required (TARE_VENDOR_CLI_SANDBOX=required) '
                'but unavailable on this host — vendor CLI calls fail closed (CLI_SANDBOX_UNAVAILABLE)' + detail]
    detail = f' — {reason}' if reason else '.'
    return ['Vendor CLIs (Claude Code, Codex, AGY): not OS-sandboxed on this host '
            '(environment scrubbed; ephemeral cwd)' + detail]


def permissions_view(directory, project, control_root, *, session=None, pending=None, judges_off=False,
                     local_only=False, local_model=False):
    """local_model: the selected model of the next session is local (a saved session's own model decides there)."""
    project = str(Path(project).resolve())
    defaults, revision = read_defaults(directory, project, control_root)
    nested, nested_enabled, nested_error = {}, defaults.get('project_admission', {}).get('nested', True), None
    if session:
        from .native_review_actions import review_custody
        with review_custody(session) as (_, state, config, records):
            names = [name for name, root in config['repositories'].items() if Path(root).resolve() == Path(project)]
            if len(names) != 1:
                raise ValueError('The saved conversation belongs to another project.')
            name = names[0]
            original = records[0].event().get('capabilities', [])
            tools = sorted(set(original) & set(config.get('capabilities', original)))
            role, terminal = config['role'], bool(config.get('terminal'))
            # A main chat (coordinator) never runs the terminal, nor do its workers (work_units builds them without it).
            chat, known = bool(state.get('conversation_flow')), True
            from .challenger import local  # the saved model decides, as in native_agent.run_session
            local_model = terminal and not chat and local(state['deployment'])
            protection = config.get('command_protection', {})
            paths = config['writable'].get(name, []) if 'edit' in tools else []
            checks = [key for key, row in config['verifiers'].items() if row['repository'] == name and 'verify' in tools]
            saved = [row for row in state.get('project_instructions', []) if row['repository'] == name]
            nested_enabled = state.get('scoped_instructions', False)
            if nested_enabled:
                for record in records:
                    event = record.event()
                    if event['kind'] == 'effect_returned':
                        output = json.loads(event['result']['output_json'])
                        for row in output.get('scoped_project_instructions', []):
                            if row['repository'] == name:
                                nested[row['path']] = row
                if nested:
                    from compute_plane.mediated_tools import MediatedTools
                    from compute_plane.native_instructions import ScopedInstructions
                    try:
                        resolver = MediatedTools({'role': 'explorer', 'repositories': {name: project},
                            'writable': {}, 'verifiers': {}, 'specgraph_edit_context': False})
                        ScopedInstructions(resolver.roots, resolver.path).restore(list(nested.values()))
                    except (ValueError, OSError, UnicodeError) as exc:
                        reason, _, location = str(exc).partition(':')
                        if location.startswith(name+':'):
                            location = location[len(name)+1:]
                        description = {'instruction_source_changed': 'changed',
                            'instruction_pinned_row_changed': 'changed',
                            'present_file_missing_on_disk': 'was removed',
                            'absent_file_now_exists': 'was added after this conversation started'}.get(reason)
                        nested_error = (location.strip()+' '+description if description and location else
                                        'The saved instruction files could not be validated')
            title = ('Coordinator · workers request edit access when needed' if state.get('conversation_flow') else
                     'Saved conversation · permissions remain unchanged')
    else:
        role, terminal, paths = profile_values(defaults)
        protection = defaults.get('command_protection', {})
        if pending is not None:
            role, terminal, paths = pending.role, pending.terminal, list(pending.write_paths)
            protection = getattr(pending, 'command_protection', {})
        paths = paths if role == 'implementer' else []
        tools = ['read', 'list', 'search'] + (['edit'] if role == 'implementer' else [])
        local_model = local_model or local_only
        # The TUI's selection: 'assistant' is the main chat, 'session' a /session task; otherwise it cannot tell.
        chat, known = getattr(pending, 'mode', None) == 'assistant', getattr(pending, 'mode', None) in ('assistant', 'session')
        if terminal and role == 'implementer' and not local_model and not chat:
            from compute_plane.native_terminal import TERMINAL_SPECS
            tools += list(TERMINAL_SPECS)
        if protection:
            tools.append('command')
        checks, saved, name = [], None, Path(project).name
        if pending is not None and pending.verifier.strip():
            checks = ['check (configured; validated at session start)']
            tools += ['verify'] if role == 'implementer' else []
        title = ('Next message · current unstarted conversation settings' if pending is not None else
                 'Stored defaults · applied to new conversations')
    # With the automatic judges off, a protected command is asked of the user, or in YOLO (Edit + system commands)
    # runs without a question; only the Codex native review can still look at it (command_protection.Broker.assess).
    unreviewed, review_text = '', ''
    if protection and judges_off:
        from .turn_engine import project_permission_mode
        yolo = project_permission_mode(project) == 'commands'
        manual = ('none while judges are off; the sandbox and fixed checks still apply' if yolo else
                  'you approve each command; judges are off')
        review_text = {
            'tare': manual,
            'codex': 'codex on every command; no Jev or Tare model review while judges are off',
            'both': 'codex on every command'+('' if yolo else ', after you approve it')+
                    '; no Jev or Tare model review while judges are off',
            'auto': 'codex when the execution connection is Codex, otherwise '+manual}[protection['review']]
        if protection['review'] == 'tare':
            unreviewed = ('Sandboxed, not reviewed' if yolo else 'Sandboxed, you approve each command'
                          )+' (automatic judges are off in this TUI)'
    # Local-only: the local judge classifies a command only while it is already loaded and idle; otherwise
    # Broker.assess asks once per turn in YOLO before running commands without review, or about each command.
    local = []
    if protection and local_only and not judges_off and protection['review'] in ('tare', 'both', 'auto'):
        from .turn_engine import LOCAL_JUDGE, project_permission_mode
        local = ['Classifier: local judge '+LOCAL_JUDGE+(' (when the execution connection is not Codex)'
                 if protection['review'] == 'auto' else '')+', only while it is already loaded and idle',
                 'When it is not: '+('tare asks once per turn before running commands without review'
                                     if project_permission_mode(project) == 'commands' else
                                     'tare asks you about each command')]
    effective = [title, 'Project: '+project, 'Role: '+role, 'Tools: '+(', '.join(tools) or 'None'),
                 'Editable paths: '+(', '.join(paths) or 'None'),
                 'System commands: '+(unreviewed or 'Protected noninteractive commands' if protection else
                     'Not in this chat: its coordinator and workers do not get the terminal. /session tasks do: a '
                     'terminal on this machine, not sandboxed, not reviewed, never given to a local model'
                     if terminal and chat else
                     'None for a local model: tare never gives a local model the unsandboxed terminal. Choose an '
                     'Action review for sandboxed commands' if terminal and role == 'implementer' and local_model else
                     'Terminal on this machine, not sandboxed, not reviewed'+('' if known else
                     ', for /session tasks and tare agent --terminal only: a chat\'s coordinator and workers and '
                     'local models do not get it') if terminal and any(t.startswith('terminal_') for t in tools)
                     else 'Disabled'),
                 'Configured checks: '+(', '.join(checks) or 'None in this scope')]
    if local_only:  # execution_scope.local_only_unsandboxed: a local implementer only where its checks are isolated
        from .command_protection import sandbox_available
        effective.append('Local-only mode: the local model implements only where its checks run in the sandbox; '+(
            'they do here, in every mode' if sandbox_available() else
            'there is no sandbox on this system, so nothing is implemented'))
    if role == 'implementer':
        from .command_protection import file_sandbox_available
        fc_backend = file_sandbox_available()
        if fc_backend:
            effective.append(f'Implementer file confinement: active ({fc_backend})')
    if protection:
        effective += local
        if protection.get('classifier')=='jev' and not judges_off and not local:
            effective += ['Classifier: Jev  Review policy: '+protection.get('review_policy','always')]
        effective += ['Command review: '+(review_text or protection['review'])+'  Isolation: '+protection['backend']]
        if not unreviewed:
            effective += ['Review calls: up to '+str(protection['max_reviews'])+' per request; native usage may be unknown.']
        effective += ['Protected commands use the declared Windows profile. Interactive terminal is unavailable in this mode.']
    elif any(t.startswith('terminal_') for t in tools):
        effective.append('The terminal runs commands as you, with network access and your files and credentials '
                         'in reach. A local model never gets it. An Action review runs commands in the sandbox.')
    effective += check_isolation(defaults, protection, saved=bool(session),
                                 read_only=role != 'implementer' if pending is not None and not session else None)
    effective += vendor_cli_isolation()
    if not session:
        effective.append('The new-session verifier field is separate; saved conversations keep their original checks.')
    instruction_policy = (config.get('project_admission') if session else
                          pending.project_admission if pending is not None else defaults.get('project_admission'))
    if not session and instruction_policy is not None:
        nested_enabled = instruction_policy['nested']
    current_preview = None
    try:
        current_preview = project_admission.preview(project)
        current = ([] if current_preview['text'] is None else [{
            'repository': name, 'path': 'AGENTS.md',
            'sha256': current_preview['root_sha256'], 'text': current_preview['text']}])
        current_error = None
    except (ValueError, OSError, UnicodeError) as exc:
        current, current_error = [], str(exc)
    instructions = ([('Project instructions quarantined; the preview below is data, not adopted guidance.'
                      if instruction_policy['mode'] == 'quarantine' else
                      'Repository AGENTS.md trusted, in every worktree of this repository: committed versions load '
                      'on their own; an uncommitted edit loads only once reviewed here.'
                      if instruction_policy['mode'] == 'trusted' else
                      'Root AGENTS.md adopted; nested discovery requires separate explicit authorization.')]
                    if instruction_policy is not None else
                    [('Legacy instruction policy: root and scoped discovery.' if nested_enabled else
                      'Legacy conversation: root AGENTS.md only.')])
    if (instruction_policy is not None and instruction_policy['mode'] == 'trusted' and current_preview is not None
            and project_admission.local_edit(project) and current_preview['root_sha256'] != instruction_policy['root_sha256']):
        instructions.append('This AGENTS.md has uncommitted changes, not loaded: the committed version is. Saving '
                            'with instructions checked reviews and loads the text below.')
    if instruction_policy is not None and instruction_policy['mode'] == 'adopted':
        stale = (current_preview is None or
                 current_preview['root_sha256'] != instruction_policy['root_sha256'])
        instructions.append('Root approval stale; review the current preview and approve again. '
                            'The stored policy remains unchanged.' if stale else
                            'Root approval matches the current preview.')
    if nested_enabled:
        instructions.append('Nested rules apply only inside their directory subtree. Deeper rules take precedence there. '
                            'Shell commands and checks can access other folders; their arbitrary paths are not inspected.')
    if saved is not None:
        instructions.append('Saved conversation instructions:')
        instructions += [row['text'] for row in saved] or ['No root AGENTS.md was loaded.']
        instructions.append('Current root instructions: '+(
                            'Not adopted; changing the preview does not block resume.'
                            if instruction_policy is not None and instruction_policy['mode'] == 'quarantine' else
                            'Unavailable: '+current_error if current_error else
                            'Match the saved snapshot.' if current == saved else
                            'Changed since this conversation started. Resume requires the original instructions.'))
        if current != saved and current:
            instructions += ['Current AGENTS.md:', *[row['text'] for row in current]]
    else:
        instructions += ['Current root instructions (read again at session start):']
        instructions += (['Unavailable: '+current_error] if current_error else
                         [row['text'] for row in current] or ['No root AGENTS.md found.'])
    if nested_enabled and session:
        instructions.append('Saved nested instruction observations:')
        for key in sorted(nested):
            row = nested[key]
            instructions.append(row['path'] + (' · absent when accessed' if row['text'] is None else '\n'+row['text']))
        if not nested:
            instructions.append('No subfolders have been observed yet.')
        else:
            instructions.append('Current nested instructions: ' + ('Changed or unavailable: '+nested_error+
                '. Restore the saved instructions to resume, or start a new conversation.' if nested_error else
                'Match the saved observations, including absent files.'))
    if not session:
        instructions.insert(0, 'Instruction policy: '+
                            (instruction_policy['mode'] if instruction_policy is not None else 'legacy')+
                            ' (stored defaults: '+admission_status(defaults)+'). '+
                            'Permissions and instruction adoption are separate choices.')
    elif 'project_admission' in config:
        instructions.insert(0, 'Instruction policy: '+config['project_admission']['mode']+
                            '. Nested discovery: '+str(nested_enabled)+'.')
    instructions.insert(0, 'Preview project: '+project+'\nPath: '+str(Path(project)/'AGENTS.md')+
                        '\nSHA-256: '+(current_preview['root_sha256'] or 'absent')
                        if current_preview is not None else 'Root preview unavailable; ignoring instructions is still allowed.')
    return {'project': project, 'revision': revision, 'defaults': defaults,
            'show_plan_default': show_plan_default(directory), 'admission_preview': current_preview,
            'effective_text': '\n'.join(effective), 'instructions_text': '\n\n'.join(instructions)}
