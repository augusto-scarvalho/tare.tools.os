"""Qualification and falsifier tests for MEM-01/MEM-02/AQA-10 exact recall and context explanation."""
from __future__ import annotations

from contextlib import ExitStack
import hashlib
import json
from pathlib import Path

import pytest

from compute_plane.native_journal import NativeJournal, save_json
from compute_plane.native_models import encode
from relay import context_recall as cr
from relay.native_continuity import ensure_link, inherit, preview, save_request


def _make_session(
    root: Path,
    project: Path,
    *,
    session_id: str,
    instruction: str,
    events: list[dict],
    continuation: dict | None = None,
    usage_calls: list[dict] | None = None,
    elide_duplicate_reads: bool = True,
    elide_edited_reads: bool = False,
    shared_context: dict | None = None,
) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    cfg = {
        'role': 'implementer',
        'repositories': {'proj': str(project)},
        'writable': {'proj': ['src']},
        'limits': {'max_model_calls': 20, 'max_seconds': None},
    }
    if shared_context is not None:
        cfg['shared_context'] = shared_context
    state = {
        'session_id': session_id,
        'instruction': instruction,
        'attachments': [],
        'invocations': [{'invocation_id': 'inv-1', 'ended_at': '2026-11-30T12:00:00Z'}],
        'deadline_utc': None,
        'budget': {'max_model_calls': 20},
        'timeout': None,
        'config': cfg,
        'elide_duplicate_reads': elide_duplicate_reads,
        'elide_edited_reads': elide_edited_reads,
    }
    if continuation is not None:
        state['continuation'] = continuation
    save_json(root / 'native-agent.json', state)
    journal = NativeJournal(root / 'journal.jsonl')
    journal.append({'kind': 'session_started', 'session_id': session_id})
    for ev in events:
        journal.append(ev)
    if usage_calls is not None:
        save_json(root / 'usage.json', {
            'schema': 'tare-native-usage/1',
            'session_id': session_id,
            'calls': usage_calls,
        })
    return root


def _read_events(effect_id: str, path: str, text: str, sha: str, *, start: int = 1, end: int = 2, instructions=None):
    out = {'path': path, 'start': start, 'end': end, 'sha256': sha, 'text': text}
    if instructions:
        out['scoped_project_instructions'] = instructions
    return [
        {'kind': 'effect_requested', 'effect_id': effect_id,
         'tool_call': {'name': 'read', 'arguments_json': json.dumps({'repository': 'proj', 'path': path})}},
        {'kind': 'effect_returned', 'result': {
            'effect_id': effect_id, 'status': 'succeeded', 'output_json': json.dumps(out),
        }},
    ]


def _edit_events(effect_id: str, path: str, sha: str):
    return [
        {'kind': 'effect_requested', 'effect_id': effect_id,
         'tool_call': {'name': 'edit', 'arguments_json': json.dumps({'repository': 'proj', 'path': path})}},
        {'kind': 'effect_returned', 'result': {
            'effect_id': effect_id, 'status': 'succeeded', 'output_json': json.dumps({'sha256': sha}),
        }},
    ]


def _verify_events(effect_id: str, name: str, output: str = '3 passed in 0.1s'):
    return [
        {'kind': 'effect_requested', 'effect_id': effect_id,
         'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': name})}},
        {'kind': 'effect_returned', 'result': {
            'effect_id': effect_id, 'status': 'succeeded',
            'output_json': json.dumps({'returncode': 0, 'output': output}),
        }},
    ]


