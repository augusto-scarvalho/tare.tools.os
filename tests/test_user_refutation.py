"""Tests for relay/user_refutation.py (strictly local, display-only user refutation indicator)."""
import hashlib
import json
from pathlib import Path

from relay import console_models, model_choices, turn_engine, user_refutation


def _write_json(path: Path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def _write_journal(session_dir: Path, events: list[dict]):
    session_dir.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({'event': ev}, ensure_ascii=False) for ev in events]
    (session_dir / 'journal.jsonl').write_text('\n'.join(lines) + '\n', encoding='utf-8')


def _exchange_events(pairs: list[tuple[str, str]]) -> list[dict]:
    events = []
    for idx, (user_text, assistant_text) in enumerate(pairs, start=1):
        events.append({'kind': 'session_started' if idx == 1 else 'user_message',
                       **({'instruction': user_text} if idx == 1 else {'text': user_text})})
        events.append({'kind': 'terminal', 'status': 'PROPOSED', 'output': assistant_text})
    return events


def _demand_events(effect_id: str, relation: str, *, applied, route: str, receipt: str = 'u1/receipt.json',
                   task_id: str = 'task-1') -> list[dict]:
    return [
        {'kind': 'effect_requested', 'effect_id': effect_id,
         'tool_call': {'name': 'demand', 'arguments_json': json.dumps({'intent': 'deliver', 'relation': relation})}},
        {'kind': 'effect_returned', 'result': {
            'effect_id': effect_id, 'status': 'succeeded',
            'output_json': json.dumps({'task': {
                'id': task_id,
                'prior_delivery': {'applied': applied, 'route': route, 'receipt': receipt},
            }}),
        }},
    ]


def test_source1_counts_applied_delivery_corrections_only_and_deduplicates_receipts(tmp_path):
    s1 = tmp_path / 'agent-sessions' / 'sess-1'
    _write_json(s1 / 'native-agent.json', {'deployment': {'id': 'fleet-qwen38-gsq',
                                                          'native_model_choice': {'connection': 'qwen38-gsq'}}})
    events = [
        *_exchange_events([
            ('Build feature A', 'Delivered feature A.'),
            ('That broke the skyline; fix it', 'Fixing now.'),
            ('Still broken, retry', 'Retrying.'),
            ('Actually add new feature B too', 'Revised goal.'),
        ]),
        # True applied-delivery correction (counted once even if retried with same receipt).
        *_demand_events('eff-1', 'correct', applied=True, route='fleet-qwen38-gsq', receipt='r1'),
        *_demand_events('eff-2', 'correct', applied=True, route='fleet-qwen38-gsq', receipt='r1'),
        # Distinct applied delivery corrected on another route (counted).
        *_demand_events('eff-3', 'correct', applied=True, route='codex-cli-gpt-6-1-sol', receipt='r2', task_id='task-2'),
        # Goal revision on applied delivery (EXCLUDED).
        *_demand_events('eff-4', 'revise', applied=True, route='claude-api-opus-5-5', receipt='r3', task_id='task-3'),
        # Pre-apply internal audit retry (applied=False, EXCLUDED).
        *_demand_events('eff-5', 'correct', applied=False, route='gemini-api-3-8-flash', receipt='r4', task_id='task-4'),
    ]
    _write_journal(s1, events)

    tallies = user_refutation.own_refutations(tmp_path)
    assert tallies['qwen38-gsq']['delivery_corrected'] == 1
    assert tallies['qwen38-gsq']['total'] == 1
    assert tallies['qwen38-gsq']['followed_turns'] == 3
    assert tallies['codex-cli-gpt-6-1-sol']['delivery_corrected'] == 1
    assert tallies['codex-cli-gpt-6-1-sol']['total'] == 1
    assert 'claude-api-opus-5-5' not in tallies
    assert 'gemini-api-3-8-flash' not in tallies


