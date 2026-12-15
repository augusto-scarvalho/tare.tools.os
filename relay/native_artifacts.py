"""Optional role handoffs: structured claims, observed sources, no admission authority."""
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Literal, get_origin

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from pydantic_core import PydanticCustomError
from compute_plane.native_journal import io_path, regular, save_json
from compute_plane.native_models import encode, object_json
from .model_choices import EFFORTS
from .model_signals import TYPES


class Record(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')


class Source(Record):
    repository: str = Field(min_length=1)
    path: str = Field(min_length=1)
    sha256: str = Field(pattern=r'^[a-f0-9]{64}$')


class CheckProposalEntry(Record):
    name: str = Field(min_length=1, max_length=64)
    remove: bool | None = None
    mode: Literal['headless', 'manual', 'gui'] | None = None
    argv: list[str] | None = Field(default=None, max_length=32)
    timeout_seconds: int | None = Field(default=None, ge=5, le=3600)
    description: str | None = Field(default=None, max_length=240)
    paths: list[str] | None = Field(default=None, max_length=16)


class ProposeChecksPayload(Record):
    checks: list[CheckProposalEntry] = Field(max_length=16)
    replace: bool | None = None
    repository: str | None = Field(default=None, min_length=1, max_length=128)


class GoalDriftPayload(Record):
    expected: str = Field(min_length=1, max_length=1000)
    discovered: str = Field(min_length=1, max_length=1000)
    proposed_objective: str | None = Field(default=None, min_length=1, max_length=1000)
    options: list[str] | None = Field(default=None, min_length=1, max_length=6)


class OutOfScopeBlockerPayload(Record):
    symptom: str = Field(min_length=1, max_length=1000)
    paths: list[str] | None = Field(default=None, max_length=16)
    suggested_follow_up: str | None = Field(default=None, min_length=1, max_length=500)


class Signal(Record):
    kind: Literal['propose_checks', 'goal_drift', 'out_of_scope_blocker']
    summary: str = Field(min_length=1, max_length=300)
    reason: str = Field(min_length=1, max_length=1000)
    payload: ProposeChecksPayload | GoalDriftPayload | OutOfScopeBlockerPayload


class AuditorSignal(Record):
    kind: Literal['out_of_scope_blocker']
    summary: str = Field(min_length=1, max_length=300)
    reason: str = Field(min_length=1, max_length=1000)
    payload: OutOfScopeBlockerPayload

    @field_validator('kind', mode='before')
    @classmethod
    def _reject_disallowed_auditor_signal_kind(cls, value):
        if isinstance(value, str) and value in {'propose_checks', 'goal_drift'}:
            raise PydanticCustomError(
                'agent_signal_emitter_not_allowed',
                'agent_signal_emitter_not_allowed:auditor:{kind}',
                {'kind': value},
            )
        return value


class Proposal(Record):
    summary: str = Field(min_length=1)
    sources: list[Source]
    remaining: list[str]
    signals: list[Signal] = Field(default_factory=list, max_length=3, description=(
        'Optional structured advisory signals for the host/user (at most 3). '
        'Kinds: propose_checks (propose .tare/checks.json updates; never auditor), '
        'goal_drift (report mismatch between requested goal and repository facts), '
        'out_of_scope_blocker (report a pre-existing failure/flake outside task scope). '
        'Omit unless needed.'))


class Location(Record):
    repository: str = Field(min_length=1)
    path: str = Field(min_length=1)
    line: int = Field(ge=1)
    claim: str = Field(min_length=1)
    status: Literal['supported', 'hypothesis'] | None = Field(default=None, description=(
        'supported: the line you read shows the claim; hypothesis: the claim goes beyond what you read.'))


class Exploration(Proposal):
    locations: list[Location] = Field(default_factory=list, max_length=100, description=(
        'Each place that answers the question: its file, line and what is there. Lists of places go here, not in '
        'the summary. tare checks that each line exists and merges the locations of explorers working together.'))
    conclusion: Literal['answered', 'partial', 'inconclusive'] | None = Field(default=None, description=(
        'answered: the locations answer the question; partial: parts remain open; inconclusive: what you read '
        'does not settle it, which is not the same as finding nothing.'))


# Prose criteria hid a wrong reading from the tests and from the delivery auditor, which both follow the plan
# (2026-11-17: a sort key that ordered the overdue group by priority shipped green and accepted); a worked example
# states the same sentence as a case anyone, or a decision model, can check against the request. Every planner reads
# the rule for a critical task where it fills the plan (the `critical` field). A local planner gets it in its brief
# for every task (planning_tools; owner, 2026-11-17): it is the planner that got this wrong (the same wrong sort key in at
# least 4 of 17 plans for one request), and told only about critical tasks it gave examples to ordinary ones anyway and marked
# one critical for no reason.
WORKED_EXAMPLES = (
    'one worked example for each sentence of the request it implements, written as "Example: given <the concrete '
    'stored data or the command typed>, <command> gives <the exact expected result>". Choose the case a plausible '
    'wrong reading of that sentence would get wrong, and take the expected result from the sentence of the request, '
    'not from your design.')
CRITICAL_EXAMPLES = 'For a task you mark critical, add to its criteria ' + WORKED_EXAMPLES
EVERY_TASK_EXAMPLES = 'Add to the criteria of every task ' + WORKED_EXAMPLES


class GraphTask(Record):
    key: str = Field(pattern=r'^[a-z0-9][a-z0-9-]{0,47}$')
    title: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    cluster: str = Field(min_length=1)
    priority: Literal['P0', 'P1', 'P2', 'P3']
    criteria: list[str] = Field(min_length=1, max_length=64)
    target_paths: list[str] = Field(min_length=1, max_length=64)
    delete_paths: list[str] = Field(default_factory=list, max_length=64, description=(
        'Repository-relative files this task explicitly deletes (each must also be listed in target_paths). '
        'Omit when no file is deleted.'))
    depends_on: list[str] = Field(max_length=64)
    # Optional checks of the task (ways of working, D6): the session's verifiers by name and existing test files
    # (with pytest, file::test names one test).
    verifiers: list[str] = Field(default_factory=list, max_length=16)
    test_paths: list[str] = Field(default_factory=list, max_length=64)
    needs: Literal['cheap', 'middling', 'frontier'] | None = Field(default=None, description=(
        'The least capable class of model that can implement this task well, judged from what you read: '
        'cheap: a routine edit or small fix in one or two files, following patterns already in the code. '
        'middling: a moderate change across several files, an unfamiliar library or API, or logic that needs care. '
        'frontier: a complex refactor, a subtle bug, concurrency, security-sensitive or architecture work across '
        'many files. tare gives the task to the cheapest available model of that class or above; when unsure '
        'between two, say the higher.'))
    # The ids, and the few words that say what an id covers (`hint`), are the catalogue's (relay/task_types.json): a
    # new type needs no edit here.
    kind: Literal[tuple(t['id'] for t in TYPES)] | None = Field(default=None, description=(
        'The type of work this task is, when it is clearly one of: '
        + ', '.join(t['id'] + (f" ({t['hint']})" if t.get('hint') else '') for t in TYPES)
        + '. tare then judges each model by how it does at that type of work, where a public benchmark measures it, '
        'instead of by its general class. Leave it out when the task is none of these or mixes several.'))
    critical: bool | None = Field(default=None, description=(
        'true when a wrong result here would be costly, or hard to notice or undo: security-sensitive code, money, a '
        'data migration or deletion, a public interface others depend on, a result nobody will check. tare then gives '
        'the task to the best model for its type, whatever it costs. Leave it out for ordinary work: tare then uses '
        'the cheapest model that is good enough. ' + CRITICAL_EXAMPLES))
    # Without max: tare and the planner never choose it (owner, 2026-11-16: little is gained from it, and it is the
    # user's to choose, with an implementer pin at @max or by telling the coordinator).
    effort: Literal[EFFORTS[:-1]] | None = Field(default=None, description=(
        'How hard the implementer should think on this task: low, medium, high or xhigh. Leave it out: for a '
        'task that names its type of work tare then raises the model to high (xhigh when the task is critical), else '
        'it runs at the route\'s own effort. State it only when the task clearly needs more thought than that, or is '
        'mechanical and needs little.'))


class BrowserStep(Record):
    action: Literal['click', 'fill', 'select', 'press', 'reload', 'expect']
    text: str = Field(default='', max_length=120, description=(
        'Exact visible text for click or expect, field label for fill/select, key for press. Omit for reload.'))
    value: str = Field(default='', max_length=120, description='Synthetic input or option label for fill/select only.')

    @model_validator(mode='after')
    def check_step(self):
        if bool(self.text.strip()) != (self.action != 'reload') or (
                self.action not in ('fill', 'select') and self.value):
            raise ValueError('Give literal text for each browser action except reload. Only fill/select take value.')
        if self.action == 'press' and self.text not in ('Enter', 'Escape', 'Tab', 'Space', 'ArrowUp', 'ArrowDown',
                                                        'ArrowLeft', 'ArrowRight'):
            raise ValueError('Use Enter, Escape, Tab, Space or an arrow key.')
        return self


class PythonExample(Record):
    path: str = Field(min_length=1, max_length=180, description='Planned .py target containing a pure function.')
    function: str = Field(pattern=r'^[a-zA-Z][a-zA-Z0-9_]{0,63}$')
    args_json: str = Field(max_length=512, description='JSON array of positional inputs.')
    expected_json: str = Field(max_length=512, description='Expected return value encoded as JSON.')

    @model_validator(mode='after')
    def check_json(self):
        try:
            args = json.loads(self.args_json)
            json.dumps([args, json.loads(self.expected_json)], allow_nan=False)
        except (ValueError, RecursionError):
            raise ValueError('Use finite JSON inputs and expected output.') from None
        if not isinstance(args, list):
            raise ValueError('args_json must encode an array.')
        return self


class Plan(Proposal):
    steps: list[str] = Field(min_length=1)
    criteria: list[str] = Field(min_length=1)
    tasks: list[GraphTask] = Field(default_factory=list, max_length=32)
    browser_steps: list[BrowserStep] = Field(default_factory=list, max_length=8, description=(
        'Optional offline index.html journey for a conversation delivery. End with expect.'))
    python_examples: list[PythonExample] = Field(default_factory=list, max_length=3, description=(
        'Optional sandboxed examples for a conversation delivery. Use only for uncovered behavior.'))

    @model_validator(mode='after')
    def check_examples(self):
        if self.browser_steps and self.browser_steps[-1].action != 'expect':
            raise ValueError('End the browser journey with an observable expect step.')
        targets = {p for task in self.tasks for p in task.target_paths}
        if any(e.path not in targets or not e.path.endswith('.py') for e in self.python_examples):
            raise ValueError('Use a planned Python file for each example.')
        return self


class Finding(Record):
    claim: str = Field(min_length=1)
    sources: list[Source] = Field(min_length=1)
    paths: list[str] = Field(default_factory=list, max_length=16, description=(
        'Repository-relative files that must change to resolve this finding, including files outside the plan\'s '
        'target paths: tare then asks the planner to add them, and the user approves the new files.'))
    repeated: bool = Field(default=False, description=(
        'true only when unit.review_feedback already reported this same defect and this candidate still has it: '
        'tare then stops and asks the user instead of paying for another correction.'))


class Review(Proposal):
    verdict: Literal['ACCEPT', 'REVISE', 'INCONCLUSIVE']
    findings: list[Finding] = Field(description=(
        'Unresolved defects or evidence gaps only, never positive observations. '
        'ACCEPT requires findings=[] and remaining=[]. Put supporting observations in summary and sources.'))
    signals: list[AuditorSignal] = Field(default_factory=list, max_length=3, description=(
        'Optional structured advisory signals for the host/user (at most 3). '
        'Auditors may only emit out_of_scope_blocker (pre-existing failure/flake outside task scope). '
        'Omit unless needed.'))


MODELS = {'planner': Plan, 'implementer': Proposal, 'plan-auditor': Review,
          'auditor': Review, 'explorer': Exploration}
KINDS = {'planner': 'plan', 'implementer': 'implementation', 'plan-auditor': 'review',
         'auditor': 'review', 'explorer': 'exploration'}


def schema(role):
    return MODELS[role].model_json_schema()


def as_list(text):
    try:
        return json.loads(text)
    except ValueError:
        return None


def lists(role, value):
    """`value` with each list field sent as its JSON text read as the list: a local model did so, again after the
    correction (Qwen, 2026-11-18). Before anything reads the fields: "[]" as text is no empty list."""
    if not isinstance(value, dict):
        return value
    return {**value, **{key: listed for key, field in MODELS[role].model_fields.items()
                        if isinstance(value.get(key), str) and get_origin(field.annotation) is list
                        and isinstance(listed := as_list(value[key]), list)}}


def validate(role, value):
    value = lists(role, value)
    if len(encode(value).encode()) > 32768:
        raise ValueError('native_artifact_over_budget')
    result = MODELS[role].model_validate(value).model_dump()
    if 'signals' not in value:
        result.pop('signals')  # Preserve existing artifact bytes/digests when signals are unused.
    else:
        from .agent_signals import validate_artifact_signals
        result['signals'] = validate_artifact_signals(role, result['signals'])
    if role == 'planner':
        for name in ('browser_steps', 'python_examples'):
            if name not in value:
                result.pop(name)  # Keep earlier plan digests stable.
    if role == 'planner' and 'tasks' not in value:
        result.pop('tasks')  # Preserve existing handoff bytes when graph planning is unused.
    elif role == 'planner':
        for task, given in zip(result['tasks'], value['tasks']):
            for field in ('needs', 'kind', 'critical', 'effort', 'delete_paths'):
                if field not in given:
                    task.pop(field)  # Likewise for a task that states no need, type, criticality, effort or deletions: a plan saved before the field keeps its digest.
    if role == 'explorer':
        # Likewise for an explorer that lists no places, concludes nothing or marks no location.
        if 'locations' not in value:
            result.pop('locations')
        if 'conclusion' not in value:
            result.pop('conclusion')
        for location in result.get('locations', []):
            if location['status'] is None:
                location.pop('status')
    texts = [result['summary'], *result['remaining'], *result.get('steps', []), *result.get('criteria', [])]
    if any(not text.strip() for text in texts):
        raise ValueError('native_artifact_empty_text')
    findings = result.get('findings', [])
    for finding, given in zip(findings, value.get('findings', [])):
        for key in ('paths', 'repeated'):
            if key not in given:
                finding.pop(key)  # likewise for a review naming no files to change or repeated defect
    claims = [' '.join(f['claim'].casefold().split()) for f in findings]
    if any(not claim for claim in claims) or len(claims) != len(set(claims)):
        raise ValueError('native_artifact_duplicate_or_empty_finding')
    if result.get('verdict') == 'ACCEPT' and (findings or result['remaining']):
        raise ValueError('native_artifact_accept_with_open_findings')
    for path in [s['path'] for s in result['sources'] + [s for f in findings for s in f['sources']]
                 + result.get('locations', [])] + [p for f in findings for p in f.get('paths', [])]:
        if ('\\' in path or ':' in path or PurePosixPath(path).is_absolute()
                or '..' in PurePosixPath(path).parts or '.git' in PurePosixPath(path).parts):
            raise ValueError('native_artifact_relative_source_required')
    return result


NOT_ACCEPTED = ('tare read this review as not accepted: the auditor answered ACCEPT while listing open findings or '
                'remaining items. ')


def _planner_fields(value):
    """Normalize a live response only. The saved plan and all signals still undergo full validation."""
    if value.get('signals') is None:
        value.pop('signals', None)
    elif isinstance(value['signals'], dict):
        value['signals'] = [value['signals']]
    # A task key already names the task. Do not manufacture criteria, targets or verification.
    if isinstance(value.get('tasks'), list):
        value['tasks'] = [
            {**task, 'title': task['key'].replace('-', ' ')}
            if isinstance(task, dict) and 'title' not in task and isinstance(task.get('key'), str) else task
            for task in value['tasks']]


def validator(role, tools, roots, *, versioned_targets=False, same_family_audit=False):
    """same_family_audit: only the local-only conversation review of a same-family candidate sets it (config).
    There an ACCEPT that lists open items is read as not accepted (REVISE with findings, else INCONCLUSIVE), its
    items kept, instead of discarding the whole review; validate() and every other auditor keep refusing it."""
    def check(value):
        value = lists(role, value)
        if role == 'planner' and isinstance(value, dict):
            _planner_fields(value)
        if (same_family_audit and role == 'auditor' and isinstance(value, dict) and value.get('verdict') == 'ACCEPT'
                and (value.get('findings') or value.get('remaining'))):
            value['verdict'] = 'REVISE' if value.get('findings') else 'INCONCLUSIVE'
            if isinstance(value.get('summary'), str):
                value['summary'] = NOT_ACCEPTED + value['summary']
        reads = tools.observations()['reads']
        def observed(source):
            return reads.get(f"{source.get('repository')}:{source.get('path')}") if isinstance(source, dict) else None
        sources = value.get('sources') if isinstance(value, dict) else None
        if isinstance(sources, list):
            findings = value.get('findings') if isinstance(value.get('findings'), list) else []
            for source in sources + [s for f in findings if isinstance(f, dict) and isinstance(f.get('sources'), list)
                                     for s in f['sources']]:
                while isinstance(source, dict) and isinstance(source.get('path'), str) and source['path'].startswith('./'):
                    source['path'] = source['path'][2:]  # the tools record './x' as x
            if role == 'explorer' and isinstance(value.get('remaining'), list):
                # A leaf citing a file it only found by search reports a gap; that alone never discards its report.
                value['remaining'] = value['remaining'] + [f"Not read in this session: {s['path']}" for s in sources
                    if isinstance(s, dict) and isinstance(s.get('path'), str) and not observed(s)]
                value['sources'] = sources = [s for s in sources if observed(s)]
            for source in sources + [s for f in findings if isinstance(f, dict) and isinstance(f.get('sources'), list)
                                     for s in f['sources']]:
                if observed(source) and not re.fullmatch(r'[a-f0-9]{64}', str(source.get('sha256'))):
                    # A missing or miscopied digest comes from this session's own read; a different
                    # well-formed one still names another version and is refused below.
                    source['sha256'] = observed(source)
        if role == 'explorer' and isinstance(value, dict) and isinstance(value.get('locations'), list) and value['locations']:
            # An explorer listing places sometimes leaves out what tare can derive (one did: the whole delivery
            # was refused and its 17 judged candidates lost).
            value.setdefault('sources', [])
            value.setdefault('remaining', [])
            if not isinstance(value.get('summary'), str) or not value['summary'].strip():
                value['summary'] = f"{len(value['locations'])} locations listed."
        if role == 'explorer' and isinstance(value, dict) and isinstance(value.get('locations'), list):
            value['locations'], missing = existing(value['locations'], roots)
            if missing and isinstance(value.get('remaining'), list):
                value['remaining'] = value['remaining'] + [f'No such line: {where}' for where in missing]
        result = validate(role, value)
        if versioned_targets and role == 'planner' and result.get('tasks'):
            from .conversation_workspace import ignored_targets
            if len(roots) != 1:
                raise ValueError('Plan one project at a time; select the project before implementation.')
            paths = list(dict.fromkeys(path for task in result['tasks'] for path in task['target_paths']))
            # The host check runs over the entire unit. Reject impossible selections while
            # the planner can still use its one correction, never drop a requested verifier.
            from .conversation_tasks import BACKLOG_CHECK
            if not any(path.endswith('.json') for path in paths):
                invalid = [
                    {'loc': ('tasks', i, 'verifiers', j), 'type': PydanticCustomError(
                        'backlog_check_requires_json_target', 'Remove the inapplicable graph check.')}
                    for i, task in enumerate(result['tasks'])
                    for j, name in enumerate(task['verifiers']) if name == BACKLOG_CHECK]
                if invalid:
                    raise ValidationError.from_exception_data('ExecutablePlan', invalid)
            ignored = ignored_targets(next(iter(roots.values())), paths)
            if ignored:
                raise ValidationError.from_exception_data('ExecutablePlan', [
                    {'loc': ('tasks',i,'target_paths',j), 'type': PydanticCustomError(
                        'native_artifact_ignored_target','Choose a versioned target path; Git ignores this output.')}
                    for i,task in enumerate(result['tasks']) for j,path in enumerate(task['target_paths']) if path in ignored])
        citations=[(('sources',i),s) for i,s in enumerate(result['sources'])]
        citations += [(('findings',i,'sources',j),s) for i,f in enumerate(result.get('findings',[]))
                      for j,s in enumerate(f['sources'])]
        for location,source in citations:
            repo, path, digest = source['repository'], source['path'], source['sha256']
            if repo not in roots or reads.get(repo+':'+path) != digest:
                raise ValidationError.from_exception_data('ArtifactEvidence',[{'loc':location,
                    'type':PydanticCustomError('native_artifact_source_not_observed',
                        'Cite only a reference actually read in this session, using its observed hash.')}])
            file = regular(io_path(Path(roots[repo])/path))
            if not file.is_file() or file.stat().st_size > 2*1024*1024 or hashlib.sha256(file.read_bytes()).hexdigest() != digest:
                raise ValueError('native_artifact_source_changed')
        return result
    return check


def existing(locations, roots):
    """The locations whose file and line exist (a path written './x' is x), and 'path:line' of the others. A
    location may come from a search without a read; that its line exists is what tare can check."""
    kept, missing, lines = [], [], {}
    for location in locations:
        if not isinstance(location, dict) or not isinstance(location.get('path'), str):
            kept.append(location)  # malformed: left for validation to refuse
            continue
        while location['path'].startswith('./'):
            location['path'] = location['path'][2:]
        key = (location.get('repository'), location['path'])
        if key not in lines:
            try:
                file = regular(io_path(Path(roots[key[0]])/key[1]))
                lines[key] = file.read_bytes().count(b'\n') + 1 if file.is_file() and file.stat().st_size <= 2*1024*1024 else 0
            except (KeyError, ValueError, OSError):
                lines[key] = 0
        if type(location.get('line')) is int and 1 <= location['line'] <= lines[key]:
            kept.append(location)
        else:
            missing.append(f"{location['path']}:{location.get('line')}")
    return kept, missing


def read_input(path):
    file = regular(io_path(path))
    with file.open('rb') as stream:
        raw = stream.read(65537)
    if len(raw) > 65536:
        raise ValueError('native_input_artifact_over_budget')
    value = object_json(raw)
    if (set(value) != {'schema', 'role', 'kind', 'authority', 'session_id', 'call_id', 'profile_digest', 'payload'}
            or value['schema'] != 'tare.tools/native-artifact/1' or value['authority'] != 'NONE'
            or value['role'] not in MODELS or value['kind'] != KINDS[value['role']]):
        raise ValueError('native_input_artifact_contract')
    validate(value['role'], value['payload'])
    if (any(not isinstance(value[k], str) or not value[k].strip() for k in ('session_id', 'call_id'))
            or not isinstance(value['profile_digest'], str) or len(value['profile_digest']) != 64
            or any(c not in '0123456789abcdef' for c in value['profile_digest'])):
        raise ValueError('native_input_artifact_identity')
    return {'sha256': hashlib.sha256(raw).hexdigest(), 'artifact': value,
            'source_verification': 'UNVERIFIED_IN_THIS_SESSION', 'authority': 'NONE'}


def save_output(root, role, session_id, profile_digest, journal):
    event = next(r.event() for r in reversed(journal.snapshot().records) if r.event()['kind'] == 'model_returned')
    payload = object_json(event['reply']['metadata_json'])['delivery_payload']
    value = {'schema': 'tare.tools/native-artifact/1', 'role': role, 'kind': KINDS[role],
        'authority': 'NONE', 'session_id': session_id, 'call_id': event['call_id'],
        'profile_digest': profile_digest, 'payload': validate(role, payload)}
    directory = regular(root/'artifacts'); regular(io_path(directory)).mkdir(exist_ok=True)
    file = regular(directory/(hashlib.sha256(event['call_id'].encode()).hexdigest()+'.json'))
    save_json(io_path(file), value)
    save_json(io_path(root/'artifact.json'), value)
    return str(file)
