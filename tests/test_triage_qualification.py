"""Offline deterministic tests for AQA-04 / DEC-04 shadow triage qualification."""
import json
from pathlib import Path

from compute_plane.native_journal import save_json
from relay import triage_qualification as tq


def _seed_storage(tmp_path: Path):
    sess = tmp_path / 'agent-sessions' / 'sess-0001'
    # Unit receipt showing relay/app.py was later applied.
    u1 = sess / 'units' / 'u1'
    u1.mkdir(parents=True)
    save_json(u1 / 'receipt.json', {
        'unit': {'key': 'u1', 'target_paths': ['relay/app.py']},
        'result': {'verdict': 'VERIFIED', 'applied': True, 'files': ['relay/app.py']},
    })

    # Review 1: 2 findings (small diff on relay/app.py + huge diff on relay/big.py).
    r1 = sess / 'reviews' / 'rev-0001'
    (r1 / 'input').mkdir(parents=True)
    diff_small = (
        'diff --git a/relay/app.py b/relay/app.py\n'
        '--- a/relay/app.py\n'
        '+++ b/relay/app.py\n'
        '@@ -1,2 +1,2 @@\n'
        '-x = 1\n'
        '+x = 2\n'
    )
    diff_big = (
        'diff --git a/relay/big.py b/relay/big.py\n'
        '--- a/relay/big.py\n'
        '+++ b/relay/big.py\n'
        '@@ -1,2 +1,200 @@\n'
        + ('+line = "padding payload for overflow test"\n' * 250)
    )
    (r1 / 'input' / 'diff.patch').write_text(diff_small + diff_big, encoding='utf-8')
    save_json(r1 / 'input' / 'request.json', {
        'objective': 'Update app value and big module',
        'latest_user_instruction': 'Keep behavior safe.',
        'criteria': ['Criterion 1: x must equal 2.', 'Criterion 2: big module stays valid.'],
        'changed_files': ['relay/app.py', 'relay/big.py'],
    })
    save_json(r1 / 'receipt.json', {
        'status': 'FINISHED',
        'result': {
            'verdict': 'REVISE',
            'findings': [
                {
                    'claim': 'Criterion 1: missing edge guard in relay/app.py:2.',
                    'paths': ['relay/app.py'],
                    'repeated': False,
                },
                {
                    'claim': 'Criterion 2: huge diff finding in relay/big.py:10.',
                    'paths': ['relay/big.py'],
                    'repeated': True,
                },
            ],
        },
    })

    # Review 2: single finding whose diff fits in full_diff (small diff, never applied).
    sess2 = tmp_path / 'agent-sessions' / 'sess-0002'
    r2 = sess2 / 'reviews' / 'rev-0002'
    (r2 / 'input').mkdir(parents=True)
    (r2 / 'input' / 'diff.patch').write_text(diff_small, encoding='utf-8')
    save_json(r2 / 'input' / 'request.json', {
        'objective': 'Polish style',
        'latest_user_instruction': 'Fix x',
        'criteria': ['x == 2'],
        'changed_files': ['relay/app.py'],
    })
    save_json(r2 / 'receipt.json', {
        'status': 'FINISHED',
        'result': {
            'verdict': 'REVISE',
            'findings': [
                {
                    'claim': 'Optional naming preference in relay/app.py:2.',
                    'paths': ['relay/app.py'],
                    'repeated': True,
                },
            ],
        },
    })

    # Review 3: ACCEPT review must be ignored by extract_revise_findings.
    r3 = sess2 / 'reviews' / 'rev-0003'
    (r3 / 'input').mkdir(parents=True)
    (r3 / 'input' / 'diff.patch').write_text(diff_small, encoding='utf-8')
    save_json(r3 / 'input' / 'request.json', {'objective': 'Ok', 'criteria': ['ok'], 'changed_files': ['relay/app.py']})
    save_json(r3 / 'receipt.json', {'status': 'FINISHED', 'result': {'verdict': 'ACCEPT', 'findings': []}})
    return tmp_path


