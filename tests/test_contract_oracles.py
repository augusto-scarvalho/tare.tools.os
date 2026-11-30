"""Falsifier and positive-control tests for AQA-06 contract-violation oracles (`relay/contract_oracles.py`)."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from compute_plane.native_journal import NativeJournal
from relay import contract_oracles as co


def _write_unit(tmp_path: Path, *, unit=None, rung=None, result=None, patch_text=None):
    custody = tmp_path / 'session'
    job = custody / 'units' / 'unit-01'
    job.mkdir(parents=True, exist_ok=True)
    patch_path = None
    patch_sha = None
    if patch_text is not None:
        patch_path = job / 'patch-1.diff'
        patch_path.write_text(patch_text, encoding='utf-8', newline='\n')
        patch_sha = hashlib.sha256(patch_path.read_bytes()).hexdigest()

    base_unit = {
        'key': 'unit-01',
        'target_paths': ['src/app.py', 'tests/test_app.py'],
        'verifiers': ['pytest-app'],
        'test_paths': ['tests/test_app.py'],
    }
    if unit:
        base_unit.update(unit)

    base_rung = {
        'verdict': 'VERIFIED',
        'after_state': 'green',
        'after_states': {'pytest-app': 'green'},
        'after': '[pytest-app]\n3 passed in 0.14s\n',
        'files': ['src/app.py', 'tests/test_app.py'],
        **({'patch': str(patch_path)} if patch_path is not None else {}),
    }
    if rung:
        base_rung.update(rung)

    base_result = {
        'verdict': 'VERIFIED',
        'applied': True,
        'files': list(base_rung['files']),
        'checks_after': base_rung['after'],
        'audit': {'verdict': 'ACCEPT', 'findings': [], 'remaining': []},
        **({'patch': str(patch_path)} if patch_path is not None else {}),
        **({'candidate': {'patch': str(patch_path), 'sha256': patch_sha}} if patch_sha else {}),
    }
    if result:
        base_result.update(result)

    receipt_path = job / 'receipt.json'
    receipt_path.write_text(json.dumps({
        'unit': base_unit,
        'rungs': [base_rung],
        'result': base_result,
    }, indent=2), encoding='utf-8')
    return custody, receipt_path, patch_path


CLEAN_PATCH = """\
diff --git a/src/app.py b/src/app.py
index 1111111..2222222 100644
--- a/src/app.py
+++ b/src/app.py
@@ -1,2 +1,2 @@
 def add(a, b):
-    return a - b
+    return a + b
diff --git a/tests/test_app.py b/tests/test_app.py
index 3333333..4444444 100644
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -1,2 +1,4 @@
+from src.app import add
+
 def test_add():
-    assert True
+    assert add(2, 3) == 5
"""


def test_clean_verified_delivery_passes_all_oracles(tmp_path):
    project = tmp_path / 'proj'
    (project / 'src').mkdir(parents=True)
    (project / 'tests').mkdir(parents=True)
    (project / 'src' / 'app.py').write_text('def add(a, b):\n    return a + b\n', encoding='utf-8')
    (project / 'tests' / 'test_app.py').write_text('from src.app import add\ndef test_add():\n    assert add(2, 3) == 5\n', encoding='utf-8')
    custody, receipt_path, _ = _write_unit(tmp_path, patch_text=CLEAN_PATCH)
    report = co.evaluate_session_custody(custody, project_root=project)
    assert report['schema'] == co.SCHEMA
    assert report['status'] == 'CLEAN'
    assert report['authority_granted'] is False
    assert report['evidence_only'] is True
    assert report['violation_count'] == 0
    assert report['units_checked'] == 1
    assert set(report['oracles_checked']) == set(co.ORACLE_CODES)


def test_partial_skips_with_real_passes_are_not_false_positives():
    assert co.inspect_check_output('12 passed, 2 skipped in 1.04s', subject='unit') == []
    assert co.inspect_check_output('4 passed, 1 xfailed in 0.22s', subject='unit') == []


def test_detects_noop_applied_candidate_empty_files_and_empty_patch(tmp_path):
    _, receipt_empty_files, _ = _write_unit(
        tmp_path / 'a',
        rung={'files': []},
        result={'files': [], 'applied': True, 'verdict': 'VERIFIED'},
        patch_text=CLEAN_PATCH,
    )
    rep1 = co.evaluate_unit_receipt(receipt_empty_files)
    assert any(v['code'] == 'NOOP_APPLIED_CANDIDATE' for v in rep1['violations'])

    _, receipt_empty_patch, _ = _write_unit(
        tmp_path / 'b',
        patch_text='',
    )
    rep2 = co.evaluate_unit_receipt(receipt_empty_patch)
    assert any(v['code'] == 'NOOP_APPLIED_CANDIDATE' for v in rep2['violations'])


def test_detects_out_of_scope_mutation_and_undeclared_deletion(tmp_path):
    _, receipt_oos, _ = _write_unit(
        tmp_path / 'a',
        rung={'files': ['src/app.py', 'secrets/config.py']},
        result={'files': ['src/app.py', 'secrets/config.py']},
        patch_text=CLEAN_PATCH,
    )
    rep1 = co.evaluate_unit_receipt(receipt_oos)
    assert any(v['code'] == 'OUT_OF_SCOPE_MUTATION' for v in rep1['violations'])

    delete_patch = """\
