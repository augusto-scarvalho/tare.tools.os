"""Offline decisions through the hosted wire adapter, demand cache and planner policy."""
from copy import deepcopy
import json

import pytest

from compute_plane import jev_choice_worker
from relay import conversation_tasks as tasks, delivery_triage as triage, execution_scope, turn_engine
from test_conversation_tasks import host, intake, user_reply  # noqa: F401


GOAL = 'Corrija apenas a grafia de “aplicatvio” em docs/guia.md.'


@pytest.fixture
def judged(host, monkeypatch):
    tools, _, root, _ = host
    tools.state['instruction'] = GOAL
    (root/'docs').mkdir()
    (root/'docs/guia.md').write_text('aplicatvio')
    monkeypatch.setenv('TARE_JEV_SHADOW', 'on')
    monkeypatch.setattr(turn_engine, 'jev_key', lambda: 'offline')
    monkeypatch.setattr('relay.environment.decides', lambda name: execution_scope.current().judge(name))
    monkeypatch.setattr(turn_engine, 'local_judge', lambda: None)
    response = {'model': tasks.INTENT_JEV_MODEL, 'usage': {'input_tokens': 540},
                'answers': {'q': {'type': 'choice', 'probabilities': {
                    k: float(k == 'deliver') for k in tasks.INTENT_OPTIONS}},
                    'localized': {'type': 'noul', 'noul': .97}, 'copy_only': {'type': 'noul', 'noul': .96}}}
    calls = []

    def post(payload, **kwargs):
        calls.append((payload, kwargs))
        return deepcopy(response)

    monkeypatch.setattr(jev_choice_worker, 'post', post)
    return response, calls


def selected(host):
    tools = host[0]
    return triage.compact_target(tasks.load(tools.root), tools.state['config']['repositories'])


def test_unavailable_hosted_assessment_never_retries(host, judged, monkeypatch):
    attempts = []

    def fail(payload, **kwargs):
        attempts.append(payload)
        raise ValueError('ASSESSMENT_RESOURCE_BUSY')

    monkeypatch.setattr(jev_choice_worker, 'post', fail)
    result = intake(host, objective=GOAL)
    assert result['task']['stage'] == 'DISCOVERY' and selected(host) is None
    assert result['task']['interpretation']['assessment']['unavailable'] == {'jev': 'ASSESSMENT_RESOURCE_BUSY'}
    assert len(attempts) == 1


def test_optional_questions_never_displace_the_choice_at_the_input_limit(judged):
    _, calls = judged
    request = {'state': '', 'question': 'Outcome?', 'options': tasks.INTENT_OPTIONS}
    request['state'] = 'x' * (8150 - len(json.dumps(request).encode()))
    result = turn_engine.judges(request, local=False, model=tasks.INTENT_JEV_MODEL, nouls=triage.COPY_QUESTIONS)
    assert result['jev']['choice'] == 'deliver' and 'scores' not in result['jev']
    assert len(calls) == 1 and list(calls[0][0]['questions']) == ['q']
    assert calls[0][0]['state'] == request['state']


def test_one_state_one_call_cached_per_input(host, judged):
    _, calls = judged
    task = intake(host, objective=GOAL)['task']
    assert selected(host) == 'docs/guia.md'
    assert task['interpretation']['assessment']['input_tokens'] == 540
    assert len(calls) == 1
    payload, options = calls[0]
    assert payload['model'] == 'jev-1.14.0' and options['timeout'] == 2
    assert json.loads(payload['state']) == dict(original_user_request=GOAL, recorded_goal=None,
                                                 pending_question=None, recent_user_messages=[])
    assert payload['questions']['q'] == dict(type='choice', instructions=tasks.INTENT_QUESTION,
                                             criteria=tasks.INTENT_OPTIONS)
    assert set(payload['questions']) == {'q', 'localized', 'copy_only'}
    intake(host, relation='continue')
    assert len(calls) == 1 and selected(host) is None
    user_reply(host, 'Agora atualize docs/guia.md e o instalador.')
    revised = intake(host, relation='revise', objective='Update docs/guia.md and installer')['task']
    assert len(calls) == 2 and list(calls[-1][0]['questions']) == ['q']
    assert 'scores' not in revised['interpretation']['assessment'] and selected(host) is None