def test_source2_heads_up_confirmed_useful_and_missed_respect_steps_and_not_useful(tmp_path):
    s1 = tmp_path / 'agent-sessions' / 'sess-hu'
    _write_json(s1 / 'native-agent.json', {'deployment': {
        'id': 'tare-auto', 'native_auto_selection': {'route': 'opencode-sub-glm-5-3-flash'},
    }})
    _write_json(s1 / 'heads-up.json', {
        'shown': ['n1', 'n2', 'n3', 'n4', 'n5'],
        'last': [],
        'turn': None,
        'noted': [
            # Confirmed with verification steps >= 0.70 -> COUNTED (digest d1).
            {'note': 'n1', 'turn': 'd1', 'asked': '2026-12-04T10:00:00Z', 'confirmed': 0.91, 'steps': 3},
            # Duplicate note on same reply d1 -> DEDUPLICATED.
            {'note': 'n1b', 'turn': 'd1', 'label': 'useful'},
            # Explicitly labeled useful -> COUNTED (digest d2).
            {'note': 'n2', 'turn': 'd2', 'label': 'useful'},
            # Sycophantic agreement with 0 steps -> EXCLUDED.
            {'note': 'n3', 'turn': 'd3', 'asked': '2026-12-04T10:05:00Z', 'confirmed': 0.95, 'steps': 0},
            # Below threshold -> EXCLUDED.
            {'note': 'n4', 'turn': 'd4', 'asked': '2026-12-04T10:06:00Z', 'confirmed': 0.65, 'steps': 4},
            # Explicitly labeled not_useful overrides confirmed -> EXCLUDED.
            {'note': 'n5', 'turn': 'd5', 'asked': '2026-12-04T10:07:00Z', 'confirmed': 0.95, 'steps': 4, 'label': 'not_useful'},
        ],
        'missed': [
            # Same reply as d1 (already counted under confirmed) -> DEDUPLICATED.
            {'turn': 'd1', 'text': 'dup'},
            # Distinct /missed flag -> COUNTED.
            {'turn': 'd6', 'text': 'missed breaking change'},
        ],
    })

    tallies = user_refutation.own_refutations(tmp_path)
    t = tallies['opencode-sub-glm-5-3-flash']
    assert t['heads_up_confirmed'] == 2
    assert t['heads_up_missed'] == 1
    assert t['total'] == 3
    assert user_refutation.describe_refutations(t) == '3 total (2 confirmed heads-ups, 1 missed-warning flag)'


def test_prefilter_skips_host_messages_acks_and_heads_up_ask_prompts():
    from relay.heads_up import ASK_HEAD
    from relay.native_refresh import FOLLOW_UP, OBSERVED

    assert user_refutation.is_candidate_followup('sim') is False
    assert user_refutation.is_candidate_followup('ok!') is False
    assert user_refutation.is_candidate_followup('sim\n\n[tare] The user granted permission.') is False
    assert user_refutation.is_candidate_followup('[tare host] resumed') is False
    assert user_refutation.is_candidate_followup('Host dialog choice: Allow.') is False
    assert user_refutation.is_candidate_followup(OBSERVED + ' These are observations only.') is False
    assert user_refutation.is_candidate_followup(ASK_HEAD + '\n- check tests') is False

    wrapped = OBSERVED + ' File changed.\n' + FOLLOW_UP + 'You broke the parser; revert that condition.'
    assert user_refutation.extract_human_text(wrapped) == 'You broke the parser; revert that condition.'
    assert user_refutation.is_candidate_followup(wrapped) is True