def test_slice_unified_diff_selects_complete_matching_file_without_clipping():
    patch = (
        'diff --git a/relay/a.py b/relay/a.py\n@@ -1 +1 @@\n-1\n+2\n'
        'diff --git a/relay/b.py b/relay/b.py\n@@ -1 +1 @@\n-3\n+4\n'
    )
    sliced, matched = tq.slice_unified_diff(patch, ['relay/b.py'])
    assert matched == ['relay/b.py']
    assert 'relay/b.py' in sliced and 'relay/a.py' not in sliced
    assert '-3\n+4\n' in sliced


def test_extract_and_dry_run_census_measure_full_vs_scoped_8kib_eligibility(tmp_path):
    storage = _seed_storage(tmp_path)
    cases, warnings = tq.extract_revise_findings(storage)
    assert warnings == []
    assert len(cases) == 3

    # Finding 0 (relay/app.py inside huge multi-file diff): fails full_diff (>8 KiB), fits scoped_diff!
    f0 = next(c for c in cases if c['review_id'] == 'rev-0001' and c['finding_index'] == 0)
    assert f0['full_diff_fits'] is False and f0['full_diff_error'] == 'ASSESSMENT_INPUT_OVERFLOW'
    assert f0['scoped_diff_fits'] is True
    assert f0['historical_outcome'] == 'applied_later'

    # Finding 1 (relay/big.py): overflows even scoped_diff -> must abstain, never clip hunks!
    f1 = next(c for c in cases if c['review_id'] == 'rev-0001' and c['finding_index'] == 1)
    assert f1['scoped_diff_fits'] is False and f1['scoped_diff_error'] == 'ASSESSMENT_INPUT_OVERFLOW'

    # Finding 2 (rev-0002): fits both full_diff and scoped_diff.
    f2 = next(c for c in cases if c['review_id'] == 'rev-0002')
    assert f2['full_diff_fits'] is True and f2['scoped_diff_fits'] is True
    assert f2['historical_outcome'] == 'never_applied'

    census = tq.evaluate_shadow(cases, assessor=None, diff_mode='scoped')
    assert census['schema'] == tq.SCHEMA
    assert census['authority_granted'] is False
    assert census['evidence_only'] is True
    assert census['storage_written'] is False
    assert census['mode'] == 'dry_run_census'
    assert census['corpus'] == {
        'revise_reviews': 2,
        'findings_total': 3,
        'full_diff_eligible': 1,
        'scoped_diff_eligible': 2,
        'full_diff_overflow': 2,
        'scoped_diff_overflow': 1,
    }
    assert census['recommendation'] == 'DRY_RUN_CENSUS_ONLY'


def test_evaluate_shadow_computes_threshold_consequences_and_adjudication_checklist(tmp_path, capsys):
    storage = _seed_storage(tmp_path)
    cases, _ = tq.extract_revise_findings(storage)

    def fake_assessor(packet):
        state = json.loads(packet['state'])
        if 'Optional naming preference' in state['audit_finding']:
            return {
                'choice': 'residual',
                'probabilities': {'material': 0.06, 'residual': 0.94},
                'usage': {'input_tokens': 300, 'output_tokens': 1},
                'model_identity': {'model': 'qwen38-gsq'},
            }
        return {
            'choice': 'material',
            'probabilities': {'material': 0.92, 'residual': 0.08},
            'usage': {'input_tokens': 450, 'output_tokens': 1},
            'model_identity': {'model': 'qwen38-gsq'},
        }

    report = tq.evaluate_shadow(cases, assessor=fake_assessor, diff_mode='scoped', judge_label='local:qwen38-gsq')
    assert report['mode'] == 'shadow_replay'
    assert report['authority_granted'] is False
    assert report['execution']['scored'] == 2
    assert report['execution']['abstained_overflow'] == 1
    assert report['execution']['failures'] == 0
    assert report['execution']['total_input_tokens'] == 750

    # @0.90: rev-0002's sole finding is demoted (p_res=0.94) -> 1 review fully cleared + flagged as repeated_demoted.
    at90 = report['by_threshold']['0.90']
    assert at90['demoted_findings'] == 1
    assert at90['kept_findings'] == 2
    assert at90['reviews_fully_cleared'] == 1
    assert at90['reviews_partially_trimmed'] == 0
    assert at90['repeated_findings_demoted'] == 1
    assert at90['demoted_in_later_applied_units'] == 0

    # @0.95: 0.94 < 0.95 -> zero demotions!
    assert report['by_threshold']['0.95']['demoted_findings'] == 0
    assert report['by_threshold']['0.95']['reviews_fully_cleared'] == 0

    assert len(report['adjudication_checklist']) == 1
    assert 'Optional naming preference' in report['adjudication_checklist'][0]['claim']
    assert report['recommendation'] == 'HUMAN_ADJUDICATION_REQUIRED_BEFORE_ANY_OPT_IN'

    rendered = tq.render_report(report)
    assert 'Adjudication checklist (@0.90, 1 items)' in rendered
    assert tq.main(['--storage', str(storage), '--json']) == 0
    cli_out = json.loads(capsys.readouterr().out)
    assert cli_out['mode'] == 'dry_run_census'
    assert cli_out['corpus']['findings_total'] == 3