@pytest.mark.parametrize('bad', [None, {}, {'type': 'choice', 'noul': .99},
                                *[{'type': 'noul', 'noul': n} for n in (True, '1', -1, 2, float('nan'))]])
def test_partial_readout_cannot_erase_a_read_only_intent(host, judged, bad):
    response, calls = judged
    response['answers']['q']['probabilities'].update(plan=1, deliver=0)
    if bad is None:
        del response['answers']['localized']
    else:
        response['answers']['localized'] = bad
    for _ in range(2):
        result = intake(host, objective=GOAL)
        assert result['status'] == 'NEEDS_CLARIFICATION'
        assert result['assessment']['choice'] == 'plan' and 'scores' not in result['assessment']
    assert len(calls) == 1 and tasks.current(tasks.load(host[0].root)) is None


@pytest.mark.parametrize('case', ['low', 'broad', 'substantive', 'missing', 'malformed', 'changed_model',
                                  'missing_file', 'long_file', 'other_project', 'criteria', 'other_goal'])
def test_uncertain_scope_keeps_standard_planning_without_a_question(host, judged, case):
    response, calls = judged
    tools, _, root, _ = host
    path = root/'docs/guia.md'
    if case == 'low':
        response['answers']['q']['probabilities'].update(deliver=.55, plan=.45)
    elif case == 'broad':
        response['answers']['localized']['noul'] = .35
    elif case == 'substantive':
        response['answers']['copy_only']['noul'] = .5
    elif case == 'missing':
        del response['answers']['copy_only']
    elif case == 'malformed':
        response['answers']['copy_only']['noul'] = True
    elif case == 'changed_model':
        response['model'] = 'jev-1.13.0'
    elif case == 'missing_file':
        path.unlink()
    elif case == 'long_file':
        path.write_bytes(b'a' * 32769)
    elif case == 'other_project':
        tools.state['config']['repositories']['second'] = str(root)
    result = intake(host, objective='Fix other.md' if case == 'other_goal' else GOAL,
                    criteria=['Change run.py'] if case == 'criteria' else [GOAL])
    assert result['task']['stage'] == 'DISCOVERY' and selected(host) is None
    assert len(calls) == 1


@pytest.mark.parametrize('goal', ['Revise the text.', 'Fix bug.js.', 'Fix a.py and a_test.py.', 'Edit README.md and main.ts.',
                                  'Move notes.md to next.md.', 'Read ../README.md.', 'Read docs/../README.md.',
                                  r'Fix README.md and src\main.py.', 'Edit README.md and ../other.md.',
                                  'Summarize https://example.org/README.md.', 'A' * 513 + ' README.md'])
def test_no_extra_questions_for_ineligible_input(host, judged, goal):
    host[0].state['instruction'] = goal
    intake(host, objective=goal)
    assert list(judged[1][0][0]['questions']) == ['q'] and selected(host) is None