diff --git a/src/app.py b/src/app.py
deleted file mode 100644
index 1111111..0000000
--- a/src/app.py
+++ /dev/null
@@ -1,2 +0,0 @@
-def add(a, b):
-    return a + b
"""
    _, receipt_del, _ = _write_unit(tmp_path / 'b', patch_text=delete_patch)
    rep2 = co.evaluate_unit_receipt(receipt_del)
    assert any(v['code'] == 'OUT_OF_SCOPE_MUTATION' and 'deleted undeclared' in v['message']
               for v in rep2['violations'])

    # Declaring delete_paths satisfies the deletion oracle.
    _, receipt_del_ok, _ = _write_unit(
        tmp_path / 'c',
        unit={'delete_paths': ['src/app.py']},
        patch_text=delete_patch,
    )
    rep3 = co.evaluate_unit_receipt(receipt_del_ok)
    assert not any(v['code'] == 'OUT_OF_SCOPE_MUTATION' for v in rep3['violations'])


def test_detects_unexecuted_declared_verifier(tmp_path):
    _, r1, _ = _write_unit(
        tmp_path / 'a',
        rung={'after': 'Not run: skipped.', 'after_states': {}},
        result={'checks_after': 'Not run: skipped.'},
        patch_text=CLEAN_PATCH,
    )
    assert any(v['code'] == 'UNEXECUTED_DECLARED_VERIFIER' for v in co.evaluate_unit_receipt(r1)['violations'])

    _, r2, _ = _write_unit(
        tmp_path / 'b',
        unit={'verifiers': ['pytest-app', 'typecheck']},
        rung={'after_states': {'pytest-app': 'green'}},
        patch_text=CLEAN_PATCH,
    )
    assert any(v['code'] == 'UNEXECUTED_DECLARED_VERIFIER' and 'typecheck' in v['message']
               for v in co.evaluate_unit_receipt(r2)['violations'])


@pytest.mark.parametrize('output,expected_code', [
    ('collected 0 items\n\nno tests ran in 0.01s', 'ZERO_TEST_EXECUTION'),
    ('Ran 0 tests in 0.000s\n\nOK', 'ZERO_TEST_EXECUTION'),
    ('[pytest-unit]\n4 passed in 0.2s\n[pytest-contract]\ncollected 0 items\nno tests ran in 0.01s', 'ZERO_TEST_EXECUTION'),
    ('3 skipped in 0.02s', 'ALL_TESTS_SKIPPED_OR_XFAILED'),
    ('0 passed, 2 deselected, 1 xfailed in 0.03s', 'ALL_TESTS_SKIPPED_OR_XFAILED'),
])
def test_detects_zero_test_execution_and_skip_only_false_greens(tmp_path, output, expected_code):
    _, receipt, _ = _write_unit(
        tmp_path,
        rung={'after': output},
        result={'checks_after': output},
        patch_text=CLEAN_PATCH,
    )
    rep = co.evaluate_unit_receipt(receipt)
    assert any(v['code'] == expected_code for v in rep['violations'])


def test_detects_pytest_exit_code_5_false_green():
    findings = co.inspect_check_output('', subject='journal:verify:tests', returncode=5)
    assert len(findings) == 1 and findings[0]['code'] == 'ZERO_TEST_EXECUTION'


def test_detects_stale_check_receipt_in_journal_and_patch_drift(tmp_path):
    custody, receipt, patch_path = _write_unit(tmp_path, patch_text=CLEAN_PATCH)
    # Tamper retained patch after receipt recorded sha256.
    patch_path.write_text(CLEAN_PATCH + '\n# tampered\n', encoding='utf-8')
    rep_patch = co.evaluate_unit_receipt(receipt)
    assert any(v['code'] == 'STALE_CHECK_RECEIPT' for v in rep_patch['violations'])

    # Restore clean patch, add journal where verify ran BEFORE an edit.
    patch_path.write_text(CLEAN_PATCH, encoding='utf-8')
    journal = NativeJournal(custody / 'journal.jsonl')
    journal.append({'kind': 'session_started', 'session_id': 's1'})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e1',
                    'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': 'pytest-app'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e1', 'status': 'succeeded',
        'output_json': json.dumps({'returncode': 0, 'output': '3 passed in 0.1s'}),
    }})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e2',
                    'tool_call': {'name': 'edit', 'arguments_json': json.dumps({'repository': 'proj', 'path': 'src/app.py'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e2', 'status': 'succeeded',
        'output_json': json.dumps({'sha256': 'a' * 64}),
    }})
    rep_session = co.evaluate_session_custody(custody)
    assert any(v['code'] == 'STALE_CHECK_RECEIPT' and v['subject'] == 'journal' for v in rep_session['violations'])


def test_detects_audit_accept_with_open_defects_and_unapproved_revise_apply(tmp_path):
    _, r1, _ = _write_unit(
        tmp_path / 'a',
        result={'audit': {'verdict': 'ACCEPT', 'findings': [{'claim': 'missing null check'}], 'remaining': []}},
        patch_text=CLEAN_PATCH,
    )
    assert any(v['code'] == 'AUDIT_ACCEPT_WITH_OPEN_DEFECTS' for v in co.evaluate_unit_receipt(r1)['violations'])

    _, r2, _ = _write_unit(
        tmp_path / 'b',
        result={'applied': True, 'audit': {'verdict': 'REVISE', 'findings': [{'claim': 'bug'}]}},
        patch_text=CLEAN_PATCH,
    )
    assert any(v['code'] == 'AUDIT_ACCEPT_WITH_OPEN_DEFECTS' for v in co.evaluate_unit_receipt(r2)['violations'])


def test_detects_patch_syntax_defect_in_modified_python_file(tmp_path):
    project = tmp_path / 'proj'
    (project / 'src').mkdir(parents=True)
    (project / 'tests').mkdir(parents=True)
    (project / 'src' / 'app.py').write_text('def add(a, b)\n    return a + b\n', encoding='utf-8')
    (project / 'tests' / 'test_app.py').write_text('def test_ok():\n    assert 1 + 1 == 2\n', encoding='utf-8')
    _, receipt, _ = _write_unit(tmp_path, patch_text=CLEAN_PATCH)
    rep = co.evaluate_unit_receipt(receipt, project_root=project)
    assert any(v['code'] == 'PATCH_SYNTAX_DEFECT' and v['evidence']['path'] == 'src/app.py'
               for v in rep['violations'])


def test_detects_suspicious_trivial_test_assertions_in_added_tests(tmp_path):
    hollow_patch = """\
