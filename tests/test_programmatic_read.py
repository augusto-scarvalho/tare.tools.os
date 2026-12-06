"""Tests for bounded programmatic read-only dense evidence aggregation (MEM-09)."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from relay import advisory_memory_cli, programmatic_read as pr


def _build_dense_corpus(tmp_path: Path) -> Path:
    root = tmp_path / 'corpus'
    root.mkdir()
    # Create 20 noisy unrelated logs + 3 relevant custody/audit artifacts across nested folders.
    for i in range(20):
        (root / f'noise_{i:02d}.log').write_text(f'unrelated heartbeat tick {i}\n' * 80, encoding='utf-8')
    s1 = root / 'sessions' / 'sess-alpha'
    s1.mkdir(parents=True)
    (s1 / 'native-agent.json').write_text(json.dumps({
        'schema': 'tare.tools/native-agent/2',
        'session_id': 'sess-alpha-901',
        'config': {'role': 'implementer'},
        'deployment': {'model': 'gpt-6.1-sol'},
        'invocations': [{'status': 'PROPOSED'}],
    }), encoding='utf-8')
    (s1 / 'dossier.md').write_text(
        'Implemented token_audit in relay/ci_watch.py for sess-alpha-901.\n'
        'All tests passed in first pass.\n',
        encoding='utf-8',
    )
    audit = root / 'reviews' / 'audit-alpha.json'
    audit.parent.mkdir(parents=True)
    audit.write_text(json.dumps({
        'session_id': 'sess-alpha-901',
        'verdict': 'REVISE',
        'finding': 'FAILED: token_audit claimed pull_requests:write without testing write scope.',
    }), encoding='utf-8')
    return root


def test_mem09_dense_aggregation_recovers_entity_and_counter_evidence_with_compression(tmp_path: Path) -> None:
    corpus = _build_dense_corpus(tmp_path)
    rep = pr.aggregate_dense_evidence([corpus], 'token_audit ci_watch.py')
    assert rep['schema'] == pr.REPORT_SCHEMA
    assert rep['status'] == 'COMPLETE'
    assert rep['authority_granted'] is False
    assert rep['effects_authorized'] is False
    assert rep['evidence_only'] is True
    assert rep['storage_written'] is False
    assert rep['model_calls'] == 0
    assert rep['usage']['subqueries_executed'] == 4
    assert rep['usage']['max_depth_reached'] == 2
    assert rep['usage']['bytes_read'] <= pr.MAX_EPISODE_READ_BYTES
    assert rep['compression_vs_linear']['output_bytes'] < rep['compression_vs_linear']['corpus_total_bytes']
    by_id = {sq['id']: sq for sq in rep['subquery_results']}
    assert any('dossier.md' in h['source_path'] for h in by_id['root_scan']['hits'])
    assert any('audit-alpha.json' in h['source_path'] for h in by_id['counter_evidence']['hits'])
    assert any(s.get('session_id') == 'sess-alpha-901' for s in by_id['session_rollup']['session_summaries'])


def test_mem09_enforces_hard_ceilings_byte_cap_and_abstention(tmp_path: Path) -> None:
    corpus = _build_dense_corpus(tmp_path)

    # Hard ceiling refusals (>4 subqueries, >2 depth, >1 MiB bytes, >120s deadline, unknown op).
    with pytest.raises(ValueError, match='max_subqueries'):
        pr.aggregate_dense_evidence([corpus], 'token_audit', max_subqueries=5)
    with pytest.raises(ValueError, match='max_depth'):
        pr.aggregate_dense_evidence([corpus], 'token_audit', max_depth=3)
    with pytest.raises(ValueError, match='max_read_bytes'):
        pr.aggregate_dense_evidence([corpus], 'token_audit', max_read_bytes=pr.MAX_EPISODE_READ_BYTES + 1)
    with pytest.raises(ValueError, match='deadline_seconds'):
        pr.aggregate_dense_evidence([corpus], 'token_audit', deadline_seconds=121.0)
    with pytest.raises(ValueError, match='unsupported op'):
        pr.run_programmatic_plan([corpus], {
            'schema': pr.PLAN_SCHEMA,
            'subqueries': [{'id': 'bad', 'op': 'eval_python', 'depth': 0}],
        })

    # Tight byte cap stops cleanly without ever exceeding max_read_bytes and reports omitted_refs!
    capped = pr.aggregate_dense_evidence([corpus], 'token_audit', max_read_bytes=4096)
    assert capped['usage']['bytes_read'] <= 4096
    assert capped['status'] == 'PARTIAL_BUDGET_CAPPED'
    assert capped['usage']['budget_stop_reason'] == 'byte_cap_reached'
    assert capped['omitted_refs_total'] >= 1

    # Unmatched query abstains explicitly instead of fabricating hits.
    absent = pr.aggregate_dense_evidence([corpus], 'zzzxxyy_nonexistent_symbol_998877')
    assert absent['status'] == 'ABSTAIN_INSUFFICIENT_EVIDENCE'
    assert absent['usage']['total_hits'] == 0


def test_mem09_explicit_plan_and_cli_aggregate(tmp_path: Path, capsys) -> None:
    corpus = _build_dense_corpus(tmp_path)
    plan = {
        'schema': pr.PLAN_SCHEMA,
        'objective': 'Extract REVISE findings',
        'max_subqueries': 2,
        'max_depth': 1,
        'max_read_bytes': 65536,
        'deadline_seconds': 30.0,
        'subqueries': [
            {'id': 'q1', 'op': 'json_extract', 'depth': 0, 'path_glob': 'audit-alpha', 'json_keys': ['session_id', 'verdict', 'finding']},
            {'id': 'q2', 'op': 'grep_pattern', 'depth': 1, 'pattern': r'REVISE|FAILED', 'limit': 5},
        ],
    }
    rep = pr.run_programmatic_plan([corpus], plan)
    assert rep['status'] == 'COMPLETE'
    assert rep['subquery_results'][0]['hits'][0]['extracted'][0]['verdict'] == 'REVISE'
    assert rep['subquery_results'][1]['hit_count'] >= 1

    rc = advisory_memory_cli.main(['aggregate', '--root', str(corpus), '--query', 'token_audit', '--json'])
    assert rc == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out['schema'] == pr.REPORT_SCHEMA
    assert cli_out['status'] == 'COMPLETE'


def test_mem09_review_hardening_regex_output_cap_and_truncated_json(tmp_path: Path) -> None:
    corpus = _build_dense_corpus(tmp_path)

    # 1. Unsafe nested-quantifier regex and oversized pattern are rejected fail-closed.
    for bad_pat in (r'(a+)+b', 'x' * 200, r'(?<=foo)bar', r'(\w+)\1'):
        with pytest.raises(ValueError):
            pr.run_programmatic_plan([corpus], {
                'schema': pr.PLAN_SCHEMA,
                'subqueries': [{'id': 'bad_re', 'op': 'grep_pattern', 'depth': 0, 'pattern': bad_pat}],
            })

    # 2. Oversized objective still produces indent=2 JSON strictly <= MAX_OUTPUT_BYTES.
    huge_obj = 'token_audit ' + ('x' * 40000)
    bounded = pr.aggregate_dense_evidence([corpus], huge_obj)
    pretty_bytes = len(json.dumps(bounded, indent=2, ensure_ascii=False).encode('utf-8'))
    assert pretty_bytes <= pr.MAX_OUTPUT_BYTES
    assert bounded['compression_vs_linear']['output_bytes'] == pretty_bytes

    # 3. Truncated JSON reports PARTIAL_BUDGET_CAPPED + truncated_json_unparseable (never false ABSTAIN).
    big_json_dir = tmp_path / 'big_json_only'
    big_json_dir.mkdir()
    big_payload = {'pad': 'z' * (pr.MAX_FILE_SLICE_BYTES + 2048), 'session_id': 'sess-late'}
    (big_json_dir / 'oversized.json').write_text(json.dumps(big_payload), encoding='utf-8')
    trunc_rep = pr.run_programmatic_plan([big_json_dir], {
        'schema': pr.PLAN_SCHEMA,
        'subqueries': [{'id': 'j1', 'op': 'json_extract', 'depth': 0, 'json_keys': ['session_id']}],
    })
    assert trunc_rep['status'] == 'PARTIAL_BUDGET_CAPPED'
    assert any(o.get('reason') == 'truncated_json_unparseable' for o in trunc_rep['omitted_refs'])

    # 4. read_bounded enforces allowed_roots containment before reading bytes.
    outside = tmp_path / 'outside_secret.txt'
    outside.write_text('secret', encoding='utf-8')
    meter = pr._EpisodeMeter()
    assert meter.read_bounded(outside, 6, allowed_roots=[corpus.resolve()]) is None
