"""Offline unit tests for LAB-JUDGE-001 blind pack builder, HTML labeler, and judge calibration metrics."""
import json

import pytest

from relay import judge_calibration as jc


def _make_raw_pairs(n: int = 60) -> list[dict]:
    return [
        {
            'role': 'implementer',
            'pairing_kind': 'same_prompt_cross_route',
            'prompt': f'Implement task {i} cleanly without breaking invariants.',
            'left_text': f'Short crisp solution {i} written by claude-opus-5.5 with exact check.',
            'right_text': f'Very long verbose explanation {i} from gpt-6.1-sol ' + ('detail ' * 40),
            'left_meta': {'route': 'claude-opus-5-5-cli', 'session_id': f'l-{i}'},
            'right_meta': {'route': 'codex-cli-gpt-6-1-sol', 'session_id': f'r-{i}'},
        }
        for i in range(n)
    ]


def test_blind_pack_anonymizes_model_names_and_renders_offline_html():
    pack, reveal = jc.build_blind_pack(_make_raw_pairs(60), seed=123, max_pairs=60)
    assert pack['schema'] == jc.PACK_SCHEMA
    assert 'seed' not in pack  # keep assignment seed private in reveal_key only!
    assert pack['pair_count'] == 60
    assert reveal['pack_sha256'] == pack['pack_sha256']

    # Model/route identifiers must be scrubbed from blind text while preserved in reveal key.
    for item in pack['pairs']:
        assert 'claude' not in item['response_a'].lower()
        assert 'gpt' not in item['response_a'].lower()
        assert 'claude' not in item['response_b'].lower()
        assert 'gpt' not in item['response_b'].lower()
        assert '[REDACTED_MODEL]' in item['response_a'] or '[REDACTED_MODEL]' in item['response_b']

    # Randomization mixes swapped & unswapped slots.
    swaps = sum(v['swapped'] for v in reveal['pairs'].values())
    assert 15 <= swaps <= 45

    html_doc = jc.render_blind_labeler_html(pack)
    assert 'LAB-JUDGE-001 Blind Human Calibration' in html_doc
    assert 'http://' not in html_doc and 'https://' not in html_doc  # 100% offline zero-CDN HTML
    assert jc.LABELS_SCHEMA in html_doc


def test_evaluate_judge_calibration_kappa_position_verbosity_and_swap_bias():
    pack, _reveal = jc.build_blind_pack(_make_raw_pairs(60), seed=42, max_pairs=60)
    # Human prefers the shorter crisp answer on all 60 pairs.
    human = {
        'schema': jc.LABELS_SCHEMA,
        'pack_sha256': pack['pack_sha256'],
        'labels': [
            {
                'pair_id': p['pair_id'],
                'verdict': 'A_BETTER' if p['length_a_chars'] < p['length_b_chars'] else 'B_BETTER',
            }
            for p in pack['pairs']
        ],
    }

    # 1. Well-calibrated judge matching human on 54/60 pairs (kappa > 0.60, low bias) with consistent swapped order.
    inv = {'A_BETTER': 'B_BETTER', 'B_BETTER': 'A_BETTER', 'TIE': 'TIE', 'BOTH_BAD': 'BOTH_BAD'}
    good_preds = {}
    good_swapped = {}
    for i, row in enumerate(human['labels']):
        v = row['verdict'] if i < 54 else inv[row['verdict']]
        good_preds[row['pair_id']] = v
        good_swapped[row['pair_id']] = inv[v]
    rep_good = jc.evaluate_judge_calibration(pack, human, good_preds, swapped_judge_predictions=good_swapped)
    assert rep_good['verdict'] == 'CALIBRATED'
    assert rep_good['cohens_kappa'] >= 0.75
    assert rep_good['swap_flip_inconsistency'] == 0.0

    # 2. Verbosity-biased judge always picks the longer response -> MISCALIBRATED.
    verbose_preds = {
        p['pair_id']: ('A_BETTER' if p['length_a_chars'] > p['length_b_chars'] else 'B_BETTER')
        for p in pack['pairs']
    }
    rep_verb = jc.evaluate_judge_calibration(pack, human, verbose_preds)
    assert rep_verb['verdict'] == 'MISCALIBRATED_RECALIBRATE_OR_KEEP_HUMAN'
    assert rep_verb['verbosity_bias_delta'] == 1.0

    # 3. Position-biased judge always picks A_BETTER -> MISCALIBRATED.
    pos_preds = {p['pair_id']: 'A_BETTER' for p in pack['pairs']}
    rep_pos = jc.evaluate_judge_calibration(pack, human, pos_preds)
    assert rep_pos['position_bias_a_minus_b'] == 1.0
    assert rep_pos['verdict'] == 'MISCALIBRATED_RECALIBRATE_OR_KEEP_HUMAN'

    # 4. Under 50 human labels -> INSUFFICIENT_HUMAN_LABELS.
    small_human = {**human, 'labels': human['labels'][:20]}
    rep_small = jc.evaluate_judge_calibration(pack, small_human, good_preds)
    assert rep_small['verdict'] == 'INSUFFICIENT_HUMAN_LABELS'

    # 5. Mismatched pack_sha256 fails closed.
    with pytest.raises(ValueError, match='pack_sha256'):
        jc.evaluate_judge_calibration(pack, {**human, 'pack_sha256': '0' * 64}, good_preds)


def test_mine_blind_pairs_from_custody_read_only(tmp_path):
    for name, route, reply in (
        ('s1', 'claude-opus-5-5-cli', 'Answer from claude-opus-5.5: fixed parser bounds cleanly.'),
        ('s2', 'codex-cli-gpt-6-1-sol', 'Answer from gpt-6.1-sol: patched index check and verified.'),
    ):
        d = tmp_path / 'agent-sessions' / name
        d.mkdir(parents=True)
        (d / 'native-agent.json').write_text(json.dumps({
            'session_id': name, 'config': {'role': 'implementer'},
            'deployment': {'id': route},
            'instruction': 'Fix the boundary check in parser.py carefully.',
        }), encoding='utf-8')
        (d / 'journal.jsonl').write_text(json.dumps({
            'event': {'kind': 'terminal', 'output': reply},
        }) + '\n', encoding='utf-8')

    pack, reveal, summary = jc.mine_blind_pairs(storage=tmp_path, target_pairs=10, seed=9)
    assert summary['same_prompt_pairs'] == 1
    assert pack['pair_count'] == 1
    assert len(reveal['pairs']) == 1