@pytest.mark.parametrize('goal, probabilities, short', [
    ('Fix last_char in helpers.py. For "apple" it must return "e" instead of "a".', (.95, .98, .88, .12), True),
    ('Corrija initials em helpers.py para "Ada Lovelace" resultar em "AL".', (.90, .98, .96, .14), True),
    ('Fix a bug in helpers.py.', (.92, .03, .2, .09), False),
    ('Fix helpers.py so "tea" returns 200 and saves a new order.', (.91, .98, .06, .15), False),
    ('Change helpers.py to give guests admin access.', (.92, .97, .16, .35), False),
    ('Change the public interface of helpers.py to return "AL" for "Ada".', (.95, .98, .9, .97), False),
    ('Corrija o cálculo em helpers.py. Para 100 deve devolver 90.', (.91, .98, .16, .11), False),
    ('Build a dashboard in helpers.py with a database and monthly totals.', (.06, .03, .09, .46), False),
    ('Make a game in helpers.py. For "start" show level 1.', (.05, .74, .32, .28), False),
    ('Refactor helpers.py so "Ada" returns "A".', (.98, .98, .98, .5), False),
])
def test_single_python_file_is_not_sufficient_for_compact_planning(host, judged, goal, probabilities, short):
    response, calls = judged
    host[0].state['instruction'] = goal
    (host[2]/'helpers.py').write_text('def last_char(text): return text[0]')
    keys = ('localized', 'example', 'text_only', 'interface_change')
    response['answers'].update({k: {'type': 'noul', 'noul': p} for k, p in zip(keys, probabilities)})
    result = intake(host, objective=goal, criteria=[goal])
    assert result['task']['stage'] == 'DISCOVERY'
    assert selected(host) == ('helpers.py' if short else None)
    assert len(calls) == 1 and set(calls[0][0]['questions']) == {'q', *keys}
    assert json.loads(calls[0][0]['state'])['original_user_request'] == goal
    assert 'text[0]' not in calls[0][0]['state']


@pytest.mark.parametrize('sandbox', [True, False])
def test_string_brief_gives_a_valid_example_only_with_sandbox(monkeypatch, sandbox):
    from relay import command_protection
    monkeypatch.setattr(command_protection, 'sandbox_available', lambda: sandbox)
    mission = {'available_verifiers': {'unit': 'Existing check'}, 'criteria': ['Preserve case']}
    brief = triage.compact_brief('helpers.py', mission)
    assert json.loads(brief.splitlines()[-1]) == mission
    if sandbox:
        example, _ = json.JSONDecoder().raw_decode(brief.split('e.g. ', 1)[1])
        assert json.loads(example[0]['args_json']) == ['abc']
        assert json.loads(example[0]['expected_json']) == 'a'
    else:
        assert 'Omit python_examples' in brief and 'args_json' not in brief


def test_python_example_never_converts_plan_only_to_delivery(host, judged):
    response, calls = judged
    response['answers']['q']['probabilities'].update(plan=.92, deliver=.08)
    response['answers'].update({k: {'type': 'noul', 'noul': .1 if k == 'interface_change' else .98}
                                for k in triage.PYTHON_QUESTIONS})
    goal = 'Só planeje a correção de strip em util.py para devolver "a" quando a entrada for " a ".'
    host[0].state['instruction'] = goal
    assert intake(host, objective=goal)['status'] == 'NEEDS_CLARIFICATION'
    assert len(calls) == 1 and selected(host) is None


@pytest.mark.parametrize('mode', ['disabled', 'off', 'no_key', 'local'])
def test_no_hosted_fallback_or_second_local_pass(host, judged, mode, monkeypatch):
    from compute_plane import ninfer_litjev
    local = []
    monkeypatch.setattr(ninfer_litjev, 'assess', lambda request, **kw: local.append(request) or {})
    if mode == 'local':
        monkeypatch.setattr(turn_engine, 'local_judge', lambda: 'http://fixture.invalid')
    if mode == 'no_key':
        monkeypatch.setattr(turn_engine, 'jev_key', lambda: '')
    if mode == 'off':
        monkeypatch.setenv('TARE_JEV_SHADOW', 'off')
    with execution_scope.activated(execution_scope.Scope(only='local' if mode == 'local' else '',
                                                        disable_judge=mode == 'disabled')):
        task = intake(host, objective=GOAL)['task']
    assert task['stage'] == 'DISCOVERY' and selected(host) is None
    assert not judged[1] and len(local) == int(mode == 'local')
