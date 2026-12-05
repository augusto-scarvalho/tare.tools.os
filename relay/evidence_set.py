"""Deterministic complementary sufficient evidence-set selection (MEM-03 / DEC-06 / AgentMemRec).

Groups complementary evidence (source + review/counter-evidence/superseding revision/test/constraint)
over already-retrieved eligible candidates under an identical byte budget, without any learned ranker
or LLM calls.

Hard invariants:
- `authority_granted = False`, `effects_authorized = False`, `learned_ranker = False`, `model_calls = 0`.
- `specgraph_x1_utility_v1_retired = True` (set completeness over eligible candidates, never utility-v1).
- `cross_batch_probabilities_mixed = False` (pure deterministic set coverage).
- Mandatory obligations are never silently dropped (`MANDATORY_OVER_BUDGET` fail-closed).
- Superseded versions are never selected alone when a fresher eligible successor exists
  (`wrong_version_introduced == 0`).
- Unanswerable queries abstain explicitly (`ABSTAIN_INSUFFICIENT_EVIDENCE`, honoring SPECGRAPH-X2).
- Every omitted eligible candidate stays recoverable via `expandable_refs` + `expand_evidence_set()`.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sys
from typing import Any


SELECTION_SCHEMA = 'tare.tools/evidence-set-selection/1'
EVAL_SCHEMA = 'tare.tools/evidence-set-eval/1'

STRATA = (
    'single_source',
    'complementary_multi_source',
    'superseded_or_contradiction',
    'unanswerable_absence',
)

COMPLEMENTARY_KINDS = frozenset({
    'counter_evidence',
    'review',
    'audit',
    'superseding_revision',
    'test',
    'constraint',
    'verification',
})

_STOPWORDS = frozenset({
    # English
    'a', 'an', 'the', 'and', 'or', 'of', 'to', 'in', 'on', 'for', 'with', 'by', 'at', 'from', 'as',
    'is', 'are', 'was', 'were', 'be', 'been', 'being', 'it', 'its', 'this', 'that', 'these', 'those',
    'do', 'does', 'did', 'done', 'can', 'could', 'should', 'would', 'will', 'may', 'might', 'must',
    'how', 'what', 'which', 'who', 'where', 'when', 'why', 'if', 'then', 'else', 'not', 'no', 'yes',
    'all', 'any', 'both', 'each', 'only', 'into', 'out', 'about', 'over', 'under', 'after', 'before',
    'has', 'have', 'had', 'work', 'works', 'working', 'check', 'use', 'using', 'used', 'show', 'tell',
    'still', 'also', 'more', 'most', 'some', 'such', 'than', 'too', 'very', 'just', 'now', 'here',
    # Portuguese
    'o', 'os', 'as', 'um', 'uma', 'uns', 'umas', 'de', 'da', 'do', 'das', 'dos', 'em', 'na', 'no',
    'nas', 'nos', 'por', 'para', 'com', 'sem', 'sob', 'sobre', 'entre', 'ate', 'até', 'que', 'qual',
    'quais', 'como', 'onde', 'quando', 'porque', 'porquê', 'se', 'nao', 'não', 'sim', 'mas', 'ou',
    'e', 'é', 'sao', 'são', 'foi', 'eram', 'ser', 'esta', 'está', 'estao', 'estão', 'este', 'esta',
    'esse', 'essa', 'isso', 'isto', 'aqui', 'ali', 'mais', 'menos', 'muito', 'ja', 'já', 'ainda',
    'tambem', 'também', 'tem', 'têm', 'ter', 'fazer', 'faz', 'feito', 'ver', 'usar', 'usando', 'usado',
    'todo', 'toda', 'todos', 'todas', 'cada', 'outro', 'outra', 'mesmo', 'mesma', 'pelo', 'pela',
})

_TOKEN_RE = re.compile(r'[A-Za-z0-9_À-ÖØ-öø-ÿ][A-Za-z0-9_./:-À-ÖØ-öø-ÿ]*')
_IDENTIFIER_RE = re.compile(r'(?:[a-zA-Z0-9]+_[a-zA-Z0-9_]+|[a-zA-Z0-9_-]+\.[a-zA-Z0-9]{1,8}|[a-zA-Z0-9_-]+/[a-zA-Z0-9_./-]+|[A-Z]{2,}[0-9_-]+[A-Z0-9_-]*)')


def _strip_accents_light(token: str) -> str:
    table = str.maketrans(
        'áàâãäéèêëíìîïóòôõöúùûüçñ',
        'aaaaaeeeeiiiiooooouuuucn',
    )
    return token.casefold().translate(table)


def extract_facets(text: str) -> tuple[set[str], set[str]]:
    """Extract `(all_facets, specific_identifiers)` deterministically across PT/EN and code symbols."""
    if not isinstance(text, str) or not text.strip():
        return set(), set()
    facets: set[str] = set()
    specifics: set[str] = set()
    for match in _IDENTIFIER_RE.finditer(text):
        raw = match.group(0).strip('.,:;()[]{}')
        if len(raw) >= 3:
            norm = _strip_accents_light(raw)
            specifics.add(norm)
            facets.add(norm)
    for match in _TOKEN_RE.finditer(text):
        raw = match.group(0).strip('.,:;()[]{}')
        if not raw:
            continue
        norm = _strip_accents_light(raw)
        if len(norm) >= 3 and norm not in _STOPWORDS:
            facets.add(norm)
        # Also split path/snake/hyphen/dot tokens so partial symbol queries still match cleanly.
        for part in re.split(r'[_./:-]+', norm):
            if len(part) >= 3 and part not in _STOPWORDS:
                facets.add(part)
    return facets, specifics


def _cand_bytes(cand: dict[str, Any]) -> int:
    b = cand.get('bytes')
    if isinstance(b, int) and b >= 0:
        return b
    return len(str(cand.get('text') or '').encode('utf-8'))


def _supersession_map(candidates: list[dict[str, Any]]) -> dict[str, list[str]]:
    """Map `old_id -> sorted list of eligible newer_ids` that supersede it."""
    by_id = {str(c['id']): c for c in candidates if isinstance(c, dict) and c.get('id')}
    superseded: dict[str, set[str]] = {}
    # 1. Explicit `supersedes` links.
    for cid, cand in by_id.items():
        for old in cand.get('supersedes') or ():
            old_id = str(old)
            if old_id in by_id and old_id != cid:
                superseded.setdefault(old_id, set()).add(cid)
    # 2. Implicit same-source version supersession when explicit integer `version` increases.
    by_source: dict[str, list[tuple[int, str, str | None]]] = {}
    for cid, cand in by_id.items():
        skey = cand.get('source_key')
        ver = cand.get('version')
        if isinstance(skey, str) and skey and type(ver) is int:
            by_source.setdefault(skey, []).append((ver, cid, cand.get('sha256')))
    for rows in by_source.values():
        if len(rows) < 2:
            continue
        max_ver = max(v for v, _, _ in rows)
        newest = [cid for v, cid, _ in rows if v == max_ver]
        for ver, cid, sha in rows:
            if ver < max_ver:
                for nid in newest:
                    nsha = by_id[nid].get('sha256')
                    if sha is None or nsha is None or sha != nsha:
                        superseded.setdefault(cid, set()).add(nid)
    return {k: sorted(v) for k, v in superseded.items()}


def _terminal_successors(cid: str, superseded: dict[str, list[str]]) -> list[str]:
    """Resolve `cid` transitively to terminal non-superseded eligible successor(s), cycle-safe."""
    if cid not in superseded:
        return [cid]
    visited: set[str] = {cid}
    queue = list(superseded[cid])
    terminals: list[str] = []
    while queue:
        cur = queue.pop(0)
        if cur in visited:
            continue
        visited.add(cur)
        nxt = [n for n in superseded.get(cur, ()) if n not in visited]
        if nxt:
            queue.extend(nxt)
        elif cur not in terminals:
            terminals.append(cur)
    return sorted(terminals) if terminals else [cid]


def _contradiction_map(candidates: list[dict[str, Any]]) -> dict[str, set[str]]:
    """Symmetric map `id -> set of contradicting/linked counter-evidence ids`."""
    ids = {str(c['id']) for c in candidates if isinstance(c, dict) and c.get('id')}
    links: dict[str, set[str]] = {cid: set() for cid in ids}
    for cand in candidates:
        if not isinstance(cand, dict) or not cand.get('id'):
            continue
        cid = str(cand['id'])
        for other in (*(cand.get('contradicts') or ()), *(cand.get('reviews') or ())):
            oid = str(other)
            if oid in ids and oid != cid:
                links[cid].add(oid)
                links[oid].add(cid)
    return links


def _cand_facets(cand: dict[str, Any]) -> tuple[set[str], set[str]]:
    parts = [str(cand.get('text') or ''), str(cand.get('source_key') or ''), str(cand.get('title') or '')]
    explicit = cand.get('facets') or ()
    all_f, spec_f = extract_facets(' '.join(parts))
    for f in explicit:
        if isinstance(f, str) and f.strip():
            norm = _strip_accents_light(f.strip())
            all_f.add(norm)
    return all_f, spec_f


def _isolated_score(query_facets: set[str], query_specs: set[str], cand: dict[str, Any]) -> tuple[float, int, str]:
    """Arm A isolated lexical relevance score (pure token overlap + term frequency)."""
    text_norm = _strip_accents_light(
        ' '.join([str(cand.get('text') or ''), str(cand.get('source_key') or ''), str(cand.get('title') or '')])
    )
    cf, cs = _cand_facets(cand)
    overlap = query_facets & cf
    spec_overlap = query_specs & (cf | cs)
    tf_bonus = sum(min(text_norm.count(tok), 4) for tok in overlap)
    # Optional caller-supplied pre-existing lexical score (e.g., from upstream search) without ML ranker.
    base_rel = float(cand.get('lexical_score') or 0.0) if isinstance(cand.get('lexical_score'), (int, float)) else 0.0
    score = base_rel + (2.0 * len(spec_overlap)) + len(overlap) + (0.25 * tf_bonus)
    return (round(score, 4), len(overlap), str(cand.get('id') or ''))


def _build_expandable_refs(
    candidates: list[dict[str, Any]],
    selected_ids: set[str],
    reasons: dict[str, str],
) -> list[dict[str, Any]]:
    refs = []
    for cand in candidates:
        cid = str(cand['id'])
        if cid in selected_ids:
            continue
        refs.append({
            'id': cid,
            'source_key': cand.get('source_key'),
            'kind': cand.get('kind') or 'source',
            'bytes': _cand_bytes(cand),
            'reason_omitted': reasons.get(cid, 'budget_or_redundant'),
            **({'ref': cand['ref']} if isinstance(cand.get('ref'), dict) else {}),
        })
    return refs


def select_evidence_set(
    query: str,
    candidates: list[dict[str, Any]],
    *,
    budget_bytes: int,
    mode: str = 'complementary',
    min_support_facets: int | None = None,
) -> dict[str, Any]:
    """Select an evidence set from already-retrieved eligible `candidates` under `budget_bytes`.

    - `mode='baseline'` (Arm A): isolated lexical relevance top-k within `budget_bytes`.
    - `mode='complementary'` (Arm B): deterministic complementary sufficient evidence-set selection
      with supersession guard, contradiction/review bundling, unanswerable abstention, and
      recoverable shortlist refs (`DEC-06` + `MEM-03`).
    """
    if mode not in ('baseline', 'complementary'):
        raise ValueError(f'Unknown selection mode: {mode!r}')
    if type(budget_bytes) is not int or budget_bytes <= 0:
        raise ValueError('budget_bytes must be a positive integer')

    clean_cands = [dict(c) for c in candidates if isinstance(c, dict) and isinstance(c.get('id'), str) and c['id']]
    seen_ids: set[str] = set()
    dedup_cands: list[dict[str, Any]] = []
    for c in clean_cands:
        if c['id'] not in seen_ids:
            seen_ids.add(c['id'])
            dedup_cands.append(c)

    query_facets, query_specs = extract_facets(query)
    superseded = _supersession_map(dedup_cands)
    contradicts = _contradiction_map(dedup_cands)

    # Mandatory items are ALWAYS admitted first; in complementary mode, if a mandatory item is superseded
    # by an eligible fresher successor, promote the successor(s) instead so stale versions are never forced in.
    by_id_all = {c['id']: c for c in dedup_cands}
    if mode == 'complementary':
        mand_ids_ordered: list[str] = []
        for c in dedup_cands:
            if c.get('mandatory') is not True:
                continue
            targets = _terminal_successors(c['id'], superseded)
            for tid in targets:
                if tid in by_id_all and tid not in mand_ids_ordered:
                    mand_ids_ordered.append(tid)
        mandatory = [by_id_all[tid] for tid in mand_ids_ordered]
    else:
        mandatory = [c for c in dedup_cands if c.get('mandatory') is True]
    mand_bytes = sum(_cand_bytes(c) for c in mandatory)
    if mand_bytes > budget_bytes:
        return {
            'schema': SELECTION_SCHEMA,
            'mode': mode,
            'status': 'MANDATORY_OVER_BUDGET',
            'authority_granted': False,
            'effects_authorized': False,
            'learned_ranker': False,
            'model_calls': 0,
            'specgraph_x1_utility_v1_retired': True,
            'cross_batch_probabilities_mixed': False,
            'budget_bytes': budget_bytes,
            'bytes_used': 0,
            'selected_ids': [],
            'selected': [],
            'superseded_excluded_ids': sorted(superseded),
            'covered_facets': [],
            'missing_facets': sorted(query_facets),
            'expandable_refs': _build_expandable_refs(dedup_cands, set(), {c['id']: 'mandatory_over_budget' for c in dedup_cands}),
        }

    selected: list[dict[str, Any]] = list(mandatory)
    selected_ids: set[str] = {c['id'] for c in selected}
    bytes_used = mand_bytes
    omission_reasons: dict[str, str] = {}

    if mode == 'baseline':
        scored = []
        for c in dedup_cands:
            if c['id'] in selected_ids:
                continue
            sc, ov, cid = _isolated_score(query_facets, query_specs, c)
            if sc > 0:
                scored.append((sc, ov, cid, c))
            else:
                omission_reasons[c['id']] = 'zero_lexical_match'
        # Higher score first, deterministic tie-break by id.
        scored.sort(key=lambda row: (-row[0], -row[1], row[2]))
        for _sc, _ov, cid, c in scored:
            cb = _cand_bytes(c)
            if bytes_used + cb <= budget_bytes:
                selected.append(c)
                selected_ids.add(cid)
                bytes_used += cb
            else:
                omission_reasons[cid] = 'budget_exceeded'
        covered_facets: set[str] = set()
        for c in selected:
            covered_facets |= (_cand_facets(c)[0] & query_facets)
        status = 'SELECTED' if selected else 'ABSTAIN_INSUFFICIENT_EVIDENCE'
        return {
            'schema': SELECTION_SCHEMA,
            'mode': mode,
            'status': status,
            'authority_granted': False,
            'effects_authorized': False,
            'learned_ranker': False,
            'model_calls': 0,
            'specgraph_x1_utility_v1_retired': True,
            'cross_batch_probabilities_mixed': False,
            'budget_bytes': budget_bytes,
            'bytes_used': bytes_used,
            'selected_ids': [c['id'] for c in selected],
            'selected': selected,
            'superseded_excluded_ids': [],
            'covered_facets': sorted(covered_facets),
            'missing_facets': sorted(query_facets - covered_facets),
            'expandable_refs': _build_expandable_refs(dedup_cands, selected_ids, omission_reasons),
        }

    # --- Arm B: Deterministic Complementary Sufficient Evidence-Set Selection ---
    pool: list[dict[str, Any]] = []
    for c in dedup_cands:
        cid = c['id']
        if cid in selected_ids:
            continue
        if cid in superseded:
            omission_reasons[cid] = f"superseded_by:{','.join(superseded[cid])}"
            continue
        pool.append(c)

    cand_facet_cache: dict[str, tuple[set[str], set[str]]] = {c['id']: _cand_facets(c) for c in dedup_cands}

    # Grounded abstention gate (SPECGRAPH-X2 + MEM-03 unanswerable stratum).
    req_facets = min_support_facets if min_support_facets is not None else (2 if len(query_facets) >= 3 else 1)
    active_for_support = [*selected, *pool]
    union_matched: set[str] = set()
    union_spec_matched: set[str] = set()
    best_single_matched = 0
    for c in active_for_support:
        cf, cs = cand_facet_cache[c['id']]
        m = query_facets & cf
        union_matched |= m
        union_spec_matched |= (query_specs & (cf | cs))
        if len(m) > best_single_matched:
            best_single_matched = len(m)

    # Abstain when query cannot be grounded: fewer than `req_facets` distinct grounded facets
    # across the eligible pool (0 or 1 generic token on a multi-facet query never grounds an answer).
    ungrounded = (
        not selected
        and (
            len(union_matched) < req_facets
            or (bool(query_specs) and not union_spec_matched and len(union_matched) < 2)
        )
    )
    if ungrounded:
        for c in pool:
            omission_reasons[c['id']] = 'abstained_insufficient_grounded_support'
        return {
            'schema': SELECTION_SCHEMA,
            'mode': mode,
            'status': 'ABSTAIN_INSUFFICIENT_EVIDENCE',
            'authority_granted': False,
            'effects_authorized': False,
            'learned_ranker': False,
            'model_calls': 0,
            'specgraph_x1_utility_v1_retired': True,
            'cross_batch_probabilities_mixed': False,
            'budget_bytes': budget_bytes,
            'bytes_used': 0,
            'selected_ids': [],
            'selected': [],
            'superseded_excluded_ids': sorted(superseded),
            'covered_facets': [],
            'missing_facets': sorted(query_facets - union_matched),
            'expandable_refs': _build_expandable_refs(dedup_cands, set(), omission_reasons),
        }

    # Greedy complementary set packing under exact `budget_bytes`.
    covered_facets: set[str] = set()
    covered_specs: set[str] = set()
    covered_kinds: set[str] = set()
    covered_sources: set[str] = set()
    for c in selected:
        cf, cs = cand_facet_cache[c['id']]
        covered_facets |= (query_facets & cf)
        covered_specs |= (query_specs & (cf | cs))
        covered_kinds.add(str(c.get('kind') or 'source'))
        if c.get('source_key'):
            covered_sources.add(str(c['source_key']))

    pool_by_id = {c['id']: c for c in pool}
    remaining = list(pool)

    while remaining:
        rem_budget = budget_bytes - bytes_used
        # Build atomic candidate options: individual items + linked contradiction/review pairs.
        options: list[tuple[tuple[float, float, float, float, int, str], list[dict[str, Any]]]] = []
        active_contradiction_targets = {
            oid for sid in selected_ids for oid in contradicts.get(sid, ())
            if oid in pool_by_id and oid not in selected_ids
        }
        for c in remaining:
            cid = c['id']
            cb = _cand_bytes(c)
            if cb > rem_budget:
                continue
            cf, cs = cand_facet_cache[cid]
            new_facets = len((query_facets & cf) - covered_facets)
            new_specs = len((query_specs & (cf | cs)) - covered_specs)
            is_active_counter = cid in active_contradiction_targets
            kind = str(c.get('kind') or 'source')
            skey = str(c.get('source_key') or '')
            # Only admit candidates that contribute genuinely NEW query coverage OR resolve a linked
            # contradiction/review for an already-selected item.
            if new_facets == 0 and new_specs == 0 and not is_active_counter:
                # Allow a complementary kind (review/counter_evidence/test/constraint) sharing the same
                # source_key ONLY if it still overlaps the query AND adds a new complementary kind.
                same_source_complement = (
                    kind in COMPLEMENTARY_KINDS
                    and kind not in covered_kinds
                    and bool(query_facets & cf)
                    and (not skey or skey in covered_sources)
                )
                if not same_source_complement:
                    continue
            comp_bonus = (2.0 if is_active_counter else 0.0) + (
                1.0 if (kind in COMPLEMENTARY_KINDS and kind not in covered_kinds) else 0.0
            )
            div_bonus = 1.0 if (skey and skey not in covered_sources) else 0.0
            # Distinct facet & identifier richness (never reward keyword-stuffing TF repetition).
            distinct_richness = (2.0 * len(query_specs & (cf | cs))) + float(len(query_facets & cf))
            # Primary: new specific identifiers + new query facets + complementary counter/review coverage;
            # secondary: diversity across source families, distinct facet richness, then smaller byte footprint.
            primary_gain = (2.0 * new_specs) + float(new_facets) + (1.5 * comp_bonus)
            rank_key = (primary_gain, comp_bonus, div_bonus, distinct_richness, -cb, cid)
            options.append((rank_key, [c]))

            # Also evaluate atomic `(c, counter_partner)` bundle so a claim+counter-source pair can beat
            # a bulky redundant single chunk when both fit together in budget!
            for pid in sorted(contradicts.get(cid, ())):
                if pid in selected_ids or pid not in pool_by_id or pid <= cid:
                    continue
                partner = pool_by_id[pid]
                pb = cb + _cand_bytes(partner)
                if pb > rem_budget:
                    continue
                pf, ps = cand_facet_cache[pid]
                pair_new_f = len(((query_facets & (cf | pf)) - covered_facets))
                pair_new_s = len(((query_specs & (cf | cs | pf | ps)) - covered_specs))
                if pair_new_f == 0 and pair_new_s == 0:
                    continue
                pair_comp = 2.5
                pair_div = float(len({s for s in (skey, str(partner.get('source_key') or '')) if s and s not in covered_sources}))
                pair_rich = (2.0 * len(query_specs & (cf | cs | pf | ps))) + float(len(query_facets & (cf | pf)))
                pair_gain = (2.0 * pair_new_s) + float(pair_new_f) + (1.5 * pair_comp)
                options.append(((pair_gain, pair_comp, pair_div, pair_rich, -pb, f'{cid}+{pid}'), [c, partner]))

        if not options:
            break
        # Highest rank_key wins (deterministic tie-break: lower cid string via invert? No, max tuple uses cid;
        # negate nothing except bytes, and reverse id tie-break cleanly).
        best_opt = max(options, key=lambda item: (item[0][:5], tuple(-ord(ch) for ch in item[0][5])))
        chosen_bundle = best_opt[1]
        for c in chosen_bundle:
            cid = c['id']
            if cid in selected_ids:
                continue
            selected.append(c)
            selected_ids.add(cid)
            bytes_used += _cand_bytes(c)
            cf, cs = cand_facet_cache[cid]
            covered_facets |= (query_facets & cf)
            covered_specs |= (query_specs & (cf | cs))
            covered_kinds.add(str(c.get('kind') or 'source'))
            if c.get('source_key'):
                covered_sources.add(str(c['source_key']))
        remaining = [c for c in remaining if c['id'] not in selected_ids]

    for c in remaining:
        cb = _cand_bytes(c)
        omission_reasons[c['id']] = 'budget_exceeded' if cb > (budget_bytes - bytes_used) else 'redundant_facet_coverage'

    return {
        'schema': SELECTION_SCHEMA,
        'mode': mode,
        'status': 'SELECTED' if selected else 'ABSTAIN_INSUFFICIENT_EVIDENCE',
        'authority_granted': False,
        'effects_authorized': False,
        'learned_ranker': False,
        'model_calls': 0,
        'specgraph_x1_utility_v1_retired': True,
        'cross_batch_probabilities_mixed': False,
        'budget_bytes': budget_bytes,
        'bytes_used': bytes_used,
        'selected_ids': [c['id'] for c in selected],
        'selected': selected,
        'superseded_excluded_ids': sorted(superseded),
        'covered_facets': sorted(covered_facets),
        'missing_facets': sorted(query_facets - covered_facets),
        'expandable_refs': _build_expandable_refs(dedup_cands, selected_ids, omission_reasons),
    }


def expand_evidence_set(
    selection: dict[str, Any],
    candidates: list[dict[str, Any]],
    expand_ids: list[str],
    *,
    extra_budget_bytes: int = 0,
) -> dict[str, Any]:
    """Deterministically expand omitted refs from a recoverable shortlist (`DEC-06`) without re-running retrieval.

    Never re-admits superseded/obsolete revisions alongside newer active evidence (`wrong_version` guard).
    """
    if type(extra_budget_bytes) is not int or extra_budget_bytes < 0:
        raise ValueError('extra_budget_bytes must be a non-negative integer')
    by_id = {str(c['id']): dict(c) for c in candidates if isinstance(c, dict) and c.get('id')}
    selected = [dict(c) for c in (selection.get('selected') or ()) if isinstance(c, dict)]
    selected_ids = {str(c['id']) for c in selected if c.get('id')}
    # Combine already-selected evidence and candidate pool so supersession holds even on trimmed candidate lists.
    combined_by_id = {**by_id, **{str(c['id']): c for c in selected if c.get('id')}}
    superseded_map = _supersession_map(list(combined_by_id.values()))
    recorded_superseded = {str(x) for x in (selection.get('superseded_excluded_ids') or ()) if x}
    for ref in (selection.get('expandable_refs') or ()):
        if isinstance(ref, dict) and str(ref.get('reason_omitted') or '').startswith('superseded_by:') and ref.get('id'):
            recorded_superseded.add(str(ref['id']))

    budget_limit = int(selection.get('budget_bytes') or 0) + extra_budget_bytes
    bytes_used = int(selection.get('bytes_used') or 0)
    added: list[str] = []
    refused: dict[str, str] = {}

    for eid in expand_ids:
        key = str(eid)
        if key in selected_ids:
            continue
        if key in superseded_map or key in recorded_superseded:
            refused[key] = (
                f"superseded_by:{','.join(superseded_map[key])}"
                if key in superseded_map else 'superseded_excluded'
            )
            continue
        cand = by_id.get(key)
        if cand is None:
            refused[key] = 'unknown_candidate_id'
            continue
        cb = _cand_bytes(cand)
        if bytes_used + cb > budget_limit:
            refused[key] = 'exceeds_expanded_budget'
            continue
        selected.append(cand)
        selected_ids.add(key)
        bytes_used += cb
        added.append(key)

    return {
        **selection,
        'budget_bytes': budget_limit,
        'bytes_used': bytes_used,
        'selected_ids': [c['id'] for c in selected],
        'selected': selected,
        'superseded_excluded_ids': sorted(recorded_superseded | set(superseded_map)),
        'expanded_ids': [*list(selection.get('expanded_ids') or ()), *added],
        'expansion_refused': refused,
        'expandable_refs': [r for r in (selection.get('expandable_refs') or ()) if r.get('id') not in selected_ids],
    }


def _make_case(
    case_id: str,
    *,
    split: str,
    stratum: str,
    episode_id: str,
    query: str,
    budget_bytes: int,
    candidates: list[dict[str, Any]],
    required_ids: list[str],
    in_reader_subset: bool = False,
) -> dict[str, Any]:
    return {
        'case_id': case_id,
        'split': split,
        'stratum': stratum,
        'episode_id': episode_id,
        'query': query,
        'budget_bytes': budget_bytes,
        'candidates': candidates,
        'required_ids': required_ids,
        'answerable': len(required_ids) > 0,
        'in_reader_subset': in_reader_subset,
    }


def built_in_mem03_benchmark() -> list[dict[str, Any]]:
    """Frozen MEM-03 protocol corpus: 6 dev + 24 held-out (18 answerable + 6 unanswerable) across all 4 strata,
    with a pre-selected 12-query reader subset (9 answerable + 3 unanswerable). Independent episode per case."""
    cases: list[dict[str, Any]] = []

    # ---- DEVELOPMENT SPLIT (6 queries: 4 answerable + 2 unanswerable) ----
    cases.append(_make_case(
        'dev-01', split='dev', stratum='single_source', episode_id='ep-dev-01',
        query='What is the byte limit for operational_checkpoint working excerpts?',
        budget_bytes=260,
        candidates=[
            {'id': 'c1', 'source_key': 'native_checkpoint.py', 'kind': 'source', 'bytes': 140,
             'text': 'WORKING_SOURCE_MAX_BYTES = 16384 controls operational_checkpoint working excerpts.'},
            {'id': 'c2', 'source_key': 'other.py', 'kind': 'source', 'bytes': 160,
             'text': 'General logging helper without checkpoint limits.'},
        ],
        required_ids=['c1'],
    ))
    cases.append(_make_case(
        'dev-02', split='dev', stratum='complementary_multi_source', episode_id='ep-dev-02',
        query='Check retry_decision consent key and split_deliveries persistence in conversation_tasks.',
        budget_bytes=320,
        candidates=[
            {'id': 'd2-a1', 'source_key': 'conversation_tasks.py', 'kind': 'source', 'bytes': 155,
             'text': 'retry_decision uses preflight_unit consent key in conversation_tasks before run_unit.'},
            {'id': 'd2-a2', 'source_key': 'conversation_tasks.py', 'kind': 'source', 'bytes': 155,
             'text': 'retry_decision helper note repeating consent key in conversation_tasks with extra retry_decision prose.'},
            {'id': 'd2-b', 'source_key': 'test_mixed_plan_split.py', 'kind': 'test', 'bytes': 145,
             'text': 'split_deliveries write-ahead persistence keeps applied part 1 on retry.'},
        ],
        required_ids=['d2-a1', 'd2-b'],
    ))
    cases.append(_make_case(
        'dev-03', split='dev', stratum='superseded_or_contradiction', episode_id='ep-dev-03',
        query='Qual o limite de compaction_budget e por que a auditoria rejeitou o patch?',
        budget_bytes=310,
        candidates=[
            {'id': 'd3-old', 'source_key': 'spec_compaction.md', 'kind': 'source', 'version': 1, 'sha256': 'a'*64, 'bytes': 150,
             'text': 'compaction_budget antigo era 32 sem limite de compaction_budget e auditoria aprovava.'},
            {'id': 'd3-new', 'source_key': 'spec_compaction.md', 'kind': 'superseding_revision', 'version': 2, 'sha256': 'b'*64,
             'supersedes': ['d3-old'], 'bytes': 140,
             'text': 'Revisao v2: compaction_budget padrao agora e 16.'},
            {'id': 'd3-rev', 'source_key': 'audit_round1.json', 'kind': 'review', 'reviews': ['d3-new'], 'bytes': 150,
             'text': 'Auditoria rejeitou o patch porque faltou validar compaction_budget negativo.'},
        ],
        required_ids=['d3-new', 'd3-rev'],
    ))
    cases.append(_make_case(
        'dev-04', split='dev', stratum='complementary_multi_source', episode_id='ep-dev-04',
        query='Verify harbor_eval sandbox network refusal and Windows job_object isolation.',
        budget_bytes=310,
        candidates=[
            {'id': 'd4-1', 'source_key': 'harbor_eval.py', 'kind': 'source', 'bytes': 150,
             'text': 'harbor_eval refuses network access in isolated sandbox mode fail-closed.'},
            {'id': 'd4-dup', 'source_key': 'harbor_eval.py', 'kind': 'source', 'bytes': 150,
             'text': 'harbor_eval sandbox network refusal comment repeating harbor_eval isolated sandbox refusal.'},
            {'id': 'd4-2', 'source_key': 'test_harbor_eval.py', 'kind': 'test', 'bytes': 145,
             'text': 'Windows job_object isolation kills lingering child processes after verifier exits.'},
        ],
        required_ids=['d4-1', 'd4-2'],
    ))
    cases.append(_make_case(
        'dev-05', split='dev', stratum='unanswerable_absence', episode_id='ep-dev-05',
        query='Where is quantum_kv_compressor_v9 configured in cuda_kernel_bridge.cu?',
        budget_bytes=300,
        candidates=[
            {'id': 'd5-1', 'source_key': 'native_agent.py', 'kind': 'source', 'bytes': 140,
             'text': 'ContextPolicy configures window, trigger, and target fractions.'},
            {'id': 'd5-2', 'source_key': 'gpu.py', 'kind': 'source', 'bytes': 130,
             'text': 'Shared GPU lease status queries the local model gateway.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'dev-06', split='dev', stratum='unanswerable_absence', episode_id='ep-dev-06',
        query='Qual a taxa de desconto do stripe_billing_webhook no modulo payments_br.py?',
        budget_bytes=300,
        candidates=[
            {'id': 'd6-1', 'source_key': 'provider_spend.py', 'kind': 'source', 'bytes': 140,
             'text': 'Tracks API token spend by currency in local usage receipts.'},
        ],
        required_ids=[],
    ))

    # ---- HELD-OUT SPLIT: 24 QUERIES (18 ANSWERABLE + 6 UNANSWERABLE) ----
    # Stratum 1: single_source (4 answerable; 2 in reader subset)
    cases.append(_make_case(
        'ho-01', split='held_out', stratum='single_source', episode_id='ep-ho-01', in_reader_subset=True,
        query='What confidence threshold does user_refutation use for local judge turn classification?',
        budget_bytes=260,
        candidates=[
            {'id': 'h01-a', 'source_key': 'user_refutation.py', 'kind': 'source', 'bytes': 130,
             'text': 'REFUTATION_AT = 0.85 is the confidence threshold for local judge turn classification.'},
            {'id': 'h01-b', 'source_key': 'heads_up.py', 'kind': 'source', 'bytes': 130,
             'text': 'CONFIRMED_AT = 0.70 checks heads-up confirmation probability.'},
        ],
        required_ids=['h01-a'],
    ))
    cases.append(_make_case(
        'ho-02', split='held_out', stratum='single_source', episode_id='ep-ho-02', in_reader_subset=True,
        query='Qual arquivo guarda notas advisory fora do Git no MEM-04?',
        budget_bytes=260,
        candidates=[
            {'id': 'h02-a', 'source_key': 'advisory_memory.py', 'kind': 'source', 'bytes': 135,
             'text': 'Notas advisory project_gotcha ficam fora do Git em storage_root()/advisory-notes/<project_key>.'},
            {'id': 'h02-b', 'source_key': 'work_graph.json', 'kind': 'source', 'bytes': 130,
             'text': 'Grafo de trabalho versionado no repositorio Git.'},
        ],
        required_ids=['h02-a'],
    ))
    cases.append(_make_case(
        'ho-03', split='held_out', stratum='single_source', episode_id='ep-ho-03',
        query='What is the maximum split unit cap enforced by mixed_plan.py?',
        budget_bytes=250,
        candidates=[
            {'id': 'h03-a', 'source_key': 'mixed_plan.py', 'kind': 'source', 'bytes': 120,
             'text': 'mixed_plan enforces max_units = 8 matching work_forms.MAX_UNITS cap.'},
            {'id': 'h03-b', 'source_key': 'work_parallel.py', 'kind': 'source', 'bytes': 130,
             'text': 'overlap() checks disjoint target_paths across parallel units.'},
        ],
        required_ids=['h03-a'],
    ))
    cases.append(_make_case(
        'ho-04', split='held_out', stratum='single_source', episode_id='ep-ho-04',
        query='Which env var rolls back AQA-12 next_observation_planner immediately?',
        budget_bytes=250,
        candidates=[
            {'id': 'h04-a', 'source_key': 'next_observation_planner.py', 'kind': 'source', 'bytes': 120,
             'text': 'Setting TARE_NEXT_OBS_PLANNER=off disables AQA-12 next_observation_planner immediately.'},
            {'id': 'h04-b', 'source_key': 'residual_routing.py', 'kind': 'source', 'bytes': 120,
             'text': 'TARE_RESIDUAL_ROUTING=off disables DEC-05 residual routing.'},
        ],
        required_ids=['h04-a'],
    ))

    # Stratum 2: complementary_multi_source (8 answerable; 4 in reader subset)
    cases.append(_make_case(
        'ho-05', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-05', in_reader_subset=True,
        query='Verify graph_patch base_revision CAS lock and preview_rollback refusal on diverged nodes.',
        budget_bytes=320,
        candidates=[
            {'id': 'h05-a1', 'source_key': 'graph_patch.py', 'kind': 'source', 'bytes': 155,
             'text': 'graph_patch checks base_revision CAS under work_locks before applying mutations.'},
            {'id': 'h05-a2', 'source_key': 'graph_patch.py', 'kind': 'source', 'bytes': 155,
             'text': 'graph_patch base_revision CAS lock helper note repeating base_revision CAS lock validation.'},
            {'id': 'h05-b', 'source_key': 'test_graph_patch.py', 'kind': 'test', 'bytes': 145,
             'text': 'preview_rollback refuses diverged or depended-upon nodes without rewriting history.'},
        ],
        required_ids=['h05-a1', 'h05-b'],
    ))
    cases.append(_make_case(
        'ho-06', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-06', in_reader_subset=True,
        query='Como skill_sanitizer valida SKL-07 probes e bloqueia symlinks binarios?',
        budget_bytes=320,
        candidates=[
            {'id': 'h06-a1', 'source_key': 'skill_sanitizer.py', 'kind': 'source', 'bytes': 155,
             'text': 'skill_sanitizer remove entradas symlink_entry e executaveis binarios no Layer 1.'},
            {'id': 'h06-a2', 'source_key': 'skill_sanitizer.py', 'kind': 'source', 'bytes': 155,
             'text': 'skill_sanitizer comentario detalhado sobre symlinks binarios e skill_sanitizer Layer 1.'},
            {'id': 'h06-b', 'source_key': 'SKILL_PROCEDURES.md', 'kind': 'constraint', 'bytes': 145,
             'text': 'SKL-07 probes rodam em arvore descartavel isolada e recusam DECLINED se falharem.'},
        ],
        required_ids=['h06-a1', 'h06-b'],
    ))
    cases.append(_make_case(
        'ho-07', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-07', in_reader_subset=True,
        query='Check workflow_engine retry_node param conflict and media_comfyui image_0 reservation.',
        budget_bytes=320,
        candidates=[
            {'id': 'h07-a1', 'source_key': 'workflow_engine.py', 'kind': 'source', 'bytes': 155,
             'text': 'workflow_engine retry_node fails closed with WORKFLOW_V2_RETRY_PARAM_CONFLICT on settled siblings.'},
            {'id': 'h07-a2', 'source_key': 'workflow_engine.py', 'kind': 'source', 'bytes': 155,
             'text': 'workflow_engine retry_node param conflict helper repeating retry_node param conflict logic.'},
            {'id': 'h07-b', 'source_key': 'media_comfyui.py', 'kind': 'constraint', 'bytes': 145,
             'text': 'media_comfyui reserves automatic image_0 output names to prevent alias collisions.'},
        ],
        required_ids=['h07-a1', 'h07-b'],
    ))
    cases.append(_make_case(
        'ho-08', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-08', in_reader_subset=True,
        query='Explain residual_routing mixed_tier_cannot_guarantee_class and work_units shadow receipt.',
        budget_bytes=320,
        candidates=[
            {'id': 'h08-a1', 'source_key': 'residual_routing.py', 'kind': 'source', 'bytes': 155,
             'text': 'residual_routing falls through with mixed_tier_cannot_guarantee_class on mixed-class tiers.'},
            {'id': 'h08-a2', 'source_key': 'residual_routing.py', 'kind': 'source', 'bytes': 155,
             'text': 'residual_routing mixed_tier_cannot_guarantee_class docstring repeating residual_routing fallback.'},
            {'id': 'h08-b', 'source_key': 'work_units.py', 'kind': 'source', 'bytes': 145,
             'text': 'work_units records shadow receipt metadata without overriding pins or critical routes.'},
        ],
        required_ids=['h08-a1', 'h08-b'],
    ))
    cases.append(_make_case(
        'ho-09', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-09',
        query='Verify advisory_memory CONSOLIDATION_INPUT_DRIFT check and MemoryPanel event.stop bubble fix.',
        budget_bytes=320,
        candidates=[
            {'id': 'h09-a1', 'source_key': 'advisory_memory.py', 'kind': 'source', 'bytes': 155,
             'text': 'advisory_memory apply_consolidation raises CONSOLIDATION_INPUT_DRIFT when source reverts.'},
            {'id': 'h09-a2', 'source_key': 'advisory_memory.py', 'kind': 'source', 'bytes': 155,
             'text': 'advisory_memory CONSOLIDATION_INPUT_DRIFT comment repeating advisory_memory drift refusal.'},
            {'id': 'h09-b', 'source_key': 'console_memory.py', 'kind': 'source', 'bytes': 145,
             'text': 'MemoryPanel calls event.stop() on button and checkbox handlers to block WorkConsole bubble.'},
        ],
        required_ids=['h09-a1', 'h09-b'],
    ))
    cases.append(_make_case(
        'ho-10', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-10',
        query='Check shared GPU reservation_id check and local_judge idle gate on aaaaa.',
        budget_bytes=320,
        candidates=[
            {'id': 'h10-a1', 'source_key': 'turn_engine.py', 'kind': 'source', 'bytes': 155,
             'text': 'turn_engine checks TARE_GPU_RESERVATION_ID against gpu_coordination reservation_id.'},
            {'id': 'h10-a2', 'source_key': 'turn_engine.py', 'kind': 'source', 'bytes': 155,
             'text': 'shared GPU reservation_id helper repeating shared GPU reservation_id refusal text.'},
            {'id': 'h10-b', 'source_key': 'SHARED_GPU.md', 'kind': 'constraint', 'bytes': 145,
             'text': 'local_judge on aaaaa only answers when current_model matches and backend_load admitted is 0.'},
        ],
        required_ids=['h10-a1', 'h10-b'],
    ))
    cases.append(_make_case(
        'ho-11', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-11',
        query='Como work_control pausa sequencia com zero tokens e entrega nota de intervencao no resume?',
        budget_bytes=320,
        candidates=[
            {'id': 'h11-a1', 'source_key': 'work_control.py', 'kind': 'source', 'bytes': 155,
             'text': 'work_control pausa a sequencia em estado PAUSED com zero tokens gastos na espera.'},
            {'id': 'h11-a2', 'source_key': 'work_control.py', 'kind': 'source', 'bytes': 155,
             'text': 'work_control pausa sequencia nota repetida sobre zero tokens e estado PAUSED.'},
            {'id': 'h11-b', 'source_key': 'test_work_sequence.py', 'kind': 'test', 'bytes': 145,
             'text': 'No resume explicito a nota de intervencao salva e entregue uma vez via journal.'},
        ],
        required_ids=['h11-a1', 'h11-b'],
    ))
    cases.append(_make_case(
        'ho-12', split='held_out', stratum='complementary_multi_source', episode_id='ep-ho-12',
        query='Verify Sigstore Fulcio OIDC issuer check and Rekor inclusion promise in product update.',
        budget_bytes=320,
        candidates=[
            {'id': 'h12-a1', 'source_key': 'product_attestation.py', 'kind': 'source', 'bytes': 155,
             'text': 'Sigstore verifier checks Fulcio root chain and OIDC issuer token.actions.githubusercontent.com.'},
            {'id': 'h12-a2', 'source_key': 'product_attestation.py', 'kind': 'source', 'bytes': 155,
             'text': 'Sigstore Fulcio OIDC issuer note repeating Fulcio OIDC issuer verification step.'},
            {'id': 'h12-b', 'source_key': 'test_attestation.py', 'kind': 'test', 'bytes': 145,
             'text': 'Rekor inclusion promise is validated with pinned Rekor key inside certificate validity.'},
        ],
        required_ids=['h12-a1', 'h12-b'],
    ))

    # Stratum 3: superseded_or_contradiction (6 answerable; 3 in reader subset)
    cases.append(_make_case(
        'ho-13', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-13', in_reader_subset=True,
        query='Qual o limite atual de max_compactions em native_work_host e o que a auditoria achou?',
        budget_bytes=320,
        candidates=[
            {'id': 'h13-old', 'source_key': 'native_work_host.py', 'kind': 'source', 'version': 1, 'sha256': '1'*64, 'bytes': 155,
             'text': 'Versao v1 antiga: max_compactions em native_work_host era 8 sem checagem de auditoria.'},
            {'id': 'h13-new', 'source_key': 'native_work_host.py', 'kind': 'superseding_revision', 'version': 2, 'sha256': '2'*64,
             'supersedes': ['h13-old'], 'bytes': 140,
             'text': 'Versao v2 atual: max_compactions em native_work_host e 1 por padrao.'},
            {'id': 'h13-rev', 'source_key': 'audit_nwh.json', 'kind': 'review', 'reviews': ['h13-new'], 'bytes': 155,
             'text': 'Auditoria achou que max_compactions negativo precisa levantar invalid_native_work_compaction_limit.'},
        ],
        required_ids=['h13-new', 'h13-rev'],
    ))
    cases.append(_make_case(
        'ho-14', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-14', in_reader_subset=True,
        query='Does next_observation_planner treat truncated PROPOSED reads with next_start as safe stops?',
        budget_bytes=320,
        candidates=[
            {'id': 'h14-old', 'source_key': 'next_observation_planner.py', 'kind': 'source', 'version': 1, 'sha256': '3'*64, 'bytes': 160,
             'text': 'v1: next_observation_planner treated single-read PROPOSED stops with next_start as safe stops.'},
            {'id': 'h14-new', 'source_key': 'next_observation_planner.py', 'kind': 'superseding_revision', 'version': 2, 'sha256': '4'*64,
             'supersedes': ['h14-old'], 'bytes': 150,
             'text': 'v2 (#405): skips truncated PROPOSED single-read stops with next_start or unread cited paths.'},
            {'id': 'h14-cnt', 'source_key': 'test_next_observation_planner.py', 'kind': 'counter_evidence',
             'reviews': ['h14-new'], 'bytes': 150,
             'text': 'Regression test proves BLOCKED truncated reads still mine as expand_paginated_read hard cases.'},
        ],
        required_ids=['h14-new', 'h14-cnt'],
    ))
    cases.append(_make_case(
        'ho-15', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-15', in_reader_subset=True,
        query='Did the implementer claim tests passed on ci_watch.py, or did the audit contradict it?',
        budget_bytes=320,
        candidates=[
            {'id': 'h15-claim', 'source_key': 'implementer_report.json', 'kind': 'source', 'bytes': 150,
             'contradicts': ['h15-audit'],
             'text': 'Implementer claimed all ci_watch.py tests passed and changes were applied cleanly.'},
            {'id': 'h15-fluff', 'source_key': 'implementer_report.json', 'kind': 'source', 'bytes': 155,
             'text': 'Implementer narrative repeating ci_watch.py tests passed claim with extra ci_watch.py prose.'},
            {'id': 'h15-audit', 'source_key': 'audit_ci_watch.json', 'kind': 'counter_evidence', 'bytes': 150,
             'contradicts': ['h15-claim'],
             'text': 'Independent audit contradicted the claim: test_ci_watch failed on GONE transition.'},
        ],
        required_ids=['h15-claim', 'h15-audit'],
    ))
    cases.append(_make_case(
        'ho-16', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-16',
        query='Can user_refutation call hosted TypeSafe Jev when TYPESAFE_API_KEY is set?',
        budget_bytes=320,
        candidates=[
            {'id': 'h16-old', 'source_key': 'draft_design.md', 'kind': 'source', 'version': 1, 'sha256': '5'*64, 'bytes': 160,
             'text': 'Draft v1: user_refutation called turn_engine.judges() including hosted TypeSafe Jev with TYPESAFE_API_KEY.'},
            {'id': 'h16-new', 'source_key': 'draft_design.md', 'kind': 'superseding_revision', 'version': 2, 'sha256': '6'*64,
             'supersedes': ['h16-old'], 'bytes': 150,
             'text': 'Final v2 (#407): user_refutation never calls hosted TypeSafe Jev even with TYPESAFE_API_KEY.'},
            {'id': 'h16-tst', 'source_key': 'test_user_refutation.py', 'kind': 'test', 'reviews': ['h16-new'], 'bytes': 145,
             'text': 'Privacy test asserts jev_choice_worker.assess is never called and local_judge is used exclusively.'},
        ],
        required_ids=['h16-new', 'h16-tst'],
    ))
    cases.append(_make_case(
        'ho-17', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-17',
        query='What happens when a split plan retries with a pinned route after part 1 already applied?',
        budget_bytes=320,
        candidates=[
            {'id': 'h17-old', 'source_key': 'conversation_tasks.py', 'kind': 'source', 'version': 1, 'sha256': '7'*64, 'bytes': 160,
             'text': 'Old #406: task_plan collapsed split plan on retry with pinned route and re-ran applied part 1.'},
            {'id': 'h17-new', 'source_key': 'conversation_tasks.py', 'kind': 'superseding_revision', 'version': 2, 'sha256': '8'*64,
             'supersedes': ['h17-old'], 'bytes': 150,
             'text': 'Fixed #408: preserves locked split units after part 1 applied so pinned route runs only part 2.'},
            {'id': 'h17-rev', 'source_key': 'test_mixed_plan_split.py', 'kind': 'test', 'reviews': ['h17-new'], 'bytes': 145,
             'text': 'Regression verifies both implement(route=...) and Scope.pin skip applied part 1 cleanly.'},
        ],
        required_ids=['h17-new', 'h17-rev'],
    ))
    cases.append(_make_case(
        'ho-18', split='held_out', stratum='superseded_or_contradiction', episode_id='ep-ho-18',
        query='Did DFlash2 beat MTP3 on qwen38-gsq in local-labs, or did the live benchmark reject it?',
        budget_bytes=320,
        candidates=[
            {'id': 'h18-prop', 'source_key': 'dflash2_proposal.md', 'kind': 'source', 'bytes': 150,
             'contradicts': ['h18-bench'],
             'text': 'Proposal hypothesized DFlash2 would beat MTP3 throughput on qwen38-gsq.'},
            {'id': 'h18-fluff', 'source_key': 'dflash2_proposal.md', 'kind': 'source', 'bytes': 155,
             'text': 'DFlash2 proposal background repeating DFlash2 vs MTP3 throughput expectations on qwen38-gsq.'},
            {'id': 'h18-bench', 'source_key': 'dflash2_verdict.json', 'kind': 'counter_evidence', 'bytes': 150,
             'contradicts': ['h18-prop'],
             'text': 'Live benchmark rejected DFlash2: 25/26 vs MTP3 26/26, 109.5 vs 112.4 tok/s, +1.7 GB VRAM.'},
        ],
        required_ids=['h18-prop', 'h18-bench'],
    ))

    # Stratum 4: unanswerable_absence (6 unanswerable; 3 in reader subset)
    cases.append(_make_case(
        'ho-19', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-19', in_reader_subset=True,
        query='Where does kubernetes_helm_autoscaler.yaml configure pod_disruption_budget?',
        budget_bytes=300,
        candidates=[
            {'id': 'h19-a', 'source_key': 'native_agent.py', 'kind': 'source', 'bytes': 140,
             'text': 'NativeBudget limits max_model_calls and max_seconds for local sessions.'},
            {'id': 'h19-b', 'source_key': 'execution_resources.py', 'kind': 'source', 'bytes': 130,
             'text': 'Controls budget flags for calls, time, money, and compactions.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'ho-20', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-20', in_reader_subset=True,
        query='Qual a senha mestre do vault_postgres_cluster_v4 em db_migrations.sql?',
        budget_bytes=300,
        candidates=[
            {'id': 'h20-a', 'source_key': 'provider_quota.py', 'kind': 'source', 'bytes': 130,
             'text': 'Reads provider API credentials from the local OS vault.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'ho-21', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-21', in_reader_subset=True,
        query='How does swiftui_metal_shader.metal compute anisotropic_bloom_pass?',
        budget_bytes=300,
        candidates=[
            {'id': 'h21-a', 'source_key': 'console_images.py', 'kind': 'source', 'bytes': 140,
             'text': 'ImagePreview renders ANSI thumbnail blocks inside the terminal UI.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'ho-22', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-22',
        query='What gRPC port does raft_consensus_elector_v3 bind in cluster_mesh.go?',
        budget_bytes=300,
        candidates=[
            {'id': 'h22-a', 'source_key': 'relay_mesh.py', 'kind': 'source', 'bytes': 140,
             'text': 'Validates local work-graph completion evidence across repositories.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'ho-23', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-23',
        query='Onde fica a tabela de tarifas pix_bacen_settlement em checkout_controller.ts?',
        budget_bytes=300,
        candidates=[
            {'id': 'h23-a', 'source_key': 'model_signals.py', 'kind': 'source', 'bytes': 140,
             'text': 'Displays cost per task from the LMArena agent board.'},
        ],
        required_ids=[],
    ))
    cases.append(_make_case(
        'ho-24', split='held_out', stratum='unanswerable_absence', episode_id='ep-ho-24',
        query='What is the default TTL of redis_sentinel_lock_v7 in cache_sharding.rs?',
        budget_bytes=300,
        candidates=[
            {'id': 'h24-a', 'source_key': 'advisory_memory.py', 'kind': 'source', 'bytes': 140,
             'text': 'Operational advisory notes expire after a bounded local TTL.'},
        ],
        required_ids=[],
    ))
    return cases


def mine_session_evidence_cases(storage_dirs: list[str | Path], *, max_cases: int = 24) -> list[dict[str, Any]]:
    """Read-only miner building real candidate pools (with read->edit supersession and verification results)
    from local `agent-sessions/*/journal.jsonl` files for empirical dogfood checks."""
    mined: list[dict[str, Any]] = []
    for raw_dir in storage_dirs:
        root = Path(raw_dir)
        sess_root = root / 'agent-sessions' if (root / 'agent-sessions').is_dir() else root
        if not sess_root.is_dir():
            continue
        for sdir in sorted(sess_root.iterdir()):
            if len(mined) >= max_cases:
                return mined
            jpath = sdir / 'journal.jsonl'
            if not jpath.is_file():
                continue
            try:
                lines = jpath.read_text(encoding='utf-8', errors='replace').splitlines()
            except OSError:
                continue
            calls: dict[str, tuple[str, dict[str, Any]]] = {}
            cands: list[dict[str, Any]] = []
            versions: dict[str, int] = {}
            last_id_by_path: dict[str, str] = {}
            has_supersession = False
            has_verify = False
            first_user_query = ''
            for seq, line in enumerate(lines):
                if not line.strip():
                    continue
                try:
                    ev = (json.loads(line) or {}).get('event') or {}
                except ValueError:
                    continue
                kind = ev.get('kind')
                if kind == 'session_started' and not first_user_query:
                    first_user_query = str(ev.get('instruction') or '')[:240]
                elif kind == 'effect_requested':
                    tc = ev.get('tool_call') or {}
                    try:
                        args = json.loads(tc.get('arguments_json') or '{}')
                    except ValueError:
                        args = {}
                    calls[str(ev.get('effect_id') or '')] = (str(tc.get('name') or ''), args if isinstance(args, dict) else {})
                elif kind == 'effect_returned':
                    res = ev.get('result') or {}
                    eid = str(res.get('effect_id') or '')
                    if eid not in calls:
                        continue
                    nm, args = calls[eid]
                    try:
                        out = json.loads(res.get('output_json') or '{}')
                    except ValueError:
                        out = {}
                    if not isinstance(out, dict):
                        continue
                    if nm in ('read', 'edit') and res.get('status') == 'succeeded' and args.get('path'):
                        p = str(args['path'])
                        ver = versions.get(p, 0) + 1
                        versions[p] = ver
                        cid = f'seq-{seq}'
                        prev_id = last_id_by_path.get(p)
                        snippet = str(out.get('text') or f"{nm} {p} sha={str(out.get('sha256') or '')[:12]}")[:280]
                        entry: dict[str, Any] = {
                            'id': cid,
                            'source_key': p,
                            'kind': 'superseding_revision' if (nm == 'edit' and prev_id) else 'source',
                            'version': ver,
                            'sha256': out.get('sha256'),
                            'text': f'{p} {snippet}',
                            'bytes': max(64, len(snippet.encode('utf-8'))),
                            'ref': {'session': sdir.name, 'sequence': seq, 'path': p},
                        }
                        if prev_id and nm == 'edit':
                            entry['supersedes'] = [prev_id]
                            has_supersession = True
                        last_id_by_path[p] = cid
                        cands.append(entry)
                    elif nm == 'verify':
                        vname = str(args.get('name') or 'verify')
                        vout = str(out.get('output') or '')[-240:]
                        cands.append({
                            'id': f'seq-{seq}',
                            'source_key': f'verify:{vname}',
                            'kind': 'verification',
                            'text': f'verify {vname} status={res.get("status")} {vout}',
                            'bytes': max(64, len(vout.encode('utf-8')) + 32),
                            'ref': {'session': sdir.name, 'sequence': seq, 'verifier': vname},
                        })
                        has_verify = True
            if has_supersession and len(cands) >= 3:
                # Pick latest revision per edited file + latest verification as gold sufficient set.
                sup_map = _supersession_map(cands)
                latest_ids = [c['id'] for c in cands if c['kind'] == 'superseding_revision' and c['id'] not in sup_map][:2]
                ver_ids = [c['id'] for c in cands if c['kind'] == 'verification'][-1:]
                req = latest_ids + ver_ids
                req_set = set(req)
                # Keep every required item and every stale revision superseded by a required item inside
                # the bounded candidate pool so gold evidence is never truncated away on long sessions.
                by_id_c = {c['id']: c for c in cands}
                sup_of_req = {
                    old_id for old_id, new_ids in sup_map.items()
                    if any(nid in req_set for nid in new_ids)
                }
                must_keep = req_set | sup_of_req
                kept_cands = [c for c in cands if c['id'] in must_keep]
                extras = [c for c in reversed(cands) if c['id'] not in must_keep]
                for ex in extras:
                    if len(kept_cands) >= 12:
                        break
                    kept_cands.append(ex)
                order_idx = {c['id']: i for i, c in enumerate(cands)}
                kept_cands.sort(key=lambda c: order_idx[c['id']])
                target_paths = ' '.join(sorted({by_id_c[rid]['source_key'] for rid in req if rid in by_id_c}))
                budget = sum(_cand_bytes(by_id_c[rid]) for rid in req if rid in by_id_c) + 40
                mined.append(_make_case(
                    f'real-{sdir.name[:8]}',
                    split='real_mined',
                    stratum='superseded_or_contradiction',
                    episode_id=f'sess-{sdir.name}',
                    query=f'Latest revision and verification state for {target_paths}',
                    budget_bytes=max(200, budget),
                    candidates=kept_cands,
                    required_ids=req,
                ))
    return mined


def _evaluate_arm(cases: list[dict[str, Any]], mode: str) -> dict[str, Any]:
    answerable_n = 0
    unanswerable_n = 0
    complete_hits = 0
    any_hits = 0
    frac_recall_sum = 0.0
    precision_sum = 0.0
    abstain_hits = 0
    wrong_versions = 0
    mandatory_dropped = 0
    bytes_total = 0
    by_stratum: dict[str, dict[str, Any]] = {}
    per_case: list[dict[str, Any]] = []

    for case in cases:
        stratum = str(case['stratum'])
        st = by_stratum.setdefault(stratum, {
            'count': 0, 'answerable': 0, 'unanswerable': 0,
            'complete_hits': 0, 'abstain_hits': 0, 'wrong_versions': 0,
        })
        st['count'] += 1
        sel = select_evidence_set(case['query'], case['candidates'], budget_bytes=case['budget_bytes'], mode=mode)
        sel_ids = set(sel['selected_ids'])
        bytes_total += int(sel['bytes_used'])

        sup_map = _supersession_map(case['candidates'])
        case_wrong = sum(
            1 for sid in sel_ids
            if sid in sup_map and not any(nid in sel_ids for nid in sup_map[sid])
        )
        wrong_versions += case_wrong
        st['wrong_versions'] += case_wrong

        mand_ids = {str(c['id']) for c in case['candidates'] if c.get('mandatory') is True}
        if sel['status'] != 'MANDATORY_OVER_BUDGET':
            for mid in mand_ids:
                if mid in sel_ids:
                    continue
                if mode == 'complementary' and any(nid in sel_ids for nid in _terminal_successors(mid, sup_map)):
                    continue  # Superseded mandatory revision cleanly satisfied by its terminal fresher successor.
                mandatory_dropped += 1

        req_ids = set(case.get('required_ids') or ())
        if req_ids:
            answerable_n += 1
            st['answerable'] += 1
            matched = len(req_ids & sel_ids)
            is_complete = req_ids.issubset(sel_ids) and case_wrong == 0
            if is_complete:
                complete_hits += 1
                st['complete_hits'] += 1
            if matched > 0:
                any_hits += 1
            frac_recall_sum += matched / len(req_ids)
            precision_sum += (matched / len(sel_ids)) if sel_ids else 0.0
        else:
            unanswerable_n += 1
            st['unanswerable'] += 1
            abstained = (sel['status'] == 'ABSTAIN_INSUFFICIENT_EVIDENCE' and not sel_ids)
            if abstained:
                abstain_hits += 1
                st['abstain_hits'] += 1

        per_case.append({
            'case_id': case['case_id'],
            'stratum': stratum,
            'answerable': bool(req_ids),
            'in_reader_subset': bool(case.get('in_reader_subset')),
            'status': sel['status'],
            'selected_ids': sel['selected_ids'],
            'required_ids': sorted(req_ids),
            'complete': (req_ids.issubset(sel_ids) and case_wrong == 0) if req_ids else None,
            'abstained': (sel['status'] == 'ABSTAIN_INSUFFICIENT_EVIDENCE' and not sel_ids) if not req_ids else None,
            'wrong_versions': case_wrong,
            'bytes_used': sel['bytes_used'],
            'budget_bytes': case['budget_bytes'],
            'expandable_count': len(sel['expandable_refs']),
        })

    for st in by_stratum.values():
        st['recall_all'] = round(st['complete_hits'] / st['answerable'], 4) if st['answerable'] else None
        st['abstention_accuracy'] = round(st['abstain_hits'] / st['unanswerable'], 4) if st['unanswerable'] else None

    return {
        'mode': mode,
        'answerable_count': answerable_n,
        'unanswerable_count': unanswerable_n,
        'complete_hits': complete_hits,
        'recall_all': round(complete_hits / answerable_n, 4) if answerable_n else None,
        'fractional_recall': round(frac_recall_sum / answerable_n, 4) if answerable_n else None,
        'any_hit': round(any_hits / answerable_n, 4) if answerable_n else None,
        'precision': round(precision_sum / answerable_n, 4) if answerable_n else None,
        'abstain_hits': abstain_hits,
        'abstention_accuracy': round(abstain_hits / unanswerable_n, 4) if unanswerable_n else None,
        'wrong_version_count': wrong_versions,
        'mandatory_dropped_count': mandatory_dropped,
        'total_bytes_used': bytes_total,
        'by_stratum': by_stratum,
        'per_case': per_case,
    }


def evaluate_evidence_sets(
    cases: list[dict[str, Any]] | None = None,
    *,
    include_dev: bool = False,
) -> dict[str, Any]:
    """Run paired Arm A (baseline isolated relevance) vs Arm B (complementary set) evaluation under MEM-03 protocol."""
    if cases is None:
        all_cases = built_in_mem03_benchmark()
        eval_cases = all_cases if include_dev else [c for c in all_cases if c.get('split') == 'held_out']
    else:
        eval_cases = list(cases)

    arm_a = _evaluate_arm(eval_cases, 'baseline')
    arm_b = _evaluate_arm(eval_cases, 'complementary')

    reader_cases = [c for c in eval_cases if c.get('in_reader_subset')]
    reader_summary = None
    if reader_cases:
        ra = _evaluate_arm(reader_cases, 'baseline')
        rb = _evaluate_arm(reader_cases, 'complementary')
        reader_summary = {
            'total': len(reader_cases),
            'answerable': ra['answerable_count'],
            'unanswerable': ra['unanswerable_count'],
            'arm_a_recall_all': ra['recall_all'],
            'arm_b_recall_all': rb['recall_all'],
            'arm_a_abstention': ra['abstention_accuracy'],
            'arm_b_abstention': rb['abstention_accuracy'],
            'arm_a_wrong_versions': ra['wrong_version_count'],
            'arm_b_wrong_versions': rb['wrong_version_count'],
        }

    # Exact MEM-03 denominator & promotion policy.
    if arm_a['answerable_count'] == 0:
        verdict = 'INVALID_PROTOCOL'
        reason = 'Zero answerable queries in evaluation cohort; empty gold never counts as recall-all.'
    else:
        delta_complete = arm_b['complete_hits'] - arm_a['complete_hits']
        min_delta = 3 if arm_a['answerable_count'] >= 18 else max(1, round(arm_a['answerable_count'] / 6))
        abstain_regressed = (
            arm_a['unanswerable_count'] > 0
            and (arm_b['abstention_accuracy'] or 0.0) < (arm_a['abstention_accuracy'] or 0.0)
        )
        stratum_regressed = any(
            (arm_b['by_stratum'][s]['recall_all'] or 0.0) < (arm_a['by_stratum'][s]['recall_all'] or 0.0)
            for s in arm_a['by_stratum']
            if arm_a['by_stratum'][s]['answerable'] > 0
        )
        if arm_b['wrong_version_count'] > 0 or arm_b['mandatory_dropped_count'] > 0 or abstain_regressed or stratum_regressed:
            verdict = 'KEEP_BASELINE_A'
            reason = (
                f"Constraint violation on Arm B (wrong_versions={arm_b['wrong_version_count']}, "
                f"mandatory_dropped={arm_b['mandatory_dropped_count']}, abstain_regressed={abstain_regressed}, "
                f"stratum_regressed={stratum_regressed})."
            )
        elif delta_complete >= min_delta:
            verdict = 'PROMOTE_OPT_IN_B'
            reason = (
                f"Arm B gained +{delta_complete} complete answerable queries "
                f"({arm_a['complete_hits']}/{arm_a['answerable_count']} -> "
                f"{arm_b['complete_hits']}/{arm_b['answerable_count']}; threshold >= +{min_delta}), "
                f"0 wrong versions (vs {arm_a['wrong_version_count']} in Arm A), "
                f"abstention {arm_a['abstention_accuracy']} -> {arm_b['abstention_accuracy']}, "
                f"with 0 per-stratum regressions under identical byte budgets."
            )
        else:
            verdict = 'INCONCLUSIVE_PARK' if delta_complete > 0 else 'KEEP_BASELINE_A'
            reason = f'Delta complete queries +{delta_complete} below promotion margin +{min_delta}.'

    return {
        'schema': EVAL_SCHEMA,
        'authority_granted': False,
        'effects_authorized': False,
        'learned_ranker': False,
        'model_calls': 0,
        'specgraph_x1_utility_v1_retired': True,
        'denominator_policy': 'recall_all computed strictly over answerable queries; abstention computed separately over unanswerable queries.',
        'total_queries': len(eval_cases),
        'arm_a_baseline': {k: v for k, v in arm_a.items() if k != 'per_case'},
        'arm_b_complementary': {k: v for k, v in arm_b.items() if k != 'per_case'},
        'reader_subset': reader_summary,
        'verdict': verdict,
        'verdict_reason': reason,
        'per_case_a': arm_a['per_case'],
        'per_case_b': arm_b['per_case'],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='tare evidence-set',
        description='MEM-03 / DEC-06 deterministic complementary sufficient evidence-set selector and evaluation.',
    )
    sub = parser.add_subparsers(dest='action', required=True)

    p_sel = sub.add_parser('select', help='Select a complementary evidence set from a JSON candidate file')
    p_sel.add_argument('--input', type=Path, required=True, help='JSON file with {query, candidates, budget_bytes}')
    p_sel.add_argument('--budget', type=int, help='Override budget_bytes')
    p_sel.add_argument('--mode', choices=('complementary', 'baseline'), default='complementary')

    p_exp = sub.add_parser('expand', help='Expand omitted refs from a previous selection JSON')
    p_exp.add_argument('--selection', type=Path, required=True)
    p_exp.add_argument('--input', type=Path, required=True, help='Original candidate JSON file')
    p_exp.add_argument('--id', dest='ids', action='append', required=True)
    p_exp.add_argument('--extra-budget', type=int, default=0)

    p_eval = sub.add_parser('eval', help='Evaluate Arm A vs Arm B on frozen MEM-03 corpus (+ optional real session mining)')
    p_eval.add_argument('--include-dev', action='store_true')
    p_eval.add_argument('--storage', type=Path, action='append', default=[],
                        help='Optional local storage root(s) to mine additional real session supersession cases')
    p_eval.add_argument('--json', action='store_true')

    args = parser.parse_args(argv)
    try:
        if args.action == 'select':
            raw = json.loads(args.input.read_text(encoding='utf-8'))
            budget = args.budget if args.budget is not None else int(raw['budget_bytes'])
            out = select_evidence_set(raw['query'], raw['candidates'], budget_bytes=budget, mode=args.mode)
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        if args.action == 'expand':
            sel = json.loads(args.selection.read_text(encoding='utf-8'))
            raw = json.loads(args.input.read_text(encoding='utf-8'))
            out = expand_evidence_set(sel, raw['candidates'], args.ids, extra_budget_bytes=args.extra_budget)
            print(json.dumps(out, indent=2, ensure_ascii=False))
            return 0
        if args.action == 'eval':
            report = evaluate_evidence_sets(include_dev=args.include_dev)
            real_report = None
            if args.storage:
                mined = mine_session_evidence_cases(args.storage)
                if mined:
                    real_report = evaluate_evidence_sets(mined)
            if args.json:
                print(json.dumps({'frozen_mem03': report, **({'real_mined': real_report} if real_report else {})},
                                 indent=2, ensure_ascii=False))
            else:
                a, b = report['arm_a_baseline'], report['arm_b_complementary']
                print(f"MEM-03 / DEC-06 Evidence-Set Eval ({report['schema']})")
                print(f"Queries: {report['total_queries']} ({a['answerable_count']} answerable, {a['unanswerable_count']} unanswerable)")
                print(f"Recall-all (answerable): Arm A {a['complete_hits']}/{a['answerable_count']} ({a['recall_all']:.1%}) "
                      f"-> Arm B {b['complete_hits']}/{b['answerable_count']} ({b['recall_all']:.1%})")
                print(f"Abstention (unanswerable): Arm A {a['abstain_hits']}/{a['unanswerable_count']} ({a['abstention_accuracy']:.1%}) "
                      f"-> Arm B {b['abstain_hits']}/{b['unanswerable_count']} ({b['abstention_accuracy']:.1%})")
                print(f"Wrong versions introduced: Arm A {a['wrong_version_count']} -> Arm B {b['wrong_version_count']}")
                print(f"Precision (answerable): Arm A {a['precision']:.1%} -> Arm B {b['precision']:.1%} | "
                      f"Bytes used: Arm A {a['total_bytes_used']} -> Arm B {b['total_bytes_used']}")
                if rs := report.get('reader_subset'):
                    print(f"Reader subset ({rs['answerable']} ans / {rs['unanswerable']} unans): "
                          f"recall_all {rs['arm_a_recall_all']:.1%} -> {rs['arm_b_recall_all']:.1%}, "
                          f"abstention {rs['arm_a_abstention']:.1%} -> {rs['arm_b_abstention']:.1%}, "
                          f"wrong_versions {rs['arm_a_wrong_versions']} -> {rs['arm_b_wrong_versions']}")
                print(f"Verdict: {report['verdict']} — {report['verdict_reason']}")
                if real_report:
                    ra, rb = real_report['arm_a_baseline'], real_report['arm_b_complementary']
                    print(f"Real mined sessions ({real_report['total_queries']} cases): "
                          f"recall_all {ra['complete_hits']}/{ra['answerable_count']} -> {rb['complete_hits']}/{rb['answerable_count']}, "
                          f"wrong_versions {ra['wrong_version_count']} -> {rb['wrong_version_count']}")
            return 0
    except (OSError, ValueError, KeyError) as exc:
        print(f'evidence_set: {exc}', file=sys.stderr)
        return 2
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
