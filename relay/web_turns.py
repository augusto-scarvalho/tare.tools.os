"""Run console conversations independently of browser connections."""
import asyncio
import base64
from contextlib import ExitStack
from dataclasses import asdict
import json
from pathlib import Path
import re
import threading
from uuid import uuid4

from compute_plane.native_journal import custody_lock, regular
from . import (command_permission, console_demand, console_recovery, conversation_permissions, model_choices,
               native_activity, project_graph, project_permissions, relay_mesh)
from .console_backend import Backend, Selection, command, saved_selection
from .console_output import observe_process
from .native_agent import read_json, session_root
from .native_display import conversation_result
from .native_installation import storage_root


def identifier(value):
    if not isinstance(value, str) or not re.fullmatch('[a-f0-9]{32}', value):
        raise ValueError('Invalid conversation or request ID.')
    return value


def conversation(root, identity):
    value = console_demand.read(identifier(identity), root, relay_mesh.RELAY_ROOT)
    snapshot = value['snapshot']
    if snapshot.get('interface_mode') != 'assistant':
        raise ValueError('Open this workflow in the terminal.')
    return value


def session_path(snapshot):
    path = Path(snapshot['assistant_session'])
    expected = session_root()/identifier(path.name)
    if path != expected or regular(path).resolve() != expected:
        raise ValueError('Session outside console storage.')
    return path


def messages(history):
    rows = []
    for row in history:
        if isinstance(row, str):
            mine = row.startswith('You: ')
            rows.append({'kind': 'user' if mine else 'assistant', 'text': row[5:] if mine else row})
        elif row.get('kind') == 'execution-result':
            rows.append({'kind': 'assistant', 'text': row.get('body'), 'notice': row.get('notice')})
        elif row.get('kind') == 'tool-activity':
            item = native_activity.restored(row)
            rows.append({k: item.get(k) for k in ('kind', 'operation', 'state', 'target')})
    return rows


def new_selection(root, model, effort):
    from .folder_access import store_path
    directory = storage_root()/'console'
    defaults, _ = project_permissions.read_defaults(directory, root, relay_mesh.RELAY_ROOT)
    role, _, paths = project_permissions.profile_values(defaults)
    graph, _ = project_graph.read_defaults(directory, root, relay_mesh.RELAY_ROOT)
    selection = Selection(root=str(root), role=role, write_paths=paths, graph_path=graph,
                          command_protection=defaults.get('command_protection', {}),
                          folder_grants=str(store_path(directory, root, relay_mesh.RELAY_ROOT)),
                          attachments_enabled=True, unlimited=False)
    if defaults.get('project_admission'):
        selection.project_admission = defaults['project_admission']
    if model:
        choices = model_choices.inventory(role='coordinator')
        for item in choices:
            if any(route['id'] == model for route in item['routes']):
                chosen = dict(key=item['key'], connection=model, reasoning=effort)
                selection.profile = model_choices.materialize(choices, chosen, directory)
                break
        else:
            raise ValueError('Unknown model connection.')
    elif effort != 'default':
        raise ValueError('Choose a model before changing reasoning.')
    return selection


def upload(root, files):
    from compute_plane.native_attachments import AttachmentError
    from .console_attachments import draft_store
    from .native_attachments import records
    if not isinstance(files, list) or len(files) > 8:
        raise ValueError('Select up to eight attachments.')
    store = draft_store(root)
    pending = []
    total = 0
    for item in files:
        name = item['name']
        if not re.fullmatch(r'[\w .()-]{1,128}', name) or name in ('.', '..'):
            raise ValueError('Use a simple file name without directories.')
        data = base64.b64decode(item['data'], validate=True)
        total += len(data)
        if total > 8 * 1024 * 1024:
            raise ValueError('Select attachments totaling at most 8 MiB.')
        pending.append((name, data))
    refs = []
    for name, data in pending:
        try:
            refs.append(store.put_bytes(name, data))
        except AttachmentError as exc:
            reason = {
                'ATTACHMENT_IMAGE_DIMENSIONS_EXCEEDED': 'Resize the image to at most 16 million pixels.',
                'ATTACHMENT_ANIMATED_IMAGE_UNSUPPORTED': 'Attach a still frame from this animation.',
                'ATTACHMENT_INVALID_IMAGE': 'The image could not be decoded. Export a new copy.',
                'ATTACHMENT_DOCUMENT_FORMAT_UNSUPPORTED': 'Export the document as text, CSV or a screenshot.',
            }.get(exc.code, 'Attach UTF-8 text or a still PNG, JPEG, WebP or GIF.')
            raise ValueError(f'{name} could not be attached. {reason}') from None
    return records(tuple(refs)), str(store.root)