def test_explain_context_reports_selection_elision_obligations_shared_reuse_and_usage(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    instr = [{'repository': 'proj', 'path': 'AGENTS.md', 'sha256': 'a' * 64, 'text': 'Always keep diffs minimal.'}]
    events = [
        *_read_events('r1', 'src/mod.py', '1: x = 1\n2: y = 2\n', '1' * 64, instructions=instr),
        *_read_events('r2', 'src/mod.py', '1: x = 1\n2: y = 2\n', '1' * 64),  # exact duplicate read
        *_verify_events('v1', 'pytest-mod'),
        *_edit_events('e1', 'src/mod.py', '2' * 64),  # supersedes r1/r2 and makes v1 stale
        *_read_events('r3', 'docs/spec.md', '1: spec\n', '3' * 64),
        {'kind': 'context_summary_requested', 'summary_id': 'c1'},
        {'kind': 'context_summary_returned', 'summary_id': 'c1'},
        {'kind': 'model_returned', 'reply': {
            'complete': True, 'proposes_delivery': True, 'tool_calls': [], 'text': 'Done.',
        }},
    ]
    usage_calls = [
        {
            'call_id': 'call-1',
            'purpose': 'turn',
            'execution': 'completed',
            'normalized': {'tokens': {'input_tokens': 1200, 'cache_read_tokens': 800, 'output_tokens': 150, 'total_tokens': 1350}},
            'cost': {'currency': 'USD', 'known_amount': '0.0045', 'complete': True},
        },
        {
            'call_id': 'call-2',
            'purpose': 'summary',
            'execution': 'completed',
            'normalized': {'tokens': {'input_tokens': 400, 'output_tokens': 80, 'total_tokens': 480}},
            'cost': {'currency': None, 'known_amount': None, 'complete': False},
        },
    ]
    custody = _make_session(
        tmp_path / 'sess-1', project,
        session_id='sess-1',
        instruction='Implement feature X',
        events=events,
        usage_calls=usage_calls,
    )
    shared = {
        'schema': 'tare.tools/work-context-reuse/1',
        'reports': [{'id': 'exp-fresh'}],
        'omitted_reports': [{'id': 'exp-stale', 'reason': 'changed'}],
        'bytes': 512,
    }
    report = cr.inspect_session_context(custody, shared_context=shared)
    assert report['schema'] == cr.SCHEMA
    assert report['qualified'] is True, report['gaps']
    assert report['authority_granted'] is False
    assert report['evidence_only'] is True

    exp = report['explanation']
    assert exp['projection_policy']['elide_duplicate_reads'] is True
    assert exp['projection_policy']['shared_context_reuse']['reports_included'] == 1
    assert exp['projection_policy']['shared_context_reuse']['reports_omitted_stale'] == 1
    assert len(exp['selected_items']['scoped_project_instructions']) == 1
    assert exp['selected_items']['previous_proposed_answer_present'] is True
    assert exp['elided_and_omitted']['duplicate_reads_detected'] == 1
    assert exp['elided_and_omitted']['edited_reads_superseded'] == 2
    assert exp['elided_and_omitted']['compaction_events'] == {'requested': 1, 'returned': 1, 'failed': 0}
    assert exp['obligations_preserved']['scoped_instructions_preserved'] is True
    assert exp['obligations_preserved']['pending_effects_count'] == 0
    assert exp['obligations_preserved']['stale_checks_after_last_change'] == 1
    assert exp['obligations_preserved']['unverified_claim_clearly_marked'] is True

    cost = exp['cost_and_usage']
    assert cost['usage_recorded'] is True
    assert cost['model_calls'] == 2
    assert cost['summary_calls'] == 1
    assert cost['known_cost_by_currency'] == {'USD': '0.0045'}
    assert cost['unpriced_or_partial_calls'] == 1
    assert cost['checkpoint_bytes'] > 0 and cost['journal_bytes'] > 0

    rows = cr.usage_rows(custody)
    assert len(rows) == 1 and rows[0]['id'] == 'context-recall'
    assert 'Context selection and exact recall' in rows[0]['body']


def _continue_session(parent_dir: Path, child_dir: Path, project: Path, child_id: str, extra_events: list[dict]) -> Path:
    prev = preview(parent_dir, project)
    save_request(child_dir, prev, prev['text'], {'provider': 'local', 'model': 'qwen38'})
    with ExitStack() as stack:
        parent_state, req, _limits, metadata = inherit(child_dir, stack)
        _make_session(
            child_dir, project,
            session_id=child_id,
            instruction=req['text'],
            events=extra_events,
            continuation=metadata,
        )
        parent_state['continued_to'] = str(child_dir.resolve())
        save_json(parent_dir / 'native-agent.json', parent_state)
    with ExitStack() as stack:
        ensure_link(child_dir, json.loads((child_dir / 'native-agent.json').read_text(encoding='utf-8')), stack)
    return child_dir


def test_multihop_exact_recall_lossless_across_multibyte_utf8_4096_page_boundaries(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    # Multi-byte UTF-8 text (~9.5 KiB) intentionally straddling 4096-byte page boundaries.
    long_pt_text = ('Atenção: verificação exata de histórico sem perda — café, ação, coração 🚀. ' * 120)
    assert len(long_pt_text.encode('utf-8')) > 9000

    hop1 = _make_session(
        tmp_path / 'hop1', project,
        session_id='hop-1',
        instruction='Investigar histórico com acentuação',
        events=[
            {'kind': 'user_message', 'message_id': 'm1', 'text': 'Verificar conteúdo completo.', 'attachments': []},
            *_read_events('r1', 'src/core.py', long_pt_text, '4' * 64),
        ],
    )
    hop2 = _continue_session(
        hop1, tmp_path / 'hop2', project, 'hop-2',
        extra_events=[
            {'kind': 'user_message', 'message_id': 'm2', 'text': 'Segunda rodada: confirmar paginação.', 'attachments': []},
            {'kind': 'effect_requested', 'effect_id': 'h1',
             'tool_call': {'name': 'conversation_history', 'arguments_json': json.dumps({'record': 1, 'offset': 0})}},
            {'kind': 'effect_returned', 'result': {
                'effect_id': 'h1', 'status': 'succeeded', 'output_json': json.dumps({'text': 'ok', 'next_offset': None}),
            }},
        ],
    )
    hop3 = _continue_session(
        hop2, tmp_path / 'hop3', project, 'hop-3',
        extra_events=[
            {'kind': 'effect_requested', 'effect_id': 'h2',
             'tool_call': {'name': 'conversation_history', 'arguments_json': json.dumps({'record': 1, 'offset': 0})}},
            {'kind': 'effect_returned', 'result': {
                'effect_id': 'h2', 'status': 'succeeded', 'output_json': json.dumps({'text': 'ok', 'next_offset': None}),
            }},
        ],
    )

    report = cr.inspect_session_context(hop3)
    assert report['qualified'] is True, report['gaps']
    rec = report['recall']
    assert rec['chain_length'] == 3
    assert rec['checks']['chain_valid'] is True
    assert rec['checks']['continuation_links_consistent'] is True
    assert rec['checks']['history_digests_valid'] is True
    assert rec['checks']['archive_complete_vs_source'] is True
    assert rec['checks']['pagination_lossless'] is True
    assert rec['total_archived_records'] >= 6
    assert rec['history_tool_calls'] == {'requested': 1, 'succeeded': 1, 'refused': 0, 'unique_pages_recalled': 1}


@pytest.mark.parametrize('fault,expected_code', [
    ('digest', 'HISTORY_DIGEST_MISMATCH'),
    ('missing_record', 'ARCHIVE_SOURCE_MISMATCH'),
    ('broken_link', 'CONTINUATION_LINK_MISMATCH'),
])
def test_qualify_recall_detects_tampered_or_incomplete_continuation_history(tmp_path, fault, expected_code):
    project = tmp_path / 'proj'
    project.mkdir()
    hop1 = _make_session(
        tmp_path / 'hop1', project,
        session_id='hop-1',
        instruction='Initial task',
        events=[{'kind': 'user_message', 'message_id': 'm1', 'text': 'Important constraint', 'attachments': []}],
    )
    hop2 = _continue_session(hop1, tmp_path / 'hop2', project, 'hop-2', extra_events=[])

    if fault == 'digest':
        hp = hop2 / 'continuity-history.json'
        data = json.loads(hp.read_text(encoding='utf-8'))
        data['rows'].append({'kind': 'user', 'text': 'injected', 'attachments': []})
        save_json(hp, data)
    elif fault == 'missing_record':
        # Drop a parent record AND re-sign history_sha256 so only source-completeness catches it.
        hp = hop2 / 'continuity-history.json'
        data = json.loads(hp.read_text(encoding='utf-8'))
        data['rows'] = data['rows'][:-1]
        save_json(hp, data)
        sp = hop2 / 'native-agent.json'
        st = json.loads(sp.read_text(encoding='utf-8'))
        st['continuation']['history_sha256'] = hashlib.sha256(encode(data['rows']).encode('utf-8')).hexdigest()
        save_json(sp, st)
    elif fault == 'broken_link':
        sp = hop1 / 'native-agent.json'
        st = json.loads(sp.read_text(encoding='utf-8'))
        st['continued_to'] = str(tmp_path / 'other-hop')
        save_json(sp, st)

    report = cr.inspect_session_context(hop2)
    assert report['qualified'] is False
    assert any(g['code'] == expected_code for g in report['gaps']), report['gaps']


def test_cli_exit_codes_and_json_output(tmp_path, capsys):
    project = tmp_path / 'proj'
    project.mkdir()
    hop1 = _make_session(tmp_path / 'hop1', project, session_id='hop-1', instruction='Task', events=[])
    assert cr.main(['--session', str(hop1), '--json']) == 0
    out = json.loads(capsys.readouterr().out)
    assert out['schema'] == cr.SCHEMA and out['qualified'] is True

    hop2 = _continue_session(hop1, tmp_path / 'hop2', project, 'hop-2', extra_events=[])
    hp = hop2 / 'continuity-history.json'
    save_json(hp, {'rows': []})
    assert cr.main(['--session', str(hop2)]) == 1
    assert 'HISTORY_DIGEST_MISMATCH' in capsys.readouterr().out

    assert cr.main(['--session', str(tmp_path / 'does-not-exist')]) == 2


def test_codex_regressions_writable_excerpts_wider_reads_mutation_reset_shared_omitted_and_symlink_dir(tmp_path):
    project = tmp_path / 'proj'
    project.mkdir()
    shared = {
        'schema': 'tare.tools/work-context-reuse/1',
        'reports': [{'id': 'fresh-1'}],
        'omitted': [{'id': 'stale-1', 'reason': 'changed'}],
        'prefix': '{"reports":[{"id":"fresh-1"}]}',
    }
    events = [
        # Narrow read 1..2 covered by later wider read 1..4 on same sha -> 1 duplicate
        *_read_events('r1', 'src/mod.py', '1: a\n2: b\n', '1' * 64, start=1, end=2),
        *_read_events('r2', 'src/mod.py', '1: a\n2: b\n3: c\n4: d\n', '1' * 64, start=1, end=4),
        # Edit resets coverage; reading 1..2 again after edit is NOT a duplicate of pre-edit read
        *_edit_events('e1', 'src/mod.py', '1' * 64),
        *_read_events('r3', 'src/mod.py', '1: a\n2: b\n', '1' * 64, start=1, end=2),
    ]
    custody = _make_session(
        tmp_path / 'sess-real', project,
        session_id='sess-real',
        instruction='Check writable excerpts and duplicate coverage',
        events=events,
        shared_context=shared,
    )
    report = cr.inspect_session_context(custody)
    assert report['qualified'] is True, report['gaps']
    exp = report['explanation']
    # 1. config['writable'] retains post-edit working source excerpt (r3).
    assert exp['selected_items']['working_source_excerpts_count'] == 1
    assert exp['selected_items']['working_source_excerpts_bytes'] > 0
    # 2. Wider read covered r1 (1 duplicate), while edit reset coverage so r3 is not counted as duplicate.
    assert exp['elided_and_omitted']['duplicate_reads_detected'] == 1
    # 3. Auto-loaded state['config']['shared_context'] reads real `omitted` key and `prefix` bytes.
    sc = exp['projection_policy']['shared_context_reuse']
    assert sc is not None and sc['reports_included'] == 1 and sc['reports_omitted_stale'] == 1
    assert sc['bytes'] == len(shared['prefix'].encode('utf-8'))
    assert exp['elided_and_omitted']['stale_shared_reports_omitted'] == 1

    # 4. Symlink / junction custody directory is rejected before resolve().
    import os
    import subprocess
    link = tmp_path / 'sess-link'
    created_link = False
    try:
        os.symlink(custody, link, target_is_directory=True)
        created_link = True
    except OSError:
        res = subprocess.run(['cmd', '/c', 'mklink', '/J', str(link), str(custody)],
                             capture_output=True, text=True, check=False)
        created_link = res.returncode == 0
    if created_link:
        with pytest.raises(ValueError, match='symlink|reparse'):
            cr.inspect_session_context(link)