def test_codex_review_regressions_quoted_git_paths_limit_clearing_and_symlink_input(tmp_path, monkeypatch):
    # 1. Git C-quoted accented filename is parsed cleanly and never attached to the preceding file.
    patch = (
        'diff --git a/relay/a.py b/relay/a.py\n@@ -1 +1 @@\n-1\n+2\n'
        'diff --git "a/docs/revis\\303\\243o.md" "b/docs/revis\\303\\243o.md"\n@@ -1 +1 @@\n-velho\n+novo\n'
    )
    sliced_a, matched_a = tq.slice_unified_diff(patch, ['relay/a.py'])
    assert matched_a == ['relay/a.py'] and 'revis' not in sliced_a
    sliced_doc, matched_doc = tq.slice_unified_diff(patch, ['docs/revisão.md'])
    assert matched_doc == ['docs/revisão.md'] and '+novo\n' in sliced_doc and 'relay/a.py' not in sliced_doc

    # 2. --limit=1 on a 2-finding review never reports reviews_fully_cleared=1 even if finding 0 is demoted.
    storage = _seed_storage(tmp_path)
    limited_cases, _ = tq.extract_revise_findings(storage, limit=1)
    assert len(limited_cases) == 1 and limited_cases[0]['review_finding_count'] == 2
    demote_all = lambda _pkt: {
        'choice': 'residual',
        'probabilities': {'material': 0.02, 'residual': 0.98},
        'usage': {'input_tokens': 100, 'output_tokens': 1},
        'model_identity': {'model': 'qwen38-gsq'},
    }
    rep_lim = tq.evaluate_shadow(limited_cases, assessor=demote_all, diff_mode='scoped')
    assert rep_lim['by_threshold']['0.90']['demoted_findings'] == 1
    assert rep_lim['by_threshold']['0.90']['reviews_fully_cleared'] == 0
    assert rep_lim['by_threshold']['0.90']['reviews_partially_trimmed'] == 1

    # 3. Symlinked reviews/<id>/input directory is refused with a warning before reading files inside.
    real_is_link = tq._is_link
    monkeypatch.setattr(tq, '_is_link', lambda p: True if p.name == 'input' else real_is_link(p))
    blocked_cases, blocked_warnings = tq.extract_revise_findings(storage)
    assert blocked_cases == []
    assert any('Refusing symlink review input directory' in w for w in blocked_warnings)