def continuity(value):
    """Project the outstanding turn from local receipts. Never dispatch or checkpoint on read."""
    pending = console_recovery.pending(value)
    if pending is None:
        return None, None
    _, event = pending
    snapshot = value['snapshot']
    if (event['kind'] != 'execution_requested' or event['selection']['mode'] != 'session'
            or not snapshot.get('assistant_session')
            or event['selection'].get('session') != snapshot['assistant_session']):
        return 'UNKNOWN', None
    try:
        session_path(snapshot)
        observation = console_recovery.observe(value, web=True)
        reply = console_recovery.assistant_reply(snapshot, observation)
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return 'UNKNOWN', None
    if not reply:
        return ('BUSY' if observation['state'] == 'BUSY' else 'UNKNOWN'), None
    snapshot['assistant_history'] = native_activity.retained_history([*snapshot['assistant_history'], reply])
    snapshot['last_result'] = console_demand.result_summary(observation['result'])
    return 'RECOVERED', dict(observation, result=snapshot['last_result'])


def terminal_draft(snapshot):
    selected = snapshot['selection']
    return bool(snapshot.get('message_draft') or selected.get('prompt', '').strip()
                or any(selected.get(k) for k in ('context_paths', 'attachments', 'folder_note')))


def resume_selection(snapshot, root):
    session = session_path(snapshot)
    with custody_lock(session):
        state = read_json(regular(session/'native-agent.json'), 1024*1024)
    config = state['config']
    if {Path(p).resolve() for p in config['repositories'].values()} != {root} or config.get('terminal'):
        raise ValueError('Use the terminal for multi-project sessions or unrestricted terminals.')
    selected = saved_selection(snapshot['selection'])
    selected.mode, selected.session = 'session', str(session)
    return selected


def review(root, identity):
    from .turn_engine import turn_changes, turn_checks, patch_of, verification_of
    value = conversation(root, identity)
    session = session_path(value['snapshot'])
    invocation = next((e['detail']['invocation_id'] for e in reversed(value['events'])
                       if (e.get('detail') or {}).get('invocation_id')), None)
    if not invocation:
        raise ValueError('No turn receipt yet.')
    runs = [(session, {'invocation_id': identifier(invocation)})]
    files, checks = turn_changes(runs, root), turn_checks(runs, root)
    return {'patch': patch_of(files)[:262144], 'checks': verification_of(checks)[:65536] if checks else ''}