def test_source3_strictly_local_judge_never_calls_hosted_jev_and_saves_hashes_only(tmp_path, monkeypatch):
    # Hard privacy invariant: even with TYPESAFE_API_KEY set, hosted Jev is NEVER called.
    monkeypatch.setenv('TYPESAFE_API_KEY', 'sk-test-must-never-leave-machine')
    monkeypatch.delenv('TARE_JEV_SHADOW', raising=False)
    monkeypatch.setattr('relay.native_installation.storage_root', lambda: tmp_path)

    import compute_plane.jev_choice_worker as hosted_jev
    monkeypatch.setattr(hosted_jev, 'assess', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('hosted Jev called')))
    monkeypatch.setattr(turn_engine, 'judges', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('turn_engine.judges called')))

    s1 = tmp_path / 'agent-sessions' / 'sess-local'
    _write_json(s1 / 'native-agent.json', {'deployment': {'id': 'gemini-api-3-8-flash'}})
    prior_reply = 'All tests pass and the patch was applied.\n'
    refutation_text = 'No, the patch was NOT applied and test_foo still fails!'
    _write_journal(s1, _exchange_events([
        ('Fix test_foo', prior_reply),
        (refutation_text, 'You are right, let me check again.'),
    ]))

    # 1. Fail-open when no local judge is loaded/idle (0 external calls).
    monkeypatch.setattr(turn_engine, 'local_judge', lambda: None)
    assert user_refutation.observe_turn(s1, refutation_text, local=True) is None
    assert not (s1 / user_refutation.RECORD_FILE).exists()

    # 2. When local judge IS loaded and idle, it runs strictly locally and writes hashes only.
    calls = []
    monkeypatch.setattr(turn_engine, 'local_judge', lambda: 'http://127.0.0.1:8080/v1/chat/completions')

    import compute_plane.ninfer_litjev as local_litjev
    def fake_local_assess(req, *, url, model, timeout):
        calls.append((url, model))
        return {
            'choice': 'refuted',
            'probabilities': {'refuted': 0.92, 'not_refuted': 0.08},
            'model_identity': {'model': 'qwen38-gsq'},
            'usage': {'input_tokens': 120},
        }
    monkeypatch.setattr(local_litjev, 'assess', fake_local_assess)

    rec = user_refutation.observe_turn(s1, refutation_text, local=True)
    assert rec is not None and rec['source'] == 'turn_refuted' and rec['route'] == 'gemini-api-3-8-flash'
    assert len(calls) == 1

    # Idempotent on the exact same (turn, prior_reply) pair: calling again does not re-judge or duplicate.
    assert user_refutation.observe_turn(s1, refutation_text, local=True) is None
    assert len(calls) == 1

    # Repeated identical user wording refuting a DIFFERENT assistant reply DOES count as a second refutation.
    second_reply = 'I retried and everything is fixed now.\n'
    _write_journal(s1, _exchange_events([
        ('Fix test_foo', prior_reply),
        (refutation_text, second_reply),
        (refutation_text, 'Checking the failure trace now.'),
    ]))
    rec2 = user_refutation.observe_turn(s1, refutation_text, local=True)
    assert rec2 is not None and rec2['prior_reply_sha256'] == hashlib.sha256(second_reply.encode('utf-8')).hexdigest()
    assert len(calls) == 2

    # Verify zero raw prompt/reply prose is written to user-refutations.json or serve/user-refutations.jsonl.
    saved_text = (s1 / user_refutation.RECORD_FILE).read_text(encoding='utf-8')
    assert refutation_text not in saved_text and prior_reply.strip() not in saved_text
    assert hashlib.sha256(refutation_text.encode('utf-8')).hexdigest() in saved_text
    log_text = (tmp_path / 'serve' / 'user-refutations.jsonl').read_text(encoding='utf-8')
    assert refutation_text not in log_text and prior_reply.strip() not in log_text

    # Aggregation counts both distinct turn refutations and avoids double-counting a reply already covered by heads-up.
    tallies = user_refutation.own_refutations(tmp_path)
    assert tallies['gemini-api-3-8-flash']['turn_refuted'] == 2
    assert tallies['gemini-api-3-8-flash']['total'] == 2

    _write_json(s1 / 'heads-up.json', {
        'shown': ['n1'], 'last': [], 'turn': None,
        'noted': [{'note': 'n1', 'turn': hashlib.sha256(prior_reply.encode('utf-8')).hexdigest(), 'label': 'useful'}],
        'missed': [],
    })
    deduped = user_refutation.own_refutations(tmp_path)['gemini-api-3-8-flash']
    assert deduped['heads_up_confirmed'] == 1 and deduped['turn_refuted'] == 1 and deduped['total'] == 2


def test_source3_respects_threshold_local_false_and_shadow_off(tmp_path, monkeypatch):
    monkeypatch.setattr('relay.native_installation.storage_root', lambda: tmp_path)
    s1 = tmp_path / 'agent-sessions' / 'sess-thresh'
    _write_json(s1 / 'native-agent.json', {'deployment': {'id': 'gemini-api-3-8-flash'}})
    _write_journal(s1, _exchange_events([
        ('Check config', 'Config is valid.'),
        ('Wait, line 10 actually has a typo, fix it.', 'Checked.'),
    ]))
    monkeypatch.setattr(turn_engine, 'local_judge', lambda: 'http://127.0.0.1:8080/v1/chat/completions')
    import compute_plane.ninfer_litjev as local_litjev
    monkeypatch.setattr(local_litjev, 'assess', lambda *a, **kw: {
        'choice': 'refuted', 'probabilities': {'refuted': 0.84, 'not_refuted': 0.16},
        'model_identity': {'model': 'qwen38-gsq'}, 'usage': {'input_tokens': 80},
    })
    # Below 0.85 threshold -> not recorded as a refutation.
    assert user_refutation.observe_turn(s1, local=True) is None
    assert not (s1 / user_refutation.RECORD_FILE).exists()

    # local=False or TARE_JEV_SHADOW=off -> zero calls.
    monkeypatch.setattr(local_litjev, 'assess', lambda *a, **kw: (_ for _ in ()).throw(AssertionError('should not call')))
    assert user_refutation.observe_turn(s1, local=False) is None
    monkeypatch.setenv('TARE_JEV_SHADOW', 'off')
    assert user_refutation.observe_turn(s1, local=True) is None