def test_tail_user_instruction_after_1600_chars_is_preserved_or_excluded_within_8kib(tmp_path):
    tail_req = 'tem que funcionar no Windows sem admin'
    diff_small = (
        'diff --git a/relay/app.py b/relay/app.py\n'
        '--- a/relay/app.py\n'
        '+++ b/relay/app.py\n'
        '@@ -1,2 +1,2 @@\n'
        '-run_privileged()\n'
        '+run_with_uac()\n'
    )

    def _seed_review(rev_name: str, req_payload: dict, *, user_msgs_file=None):
        rev = tmp_path / 'agent-sessions' / 'sess-tail' / 'reviews' / rev_name
        (rev / 'input').mkdir(parents=True)
        (rev / 'input' / 'diff.patch').write_text(diff_small, encoding='utf-8')
        save_json(rev / 'input' / 'request.json', req_payload)
        if user_msgs_file is not None:
            save_json(rev / 'input' / 'user_instructions.json', user_msgs_file)
        save_json(rev / 'receipt.json', {
            'status': 'FINISHED',
            'result': {
                'verdict': 'REVISE',
                'findings': [{
                    'claim': 'relay/app.py:2 requires elevation via run_with_uac().',
                    'paths': ['relay/app.py'],
                    'repeated': False,
                }],
            },
        })

    # Case 1: decisive requirement after char 1,600 (not repeated in criteria), fits within 8 KiB -> preserved verbatim.
    long_ok = ('contexto inicial ' * 100) + tail_req
    assert len(long_ok) > 1650
    _seed_review('rev-tail-fits', {
        'objective': 'Adjust app runner',
        'latest_user_instruction': long_ok,
        'criteria': ['Criterion 1: keep app runner clean.'],
        'changed_files': ['relay/app.py'],
    })

    # Case 2: huge instruction (>8 KiB) with tail requirement -> must abstain with overflow, never silently clip.
    long_overflow = ('bloco extenso de especificacao ' * 280) + tail_req
    assert len(long_overflow.encode('utf-8')) > 8192
    _seed_review('rev-tail-overflow', {
        'objective': 'Adjust app runner',
        'latest_user_instruction': long_overflow,
        'criteria': ['Criterion 1: keep app runner clean.'],
        'changed_files': ['relay/app.py'],
    })

    # Case 3: pre-truncated request.json with no sibling attachment -> excluded as incomplete context.
    _seed_review('rev-pretruncated-missing', {
        'objective': 'Adjust app runner',
        'latest_user_instruction': 'truncated head...',
        'latest_user_instruction_truncated': True,
        'criteria': ['Criterion 1: keep app runner clean.'],
        'changed_files': ['relay/app.py'],
    })

    # Case 4: pre-truncated request.json WITH sibling user_instructions.json -> recovers tail requirement verbatim.
    _seed_review(
        'rev-pretruncated-recovered',
        {
            'objective': 'Adjust app runner',
            'latest_user_instruction': 'truncated head...',
            'latest_user_instruction_truncated': True,
            'latest_user_instruction_ref': {'path': 'user_instructions.json'},
            'criteria': ['Criterion 1: keep app runner clean.'],
            'changed_files': ['relay/app.py'],
        },
        user_msgs_file=['earlier turn', long_ok],
    )

    cases, warnings = tq.extract_revise_findings(tmp_path)
    assert warnings == []
    assert len(cases) == 4

    seen_states: list[str] = []

    def simulated_judge(packet):
        assert len(json.dumps(packet, ensure_ascii=False).encode('utf-8')) <= 8192
        state = json.loads(packet['state'])
        seen_states.append(state['user_request'])
        is_mat = tail_req in state['user_request']
        return {
            'choice': 'material' if is_mat else 'residual',
            'probabilities': {'material': 0.96, 'residual': 0.04} if is_mat else {'material': 0.05, 'residual': 0.95},
            'usage': {'input_tokens': 250, 'output_tokens': 1},
            'model_identity': {'model': 'simulated-judge'},
        }

    report = tq.evaluate_shadow(cases, assessor=simulated_judge, diff_mode='scoped', judge_label='simulated')
    by_rev = {item['review_id']: item for item in report['items']}

    # Cases 1 & 4 preserved the tail requirement within 8 KiB and scored material.
    assert by_rev['rev-tail-fits']['eligible'] is True
    assert by_rev['rev-tail-fits']['packet_bytes'] <= 8192
    assert by_rev['rev-tail-fits']['choice'] == 'material'
    assert by_rev['rev-pretruncated-recovered']['eligible'] is True
    assert by_rev['rev-pretruncated-recovered']['packet_bytes'] <= 8192
    assert by_rev['rev-pretruncated-recovered']['choice'] == 'material'

    # Cases 2 & 3 were excluded from scoring rather than scored with clipped/incomplete context.
    assert by_rev['rev-tail-overflow']['eligible'] is False
    assert by_rev['rev-tail-overflow']['abstained_reason'] == 'ASSESSMENT_INPUT_OVERFLOW'
    assert by_rev['rev-tail-overflow']['choice'] is None
    assert by_rev['rev-pretruncated-missing']['eligible'] is False
    assert by_rev['rev-pretruncated-missing']['abstained_reason'] == 'INCOMPLETE_USER_INSTRUCTION_CONTEXT'
    assert by_rev['rev-pretruncated-missing']['choice'] is None

    assert len(seen_states) == 2
    assert all(tail_req in s for s in seen_states)
