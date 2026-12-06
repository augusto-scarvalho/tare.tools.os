"""Offline tests for SKL-06 Corte B: opt-in semantic fallback invariants and 12 dev + 48 holdout eval suite."""
import json
from pathlib import Path

import pytest

from relay import managed_skills as managed
from relay import skill_bundles as bundles
from relay import skill_selector as selector
from relay import skill_selector_eval as eval_mod


def _adopt(tmp_path: Path, storage: Path, slug: str, name: str, desc: str, *, roles=None, triggers=None):
    src = tmp_path / f'src-{slug}'
    src.mkdir(parents=True, exist_ok=True)
    (src / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: {desc}\n---\n# {name}\n', encoding='utf-8')
    cap = bundles.capture_bundle(src, name=slug, storage_root=storage)
    managed.adopt_snapshot(slug, cap['snapshot_id'], allowed_roles=roles, storage_root=storage)
    if triggers:
        managed.set_triggers(slug, triggers, storage_root=storage)
    return cap


def test_semantic_fallback_is_opt_in_zero_call_when_lexical_selected_and_never_bypasses_eligibility(tmp_path):
    storage = tmp_path / 'storage'
    _adopt(tmp_path, storage, 'pxl-pixel-art', 'PXL Pixel Art',
           'Creates 2D pixel art sprites and tilesets.', roles=['implementer'], triggers=['pixel art'])
    _adopt(tmp_path, storage, 'sec-audit', 'Security Audit',
           'Audits OWASP vulnerabilities and SQL injection.', roles=['auditor'], triggers=['owasp audit'])

    calls = []

    def spy_ranker(query, cands):
        calls.append((query, [c['skill_id'] for c in cands]))
        return {'scores': {c['skill_id']: 0.9 for c in cands}, 'tokens': {'input': 50, 'output': 10}, 'cost_usd': 0.0002}

    # 1. Default semantic_fallback=False never calls ranker.
    r_default = selector.select_skills('Desenhar um personagem retro em 8bit.', role='implementer',
                                       storage_root=storage, semantic_ranker=spy_ranker)
    assert r_default['status'] == 'no_skill'
    assert r_default['fallback_used'] is False
    assert calls == []

    # 2. When lexical ALREADY selects, semantic_fallback=True still makes ZERO ranker calls.
    r_lex = selector.select_skills('Create a pixel art sprite.', role='implementer',
                                   storage_root=storage, semantic_fallback=True, semantic_ranker=spy_ranker)
    assert r_lex['status'] == 'selected' and r_lex['selected_ids'] == ['pxl-pixel-art']
    assert r_lex['fallback_used'] is False
    assert calls == []

    # 3. When lexical returns unavailable (cross-role match), semantic fallback NEVER promotes ineligible skill.
    r_unavail = selector.select_skills('Run an owasp audit for SQL injection.', role='implementer',
                                       storage_root=storage, semantic_fallback=True, semantic_ranker=spy_ranker)
    assert r_unavail['status'] == 'unavailable' and r_unavail['selected_ids'] == []
    assert r_unavail['fallback_used'] is False
    assert calls == []

    # 4. Paraphrase abstention triggers fallback ONLY over verified eligible candidates and tracks tokens/cost.
    r_fb = selector.select_skills('Desenhar um personagem retro em 8bit.', role='implementer',
                                  storage_root=storage, semantic_fallback=True, semantic_ranker=spy_ranker)
    assert r_fb['status'] == 'selected' and r_fb['selected_ids'] == ['pxl-pixel-art']
    assert r_fb['fallback_used'] is True
    assert r_fb['method'] == selector.SEMANTIC_FALLBACK_METHOD
    assert r_fb['fallback_tokens'] == {'input': 50, 'output': 10}
    assert r_fb['fallback_cost_usd'] == 0.0002
    assert calls == [('Desenhar um personagem retro em 8bit.', ['pxl-pixel-art'])]  # sec-audit excluded by role!


def test_semantic_ranker_fails_closed_on_unknown_or_out_of_range_scores(tmp_path):
    storage = tmp_path / 'storage'
    _adopt(tmp_path, storage, 'pxl-pixel-art', 'PXL Pixel Art',
           'Creates 2D pixel art sprites.', roles=['implementer'])

    def bad_id_ranker(_q, _c):
        return {'scores': {'ineligible-skill': 0.99}}

    def bad_score_ranker(_q, cands):
        return {'scores': {cands[0]['skill_id']: 1.5}}

    with pytest.raises(ValueError, match='unknown_or_ineligible_skill'):
        selector.select_skills('Desenhar um personagem 8bit.', role='implementer',
                               storage_root=storage, semantic_fallback=True, semantic_ranker=bad_id_ranker)

    with pytest.raises(ValueError, match='invalid_score'):
        selector.select_skills('Desenhar um personagem 8bit.', role='implementer',
                               storage_root=storage, semantic_fallback=True, semantic_ranker=bad_score_ranker)

    # safe=True preserves lexical abstention fail-closed without promoting anything AND charges failed ranker spend.
    def bad_id_with_spend(_q, cands):
        cands[0]['skill_id'] = 'ineligible-skill'  # attempt in-place mutation bypass!
        return {'scores': {'ineligible-skill': 0.99}, 'tokens': {'input': 33, 'output': 7}, 'cost_usd': 0.0001}

    safe_rec = selector.select_skills('Desenhar um personagem 8bit.', role='implementer',
                                      storage_root=storage, safe=True, semantic_fallback=True,
                                      semantic_ranker=bad_id_with_spend)
    assert safe_rec['status'] == 'no_skill' and safe_rec['selected_ids'] == []
    assert safe_rec['fallback_used'] is True
    assert safe_rec['fallback_tokens'] == {'input': 33, 'output': 7}
    assert safe_rec['fallback_cost_usd'] == 0.0001
    assert 'failed closed' in safe_rec['reason']


def test_skl06_corte_b_benchmark_12_dev_48_holdout_improves_recall_with_zero_fp_regression():
    report = eval_mod.run_benchmark()
    assert report['schema'] == eval_mod.SCHEMA
    assert report['authority_granted'] is False
    assert report['default_mode_changed'] is False
    assert report['split_integrity'] == {
        'dev_count': 12,
        'holdout_count': 48,
        'holdout_positive': 24,
        'holdout_negative_or_unavailable': 24,
        'leakage_free': True,
        'overlap_count': 0,
    }
    ha = report['holdout']['arm_a_lexical']
    hb = report['holdout']['arm_b_semantic_fallback']
    assert ha['ineligible_promotions'] == 0
    assert hb['ineligible_promotions'] == 0
    assert hb['false_positive_rate'] <= ha['false_positive_rate'] + eval_mod.MAX_FP_DELTA
    assert hb['positive_recall'] > ha['positive_recall']
    assert hb['exact_accuracy'] > ha['exact_accuracy']
    assert report['verdict'] == 'ADOPT_OPT_IN_FALLBACK'

    md = eval_mod.render_markdown(report)
    assert 'SKL-06 Corte B' in md and 'ADOPT_OPT_IN_FALLBACK' in md
