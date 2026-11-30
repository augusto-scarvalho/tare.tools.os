"""Unit, round-trip, token-measurement, recovery, and pilot tests for relay.tabular_projection."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace

import pytest

from relay import native_work_context, tabular_projection as tp


def _subword_tokenizer(text: str) -> int:
    """Deterministic offline BPE-like tokenizer stub (splits JSON punctuation separately)."""
    return len(re.findall(r'[A-Za-z0-9_]+|[^\sA-Za-z0-9_]', text))


def _flat_rows() -> list[dict]:
    return [
        {
            'id': '007',
            'path': 'relay/context_recall.py',
            'lines': 705,
            'ratio': 0.875,
            'passed': True,
            'note': None,
        },
        {
            'id': '008',
            'path': 'relay/contract_oracles.py',
            'lines': 612,
            'ratio': 1.0,
            'passed': False,
            'note': 'needs review',
        },
        {
            'id': '009',
            'path': 'relay/delivery_evidence.py',
            'lines': 430,
            'ratio': -0.0,
            'passed': True,
            'note': '',
        },
    ]


def test_eligibility_checks():
    assert tp.is_homogeneous_flat_table(_flat_rows()) is True
    assert tp.is_homogeneous_flat_table([_flat_rows()[0]], min_rows=2) is False
    assert tp.is_homogeneous_flat_table([_flat_rows()[0]], min_rows=1) is True
    assert tp.is_homogeneous_flat_table([]) is False
    assert tp.is_homogeneous_flat_table([{'a': 1}, {'a': 1, 'b': 2}]) is False
    assert tp.is_homogeneous_flat_table([{'a': [1]}, {'a': [2]}]) is False
    assert tp.is_homogeneous_flat_table([{'a': {'nested': 1}}, {'a': {'nested': 2}}]) is False
    assert tp.is_homogeneous_flat_table([{'a': float('nan')}, {'a': 1.0}]) is False
    assert tp.is_homogeneous_flat_table([{'a': float('inf')}, {'a': 1.0}]) is False
    assert tp.is_homogeneous_flat_table([{'': 1}, {'': 2}]) is False


def test_strict_lossless_roundtrip_edge_cases():
    rows = [
        {
            'str_leading_zero': '007',
            'str_zero': '0',
            'str_neg_zero': '-0',
            'str_plus': '+42',
            'str_float': '3.14',
            'str_sci': '1e5',
            'str_true': 'true',
            'str_false': 'false',
            'str_null_sentinel': r'\N',
            'str_empty': '',
            'str_quoted': '"quoted"',
            'str_inner_quote': 'a"b',
            'str_escapes': 'line1\nline2\tcol\r\nend\\',
            'str_literal_escapes': r'literal\t\n\r\\end',
            'str_controls': 'a\x00b\x0bc\x1fd\x7fe',
            'str_unicode': 'ação 🚀 \u2028 line-sep \u2029',
            'val_none': None,
            'val_true': True,
            'val_false': False,
            'val_int_zero': 0,
            'val_int_neg': -123456789012345,
            'val_float': 3.14159,
            'val_float_zero': 0.0,
            'val_float_neg_zero': -0.0,
            'val_float_sci': 1e-05,
            'val_float_big': 1e20,
        },
        {
            'str_leading_zero': '0000',
            'str_zero': '00',
            'str_neg_zero': '-00.5',
            'str_plus': '.5',
            'str_float': '1.',
            'str_sci': '1E-3',
            'str_true': 'True',
            'str_false': 'False',
            'str_null_sentinel': 'null',
            'str_empty': ' ',
            'str_quoted': '""',
            'str_inner_quote': 'x""y',
            'str_escapes': '\t\n\r\\',
            'str_literal_escapes': '\\',
            'str_controls': '\x01',
            'str_unicode': '日本語',
            'val_none': None,
            'val_true': False,
            'val_false': True,
            'val_int_zero': 1,
            'val_int_neg': 42,
            'val_float': -2.5,
            'val_float_zero': 1.0,
            'val_float_neg_zero': 0.0,
            'val_float_sci': 2.5e-07,
            'val_float_big': -9.5e22,
        },
    ]

    for enc, dec in (
        (tp.encode_json, tp.decode_json),
        (tp.encode_columns_rows, tp.decode_columns_rows),
        (tp.encode_tsv, tp.decode_tsv),
    ):
        encoded = enc(rows)
        decoded = dec(encoded)
        assert tp.strict_equal(decoded, rows), f'Round-trip failed for {enc.__name__}'

    # Also verify unusual column names in TSV and columns_rows
    weird_cols = [
        {'col\t1': 'v1', '"quoted"': 1, '007': True, 'normal\\col': None},
        {'col\t1': 'v2', '"quoted"': 2, '007': False, 'normal\\col': '007'},
    ]
    assert tp.strict_equal(tp.decode_tsv(tp.encode_tsv(weird_cols)), weird_cols)
    assert tp.strict_equal(tp.decode_columns_rows(tp.encode_columns_rows(weird_cols)), weird_cols)


def test_strict_equal_distinguishes_python_types():
    assert tp.strict_equal(1, True) is False
    assert tp.strict_equal(0, False) is False
    assert tp.strict_equal(1, 1.0) is False
    assert tp.strict_equal(0.0, -0.0) is False
    assert tp.strict_equal(-0.0, -0.0) is True
    assert tp.strict_equal('007', 7) is False


def test_malformed_tsv_and_columns_rows_fail_closed():
    with pytest.raises(ValueError):
        tp.decode_tsv('')
    with pytest.raises(ValueError):
        tp.decode_tsv('a\ta\n1\t2')
    with pytest.raises(ValueError):
        tp.decode_tsv('a\tb\n1')
    with pytest.raises(ValueError):
        tp.decode_tsv('a\tb\n1\t')
    with pytest.raises(ValueError):
        tp.decode_tsv('a\nfoo\\xbar')
    with pytest.raises(ValueError):
        tp.decode_tsv('a\ntrailing\\')
    with pytest.raises(ValueError):
        tp.decode_columns_rows({'columns': ['a', 'a'], 'rows': [[1, 2]]})
    with pytest.raises(ValueError):
        tp.decode_columns_rows({'columns': ['a', 'b'], 'rows': [[1]]})
    with pytest.raises(ValueError):
        tp.decode_columns_rows({'columns': ['a'], 'rows': [[{'nested': 1}]]})


def test_measure_formats_respects_target_tokenizer_over_bytes():
    rows = [
        {'file': f'relay/module_{i:03d}.py', 'status': 'PASS', 'duration_ms': 100 + i, 'skipped': False, 'note': None}
        for i in range(12)
    ]

    # 1. With realistic subword tokenizer, TSV beats minified JSON on real token count and bytes.
    m = tp.measure_formats(rows, tokenizer=_subword_tokenizer, tokenizer_name='subword_stub')
    assert m['exact_tokenizer'] is True
    assert m['selection_basis'] == 'tokenizer_tokens'
    assert m['formats']['json']['lossless'] is True
    assert m['formats']['columns_rows']['lossless'] is True
    assert m['formats']['tsv']['lossless'] is True
    assert m['formats']['tsv']['tokens'] < m['formats']['json']['tokens']
    assert m['formats']['columns_rows']['tokens'] < m['formats']['json']['tokens']
    assert m['recommended_format'] == 'tsv'

    # 2. Synthetic tokenizer that heavily penalizes tabs/newlines: proves selection uses target
    #    tokenizer count even when TSV has fewer UTF-8 bytes!
    def tab_hostile_tokenizer(text: str) -> int:
        return len(text) + 50 * text.count('\t')

    m_hostile = tp.measure_formats(rows, tokenizer=tab_hostile_tokenizer, tokenizer_name='tab_hostile')
    assert m_hostile['formats']['tsv']['utf8_bytes'] < m_hostile['formats']['columns_rows']['utf8_bytes']
    assert m_hostile['formats']['columns_rows']['tokens'] < m_hostile['formats']['tsv']['tokens']
    assert m_hostile['recommended_format'] == 'columns_rows'

    # 3. Without tokenizer, never fabricate token counts; fall back explicitly to utf8_bytes.
    m_fallback = tp.measure_formats(rows)
    assert m_fallback['exact_tokenizer'] is False
    assert m_fallback['selection_basis'] == 'utf8_bytes_fallback'
    assert m_fallback['formats']['json']['tokens'] is None
    assert m_fallback['recommended_format'] == 'tsv'


def test_resolve_tokenizer_offline_tiktoken_never_downloads(tmp_path, monkeypatch):
    monkeypatch.setenv('TIKTOKEN_CACHE_DIR', str(tmp_path))
    spec = tp.resolve_tokenizer(tiktoken_encoding='o200k_base', allow_download=False)
    assert spec['exact_tokenizer'] is False
    assert spec['count'] is None


def test_project_table_and_canonical_recovery_by_id(tmp_path):
    rows = _flat_rows()
    proj = tp.project_table(
        rows,
        ref_id='checks-001',
        store=tmp_path,
        tokenizer=_subword_tokenizer,
    )
    assert proj['schema'] == tp.SCHEMA
    assert proj['authority_granted'] is False
    assert proj['evidence_only'] is True
    assert proj['eligible'] is True
    assert proj['projected'] is True
    assert proj['format'] in {'tsv', 'columns_rows'}
    assert proj['recovery'] is not None

    recovered = tp.recover_canonical('checks-001', store=tmp_path)
    assert tp.strict_equal(recovered, rows)

    # Tampering fails closed on SHA-256 verification.
    stored = Path(proj['recovery']['path'])
    stored.write_text('[{"tampered":true}]', encoding='utf-8')
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        tp.recover_canonical('checks-001', store=tmp_path)

    # Unsafe ref_ids fail closed.
    for bad in ('../escape', 'a/b', '.hidden', '', 'bad id'):
        with pytest.raises(ValueError, match='Invalid ref_id'):
            tp.project_table(rows, ref_id=bad, store=tmp_path)


def test_project_table_ineligible_returns_canonical_json():
    nested = [{'a': {'x': 1}}, {'a': {'x': 2}}]
    proj = tp.project_table(nested)
    assert proj['eligible'] is False
    assert proj['projected'] is False
    assert proj['format'] == 'json'
    assert json.loads(proj['content']) == nested


def test_prune_output_and_recoverable_line_slicing(tmp_path):
    small = 'line1\nline2\n'
    res_small = tp.prune_output(small, ref_id='small-1', store=tmp_path, max_bytes=256)
    assert res_small['pruned'] is False
    assert res_small['text'] == small
    assert res_small['recoverable'] is False

    big_lines = [f'line-{i:04d}: verificação café payload {"x" * 60}' for i in range(1, 201)]
    big_text = '\n'.join(big_lines)
    pruned = tp.prune_output(
        big_text,
        ref_id='pytest-run-42',
        store=tmp_path,
        max_bytes=1024,
        head_lines=5,
        tail_lines=5,
    )
    assert pruned['schema'] == tp.PRUNED_SCHEMA
    assert pruned['authority_granted'] is False
    assert pruned['pruned'] is True
    assert pruned['recoverable'] is True
    assert pruned['preview_bytes'] <= 1024
    assert len(pruned['text'].encode('utf-8')) <= 1024
    assert 'ref_id=pytest-run-42' in pruned['text'] or 'ref=pytest-run-42' in pruned['text']
    assert pruned['omitted_lines'] == 190

    # Exact slice recovery.
    mid = tp.recover_output('pytest-run-42', store=tmp_path, start_line=50, end_line=55)
    assert mid['returned_lines'] == 6
    assert mid['truncated'] is False
    assert mid['text'] == '\n'.join(big_lines[49:55])

    # Bounded recovery pagination.
    paged = tp.recover_output('pytest-run-42', store=tmp_path, start_line=1, max_bytes=250)
    assert paged['truncated'] is True
    assert paged['next_start_line'] == paged['end_line'] + 1
    assert len(paged['text'].encode('utf-8')) <= 250

    # Past-EOF slice returns empty cleanly.
    eof = tp.recover_output('pytest-run-42', store=tmp_path, start_line=999)
    assert eof['returned_lines'] == 0
    assert eof['text'] == ''

    # Tampered snapshot fails closed.
    Path(pruned['recovery']['path']).write_text('corrupted', encoding='utf-8')
    with pytest.raises(ValueError, match='SHA-256 mismatch'):
        tp.recover_output('pytest-run-42', store=tmp_path, start_line=1, end_line=2)


def test_prune_output_huge_single_line_multibyte_utf8_respects_max_bytes(tmp_path):
    single_line = 'ação🔥' * 1000  # multi-byte UTF-8, 1 line
    pruned = tp.prune_output(single_line, ref_id='huge-line', store=tmp_path, max_bytes=256)
    assert pruned['pruned'] is True
    assert pruned['preview_bytes'] <= 256
    assert len(pruned['text'].encode('utf-8')) <= 256
    recovered = tp.recover_output('huge-line', store=tmp_path)
    assert recovered['text'] == single_line


def test_recover_output_byte_offset_pagination_never_skips_oversized_line(tmp_path):
    text = 'ação🔥' * 30 + '\nsecond-line\nthird-line'
    tp.prune_output(text, ref_id='over-1', store=tmp_path, max_bytes=128)
    parts: list[str] = []
    line = 1
    offset = 0
    while line is not None:
        page = tp.recover_output('over-1', store=tmp_path, start_line=line, byte_offset=offset, max_bytes=20)
        assert len(page['text'].encode('utf-8')) <= 20
        if parts and offset == 0:
            parts.append('\n')
        parts.append(page['text'])
        line = page['next_start_line']
        offset = page['next_byte_offset'] or 0
    assert ''.join(parts) == text


def test_conflicting_ref_id_reuse_fails_closed_while_idempotent_write_succeeds(tmp_path):
    rows_a = [{'k': 'a', 'n': 1}, {'k': 'b', 'n': 2}]
    rows_b = [{'k': 'a', 'n': 9}, {'k': 'b', 'n': 8}]
    first = tp.project_table(rows_a, ref_id='shared-id', store=tmp_path)
    # Identical payload with same ref_id is idempotent.
    again = tp.project_table(rows_a, ref_id='shared-id', store=tmp_path)
    assert again['canonical_sha256'] == first['canonical_sha256']
    # Conflicting payload with same ref_id fails closed and preserves original snapshot.
    with pytest.raises(ValueError, match='Conflicting ref_id'):
        tp.project_table(rows_b, ref_id='shared-id', store=tmp_path)
    assert tp.strict_equal(tp.recover_canonical('shared-id', store=tmp_path), rows_a)

    # Same immutability guarantee for pruned outputs.
    big_a = 'alpha\n' * 100
    big_b = 'beta\n' * 100
    tp.prune_output(big_a, ref_id='log-1', store=tmp_path, max_bytes=150)
    tp.prune_output(big_a, ref_id='log-1', store=tmp_path, max_bytes=150)
    with pytest.raises(ValueError, match='Conflicting ref_id'):
        tp.prune_output(big_b, ref_id='log-1', store=tmp_path, max_bytes=150)
    assert tp.recover_output('log-1', store=tmp_path)['text'] == big_a


def test_pilot_work_sources_and_cli(tmp_path, capsys):
    descriptor = SimpleNamespace(
        work_id='work-demo',
        sha256='a' * 64,
        execution_repository='project',
        tracked_paths=['relay/tabular_projection.py'],
        verification_checks=[
            SimpleNamespace(criterion='tests pass', command=['pytest', 'tests/test_tabular_projection.py']),
        ],
    )
    node = {
        'title': 'Pilot tabular projection',
        'summary': 'Check sources projection',
        'exit_criteria': ['tests pass'],
        'repository_scopes': [{'repository': 'project', 'grounding_refs': [f'src-{i}' for i in range(6)]}],
    }
    refs = [
        {
            'id': f'src-{i}',
            'repository': 'project',
            'path': f'relay/mod_{i:02d}.py',
            'sha256': hashlib.sha256(f'file-{i}'.encode()).hexdigest(),
            'start': 1,
            'end': 40 + i,
        }
        for i in range(6)
    ]
    packet, packet_sha = native_work_context.work_packet(descriptor, node, ['project'], refs)
    before = json.dumps(packet, sort_keys=True)

    pilot = tp.pilot_work_sources(
        packet,
        store=tmp_path / 'store',
        tokenizer=_subword_tokenizer,
        tokenizer_name='subword_stub',
    )
    # Canonical work packet is never mutated.
    assert json.dumps(packet, sort_keys=True) == before
    assert len(packet_sha) == 64
    assert pilot['schema'] == tp.PILOT_SCHEMA
    assert pilot['eligible'] is True
    assert pilot['projected'] is True
    assert pilot['selected_format'] == 'tsv'
    assert pilot['measurement']['formats']['tsv']['savings_pct_vs_json'] > 20.0
    assert pilot['ref_id'].startswith('work-sources-')
    assert tp.strict_equal(tp.recover_canonical(pilot['ref_id'], store=tmp_path / 'store'), refs)

    # Distinct pilot payloads in the same store never collide on default ref_id.
    other_pilot = tp.pilot_check_results(
        [{'name': 'lint', 'ok': True}, {'name': 'unit', 'ok': False}],
        store=tmp_path / 'store',
    )
    second_pilot = tp.pilot_check_results(
        [{'name': 'lint', 'ok': True}, {'name': 'unit', 'ok': True}],
        store=tmp_path / 'store',
    )
    assert other_pilot['ref_id'] != second_pilot['ref_id']
    assert tp.recover_canonical(other_pilot['ref_id'], store=tmp_path / 'store')[1]['ok'] is False
    assert tp.recover_canonical(second_pilot['ref_id'], store=tmp_path / 'store')[1]['ok'] is True

    # CLI end-to-end smoke: pilot -> recover-table -> prune -> recover-output
    src_json = tmp_path / 'checks.json'
    src_json.write_text(json.dumps(_flat_rows()), encoding='utf-8')
    cli_store = tmp_path / 'cli_store'
    assert tp.main(['pilot', str(src_json), '--ref-id', 'cli-tab', '--store', str(cli_store)]) == 0
    out_pilot = json.loads(capsys.readouterr().out)
    assert out_pilot['schema'] == tp.PILOT_SCHEMA
    assert out_pilot['projected'] is True

    assert tp.main(['recover-table', 'cli-tab', '--store', str(cli_store)]) == 0
    out_rec = json.loads(capsys.readouterr().out)
    assert tp.strict_equal(out_rec, _flat_rows())

    big_file = tmp_path / 'big.log'
    big_file.write_text('\n'.join(f'row {i}' for i in range(1, 150)), encoding='utf-8', newline='\n')
    assert tp.main(['prune', str(big_file), '--ref-id', 'cli-log', '--store', str(cli_store), '--max-bytes', '300']) == 0
    out_prune = json.loads(capsys.readouterr().out)
    assert out_prune['pruned'] is True
    assert out_prune['preview_bytes'] <= 300

    assert tp.main(['recover-output', 'cli-log', '--store', str(cli_store), '--start-line', '10', '--end-line', '12']) == 0
    out_lines = json.loads(capsys.readouterr().out)
    assert out_lines['text'] == 'row 10\nrow 11\nrow 12'


def test_symlink_store_fails_closed(tmp_path):
    real_dir = tmp_path / 'real'
    real_dir.mkdir()
    link_dir = tmp_path / 'link'
    try:
        os.symlink(real_dir, link_dir, target_is_directory=True)
    except OSError:
        pytest.skip('OS does not permit symlink creation without elevated privileges')
    with pytest.raises(ValueError, match='symlink|reparse'):
        tp.project_table(_flat_rows(), ref_id='sym-test', store=link_dir)