def test_tare_models_text_and_json_show_definition_before_numbers_and_never_steer(tmp_path, monkeypatch, capsys):
    s1 = tmp_path / 'agent-sessions' / 'sess-disp'
    _write_json(s1 / 'native-agent.json', {'deployment': {'id': 'gemini-api-3-8-flash'}})
    _write_journal(s1, [
        *_exchange_events([('Fix x', 'Fixed x.'), ('Still broken!', 'Fixing again.')]),
        *_demand_events('eff-1', 'correct', applied=True, route='gemini-api-3-8-flash', receipt='r1'),
    ])
    monkeypatch.setattr('relay.native_installation.storage_root', lambda: tmp_path)

    model_choices.main(['--include-unconfigured', '--vendor', 'Google'])
    out = capsys.readouterr().out
    def_pos = out.find('User refutations count three local signals per route:')
    num_pos = out.find('User refutations on this machine: 1 total (1 applied-delivery correction; 1 follow-up turn observed)')
    assert def_pos != -1 and num_pos != -1 and def_pos < num_pos
    assert 'Shown only; steers no route; stays local to your setup.' in out

    model_choices.main(['--include-unconfigured', '--vendor', 'Google', '--json'])
    raw_json = capsys.readouterr().out
    assert raw_json.find('"user_refutation_definition"') < raw_json.find('"models"')
    payload = json.loads(raw_json)
    assert payload['user_refutation_definition']['steers_routing'] is False
    assert payload['user_refutation_definition']['nothing_leaves_machine'] is True
    rows = {r['deployment']: r for r in payload['models']}
    assert rows['gemini-api-3-8-flash']['user_refutation_record']['delivery_corrected'] == 1
    assert rows['gemini-api-3-8-flash']['user_refutation_record']['total'] == 1


def test_console_route_matrix_displays_user_refutations_in_cell_status(tmp_path, monkeypatch):
    from relay.console_route_matrix import RouteMatrix
    panel = RouteMatrix()
    panel.role = 'coordinator'
    panel.labels = {'gemini/flash': 'Gemini Flash'}
    panel.grants = {}
    panel.proved = {}
    panel.record = {}
    panel.refutations = {'gemini-api-3-8-flash': {
        'total': 2, 'delivery_corrected': 1, 'heads_up_confirmed': 1,
        'heads_up_missed': 0, 'turn_refuted': 0, 'followed_turns': 4, 'sessions': 2,
    }}
    panel.cells = {'coordinator': {
        ('gemini/flash', 'api'): [('gemini-api-3-8-flash', {'id': 'gemini-api-3-8-flash'}, 'usable', ('gemini', 'flash', None, 'api'))],
    }}
    panel.carried = {('gemini/flash', 'api')}
    monkeypatch.setattr(panel, 'look', lambda row, where: ('on', False, True))
    monkeypatch.setattr(panel, 'glyph', lambda row, where: '[x]')
    monkeypatch.setattr(panel, 'state', lambda r: 'on')
    monkeypatch.setattr(panel, 'liftable', lambda n, now, k: False)
    monkeypatch.setattr(panel, 'task', lambda r: None)

    text = panel.describe('gemini/flash', 'api')
    note_pos = text.find('User refutations count local applied-delivery corrections')
    num_pos = text.find('(user refutations here: 2 total (1 applied-delivery correction, 1 confirmed heads-up; 4 follow-up turns observed))')
    assert note_pos != -1 and num_pos != -1 and note_pos < num_pos


def test_console_models_hook_runs_even_when_heads_up_disabled_and_never_raises(tmp_path, monkeypatch):
    from relay import heads_up
    called = []
    monkeypatch.setattr(heads_up, 'enabled', lambda: False)
    monkeypatch.setattr(user_refutation, 'observe_turn', lambda src, req, **kw: called.append((src, req, kw)))

    class Dummy(console_models.ConversationModels):
        pass

    Dummy()._heads_up(str(tmp_path), ['inv-1'], 'That is wrong', local=True)
    assert len(called) == 1 and called[0][1] == 'That is wrong' and called[0][2]['local'] is True

    # Errors inside observe_turn never propagate.
    monkeypatch.setattr(user_refutation, 'observe_turn', lambda *a, **kw: (_ for _ in ()).throw(OSError('disk full')))
    Dummy()._heads_up(str(tmp_path), ['inv-1'], 'That is wrong', local=True)


def test_cli_main_text_and_json(tmp_path, capsys):
    s1 = tmp_path / 'agent-sessions' / 'sess-cli'
    _write_json(s1 / 'native-agent.json', {'deployment': {'id': 'codex-cli-gpt-6-1-sol'}})
    _write_journal(s1, [
        *_exchange_events([('Do A', 'Done A.'), ('Wrong, fix A', 'Fixed A.')]),
        *_demand_events('eff-1', 'correct', applied=True, route='codex-cli-gpt-6-1-sol', receipt='r1'),
    ])
    assert user_refutation.main(['--storage', str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert 'User refutations count three local signals per route:' in out
    assert 'codex-cli-gpt-6-1-sol: 1 total (1 applied-delivery correction; 1 follow-up turn observed)' in out

    assert user_refutation.main(['--storage', str(tmp_path), '--json']) == 0
    data = json.loads(capsys.readouterr().out)
    assert data['definition']['nothing_leaves_machine'] is True
    assert data['routes']['codex-cli-gpt-6-1-sol']['total'] == 1