class Turn:
    def __init__(self, root, value, request, invocation, checkpoint):
        self.root, self.value, self.request = root, value, request
        self.invocation, self.checkpoint = invocation, checkpoint
        self.session = session_path(value['snapshot'])
        self.history = list(value['snapshot']['assistant_history'])
        self.backend = Backend()
        self.approvals = self.preview = ''
        self.call = None
        self.answered = set()
        self.cancel = threading.Event()

    def question(self):
        request = command_permission.pending(self.approvals) or conversation_permissions.pending(self.session)
        if not request or request['id'] in self.answered or Path(request['project']).resolve() != self.root:
            return None
        result = {key: request[key] for key in (
            'id', 'kind', 'objective', 'paths', 'tests', 'checks', 'argv', 'cwd', 'scope', 'sandbox',
            'gui_check', 'deletions', 'audit', 'baseline', 'stall', 'workflow_proposal', 'checks_proposal',
            'split_summary') if key in request}
        if 'artifact' in request:
            result['plan'] = conversation_permissions.plan_text(self.session, request)
        result['can_allow'] = (request.get('scope') != 'turn' and request.get('kind') in
                               (None, 'command', 'deletions', 'audit', 'baseline', 'stall', 'checks', 'workflow_run'))
        return result

    def answer(self, request_id, choice):
        question = self.question()
        if (not question or question['id'] != request_id or choice not in ('once', 'deny')
                or (choice == 'once' and not question['can_allow'])):
            raise ValueError('Permission expired or unavailable.')
        if question.get('kind') == 'command':
            command_permission.answer(self.approvals, request_id, choice)
        else:
            conversation_permissions.answer(self.session, request_id, choice, project=self.root,
                directory=storage_root()/'console', control_root=relay_mesh.RELAY_ROOT)
        self.answered.add(request_id)

    def event(self, event):
        if event['channel'] == 'text' and event.get('purpose') != 'summary':
            if self.call != event.get('call_id'):
                self.preview = ''
            self.call = event.get('call_id')
            self.preview = (self.preview + event['text'])[-16000:]
        elif event['channel'] == 'narration':
            self.preview = ''
            self.history = native_activity.retained_history([*self.history, event['text']])
        elif event['channel'] == 'activity':
            row = native_activity.activity_view(event['activity'])
            key = native_activity.activity_key(row)
            old = [item for item in self.history if not (isinstance(item, dict)
                   and item.get('kind') == 'tool-activity' and native_activity.activity_key(item) == key)]
            self.history = native_activity.retained_history([*old, row])

    async def execute(self, args):
        from .execution_scope import for_coordinator
        policy = self.value['snapshot']['selection']['execution_policy']
        with for_coordinator(policy.get('coordinator', '')):
            process = await self.backend.launch(args, self.root)
        self.approvals = getattr(process, 'action_approval_root', '')
        drain = asyncio.create_task(observe_process(process, self.event, lambda text: None))
        try:
            while not drain.done() and not self.cancel.is_set():
                await asyncio.wait({drain}, timeout=.25)
            if not drain.done():
                self.backend.cancel(process)
                if not (await asyncio.wait({drain}, timeout=8))[0]:
                    self.backend.force_kill(process)
            stdout, _ = await drain
            result = json.loads(stdout)
            for row in result.get('tool_activity', {}).get('items', []):
                self.event({'channel': 'activity', 'activity': row})
            return result, conversation_result(result, exit_code=process.returncode)
        finally:
            if process.returncode is None:
                self.backend.force_kill(process)
                await process.wait()

    def finish(self, args):
        try:
            result, reply = asyncio.run(self.execute(args))
        except Exception:
            result = {'status': 'UNOBSERVED', 'invocation_id': self.invocation}
            reply = 'No final receipt. Check the saved session in the terminal before retrying.'
        finally:
            self.backend.close()
        snapshot = self.value['snapshot']
        if not (self.session/'native-agent.json').is_file():
            snapshot['assistant_session'] = snapshot['selection']['session'] = ''
        snapshot['assistant_history'] = native_activity.retained_history([*self.history, reply])
        snapshot['last_result'] = console_demand.result_summary(result)
        self.checkpoint(self.value['revision'], 'execution_observed' if result['status'] != 'UNOBSERVED'
                        else 'execution_unobserved', snapshot, snapshot['last_result'])