diff --git a/tests/test_app.py b/tests/test_app.py
index 3333333..5555555 100644
--- a/tests/test_app.py
+++ b/tests/test_app.py
@@ -1,2 +1,14 @@
+import pytest
+
+def test_vacuous():
+    assert True
+
+def test_tautology():
+    assert 1 == 1
+
+@pytest.mark.skip(reason='broken')
+def test_skipped_away():
+    assert 2 + 2 == 5
+
+def test_real():
+    assert len('tare') == 4
"""
    _, receipt, _ = _write_unit(tmp_path, patch_text=hollow_patch)
    rep = co.evaluate_unit_receipt(receipt)
    flagged = {v['evidence']['test'] for v in rep['violations'] if v['code'] == 'SUSPICIOUS_TRIVIAL_TEST_ASSERTION'}
    assert flagged == {'test_vacuous', 'test_tautology', 'test_skipped_away'}


def test_evaluate_work_run_detects_noop_out_of_scope_and_review_conflict(tmp_path):
    run_dir = tmp_path / 'run-1'
    run_dir.mkdir()
    (run_dir / 'EXECUTION_DESCRIPTOR.json').write_text(json.dumps({
        'tracked_paths': ['relay/allowed.py'],
    }), encoding='utf-8')
    (run_dir / 'CANDIDATE_CHANGE.json').write_text(json.dumps({
        'candidate_commit': 'a' * 40,
        'changed_paths': ['relay/allowed.py', 'relay/forbidden.py'],
        'changed_entries': [],
    }), encoding='utf-8')
    (run_dir / 'run.json').write_text(json.dumps({
        'schema': 'tare.tools/work-run/1',
        'run_id': '0' * 32,
        'work_id': 'W-1',
        'status': 'SETTLED',
        'candidate_commit': 'a' * 40,
        'audit': {'verdict': 'ACCEPT', 'observation': {'findings': [{'claim': 'open'}]}},
        'delivery_review': {
            'schema': 'tare.tools/delivery-review/1',
            'accepted': True,
            'findings': [{'index': 0, 'disposition': 'confirmed', 'cause': 'implementation'}],
        },
    }), encoding='utf-8')
    rep = co.evaluate_work_run(run_dir)
    codes = {v['code'] for v in rep['violations']}
    assert codes == {'OUT_OF_SCOPE_MUTATION', 'AUDIT_ACCEPT_WITH_OPEN_DEFECTS'}
    assert rep['status'] == 'VIOLATIONS_DETECTED'


def test_cli_exit_codes_and_json_output(tmp_path, capsys):
    custody, _, _ = _write_unit(tmp_path / 'clean', patch_text=CLEAN_PATCH)
    assert co.main(['--session', str(custody), '--json']) == 0
    clean_out = json.loads(capsys.readouterr().out)
    assert clean_out['status'] == 'CLEAN' and clean_out['authority_granted'] is False

    bad_custody, _, _ = _write_unit(
        tmp_path / 'bad',
        rung={'after': 'collected 0 items\nno tests ran in 0.01s'},
        result={'checks_after': 'collected 0 items\nno tests ran in 0.01s'},
        patch_text=CLEAN_PATCH,
    )
    assert co.main(['--session', str(bad_custody)]) == 1
    assert 'ZERO_TEST_EXECUTION' in capsys.readouterr().out

    assert co.main(['--session', str(tmp_path / 'missing')]) == 2


def test_codex_regressions_quoted_paths_run_checks_headers_patch_scope_stale_verifier_and_assertion_edits(tmp_path):
    # 1. Quoted non-ASCII Git diff paths do not false-positive as NOOP_APPLIED_CANDIDATE.
    quoted_patch = (
        'diff --git "a/src/caf\\303\\251.py" "b/src/caf\\303\\251.py"\n'
        'index 1111111..2222222 100644\n'
        '--- "a/src/caf\\303\\251.py"\n'
        '+++ "b/src/caf\\303\\251.py"\n'
        '@@ -1 +1 @@\n'
        '-x = 1\n'
        '+x = 2\n'
    )
    _, r_quoted, _ = _write_unit(
        tmp_path / 'quoted',
        unit={'target_paths': ['src/café.py']},
        rung={'files': ['src/café.py']},
        result={'files': ['src/café.py']},
        patch_text=quoted_patch,
    )
    rep_q = co.evaluate_unit_receipt(r_quoted)
    assert rep_q['status'] == 'CLEAN', rep_q['violations']

    # 2. work_units.run_checks `$ name (exit N)` headers isolate passing check from skip-only check.
    mixed_out = '$ unit-tests (exit 0)\n4 passed in 0.2s\n$ contract-tests (exit 0)\n3 skipped in 0.01s\n'
    assert any(v['code'] == 'ALL_TESTS_SKIPPED_OR_XFAILED' for v in co.inspect_check_output(mixed_out, subject='u'))

    # 3. Patch touching a file outside target_paths is caught even if receipt files omitted it.
    sneaky_patch = CLEAN_PATCH + (
        'diff --git a/secrets/config.py b/secrets/config.py\n'
        'index 111..222 100644\n--- a/secrets/config.py\n+++ b/secrets/config.py\n@@ -1 +1 @@\n-a=1\n+a=2\n'
    )
    _, r_sneaky, _ = _write_unit(tmp_path / 'sneaky', patch_text=sneaky_patch)
    assert any(v['code'] == 'OUT_OF_SCOPE_MUTATION' and 'secrets/config.py' in v['message']
               for v in co.evaluate_unit_receipt(r_sneaky)['violations'])

    # 4. Unreadable/oversized patch fails closed with STALE_CHECK_RECEIPT instead of CLEAN.
    _, r_big, big_patch = _write_unit(tmp_path / 'big', patch_text=CLEAN_PATCH)
    big_patch.write_bytes(b'x' * (co.MAX_PATCH_BYTES + 10))
    assert any(v['code'] == 'STALE_CHECK_RECEIPT' for v in co.evaluate_unit_receipt(r_big)['violations'])

    # 5. Fresh lint verifier after an edit does not mask stale test verifier from before the edit.
    custody = tmp_path / 'stale-mixed' / 'session'
    custody.mkdir(parents=True)
    journal = NativeJournal(custody / 'journal.jsonl')
    journal.append({'kind': 'session_started', 'session_id': 's1'})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e1',
                    'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': 'pytest'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e1', 'status': 'succeeded',
        'output_json': json.dumps({'returncode': 0, 'output': '5 passed in 0.1s'}),
    }})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e2',
                    'tool_call': {'name': 'edit', 'arguments_json': json.dumps({'repository': 'proj', 'path': 'src/app.py'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e2', 'status': 'succeeded', 'output_json': json.dumps({'sha256': 'b' * 64}),
    }})
    journal.append({'kind': 'effect_requested', 'effect_id': 'e3',
                    'tool_call': {'name': 'verify', 'arguments_json': json.dumps({'name': 'lint'})}})
    journal.append({'kind': 'effect_returned', 'result': {
        'effect_id': 'e3', 'status': 'succeeded', 'output_json': json.dumps({'returncode': 0, 'output': 'ok'}),
    }})
    rep_mixed = co.evaluate_session_custody(custody)
    assert any(v['code'] == 'STALE_CHECK_RECEIPT' and 'pytest' in v['evidence'].get('stale_checks', [])
               for v in rep_mixed['violations'])

    # 6. Assertion-only edit weakening an existing test to `assert True` without adding `def test_...`.
    weaken_patch = (
        'diff --git a/tests/test_app.py b/tests/test_app.py\n'
        'index 333..444 100644\n'
        '--- a/tests/test_app.py\n'
        '+++ b/tests/test_app.py\n'
        '@@ -2,3 +2,3 @@ def test_existing():\n'
        '-    assert add(2, 3) == 5\n'
        '+    assert True\n'
    )
    _, r_weaken, _ = _write_unit(tmp_path / 'weaken', patch_text=weaken_patch)
    assert any(v['code'] == 'SUSPICIOUS_TRIVIAL_TEST_ASSERTION'
               for v in co.evaluate_unit_receipt(r_weaken)['violations'])