class Conversations:
    def __init__(self, projects, workspaces=()):
        from .web_projects import Projects
        self.picker = Projects(projects, workspaces)
        self.active = {}
        self.completed = {}
        self.lock = threading.RLock()

    def root(self, project):
        return self.picker.root(project)

    def catalog(self):
        routes = [{'id': r['id'], 'label': item['label']+' · '+r['label'], 'efforts': r['efforts']}
                  for item in model_choices.inventory(role='coordinator') for r in item['routes']]
        return dict(self.picker.index(), models=routes)

    def listing(self, root):
        rows, errors = console_demand.inventory(root, relay_mesh.RELAY_ROOT, assistant_only=True)
        return {'rows': rows, 'unavailable': len(errors)}

    def view(self, root, identity):
        from . import chat_protection
        value = conversation(root, identity)
        state = None
        if console_recovery.pending(value):
            try:
                state = 'BUSY' if console_demand.has_writer(identity) else continuity(value)[0]
            except (ValueError, OSError):
                state = 'UNKNOWN'
        snap = value['snapshot']
        moved = console_demand.moved(value) if state is None else None
        policy = chat_protection.owner(identity)
        return {'revision': value['revision'], 'messages': messages(snap['assistant_history']),
                'protection': chat_protection.public(policy) if policy else None,
                'moved': {k: moved[k] for k in ('to', 'target', 'transfer')} if moved else None,
                'session': bool(snap.get('assistant_session')), 'status': (snap.get('last_result') or {}).get('status'),
                'continuity': state, 'pending': state in ('BUSY', 'UNKNOWN'),
                'terminalDraft': terminal_draft(snap)}

    def live(self, root):
        with self.lock:
            turn = self.active.get(root)
            if not turn:
                return {'completed': self.completed.get(root)}
            return {'id': turn.value['id'], 'invocation': turn.invocation, 'question': turn.question(),
                    'messages': messages(turn.history), 'preview': turn.preview}

    def control(self, root, data):
        with self.lock:
            turn = self.active.get(root)
            if not turn or turn.invocation != data['invocation'] or turn.value['id'] != data['id']:
                raise ValueError('This turn ended.')
            if data['action'] == 'stop':
                turn.cancel.set()
            else:
                turn.answer(data['question'], data['choice'])
            return {}

    def start(self, root, data):
        request = identifier(data['request'])
        identity = identifier(data.get('id') or request)
        revision = data['revision']
        if type(revision) is not int or revision < 0 or (revision == 0 and identity != request):
            raise ValueError('Invalid revision.')
        prompt = data['prompt'].strip()
        files = data.get('files', [])
        if len(prompt) > 12000 or '\x00' in prompt or prompt.startswith('/'):
            raise ValueError('Use plain text up to 12,000 characters. Run slash commands in the terminal.')
        # Local decoding may take seconds. Keep stop and other projects responsive.
        pending = upload(root, files) if files and prompt else None
        with self.lock, ExitStack() as lease:
            value = conversation(root, identity) if console_demand.path(identity).exists() else None
            if value and any((e.get('detail') or {}).get('web_request') == request for e in value['events']):
                return {'id': identity}
            console_demand.require_local(value)
            if root in self.active or (value['revision'] if value else 0) != revision:
                raise ValueError('Project busy or conversation changed. Refresh before sending.')
            checkpoint = lease.enter_context(console_demand.writer(identity, root, relay_mesh.RELAY_ROOT))
            state, recovery = continuity(value) if value else (None, None)
            if state in ('BUSY', 'UNKNOWN'):
                raise ValueError('Unfinished turn. Check again before continuing.')
            snapshot = value['snapshot'] if value else dict(
                interface_mode='assistant', assistant_history=[], entry_history=[], entry_questions=[],
                entry_proposal=None, entry_selection=None, message_draft='', order_draft={})
            resume = bool(snapshot.get('assistant_session'))
            if value and terminal_draft(snapshot):
                raise ValueError('Finish the saved draft in the terminal first.')
            if resume:
                selection = resume_selection(snapshot, root)
            else:
                selection = new_selection(root, data.get('model'), data.get('effort', 'default'))
            if not prompt and (not resume or files or data.get('action') != 'resume'):
                raise ValueError('Write a message first.')
            if pending:
                selection.attachments, selection.attachment_root = pending
                selection.attachment_project = selection.root
            from .web_files import references
            selection.context_paths = references(root, data.get('context', []))
            if not prompt and selection.context_paths:
                raise ValueError('Write a message for these files.')
            selection.context_root = str(root) if selection.context_paths else ''
            selection.prompt = prompt
            args = command(selection, resume, assistant=True, chat=value)
            if recovery:
                # Recheck under the same demand lease as the new request. A stale tab
                # or an invalid follow-up cannot consume another console's result.
                saved = checkpoint(revision, 'session_reconciled', snapshot, recovery)
                revision = saved['revision']
            invocation = uuid4().hex
            args[1:1] = ['--invocation-id', invocation]
            if not prompt:
                args.append('--resume-interrupted-model')
            else:
                names = ', '.join(item['name'] for item in selection.attachments)
                user = 'You: '+prompt
                if selection.context_paths:
                    user += '\nContext: '+', '.join(selection.context_paths)
                if names:
                    user += '\nAttachments: '+names
                snapshot['assistant_history'] = native_activity.retained_history([*snapshot['assistant_history'], user])
            snapshot.update(assistant_session=selection.session, last_result=None,
                            selection=dict(asdict(selection), prompt='', context_paths=[], context_root='',
                                           attachments=[], attachment_root='',
                                           attachment_project='', reattest=False))
            value = checkpoint(revision, 'execution_requested', snapshot, dict(
                web_request=request, operator=prompt, invocation_id=invocation, resume=resume,
                attachments=selection.attachments, context_paths=selection.context_paths))
            turn = self.active[root] = Turn(root, value, request, invocation, checkpoint)
            thread = threading.Thread(target=self.run, args=(turn, args, lease.pop_all()), daemon=False)
            thread.start()
            return {'id': identity}

    def run(self, turn, args, lease):
        try:
            with lease:
                turn.finish(args)
        finally:
            with self.lock:
                self.completed[turn.root] = turn.invocation
                del self.active[turn.root]
