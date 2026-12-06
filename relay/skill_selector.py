"""Deterministic lexical skill selection with bounded shortlist, hard eligibility filtering,
and explicit 5-state abstention (SKL-06 Corte A / PA-04).

Zero model calls and zero token spend: filters strictly by role policy, per-skill allowed_roles,
and verified backing snapshot integrity before scoring lightweight metadata (explicit triggers,
skill_id, skill_name, description, and top-level headings). Full SKILL.md bodies are never loaded
into the selector context; ineligible skills never become eligible through lexical scores.
"""
from __future__ import annotations

import hashlib
import math
import re
import unicodedata

from . import managed_skills as _managed
from . import skill_bundles as _bundles

SCHEMA = 'tare.tools/skill-selection/1'
METHOD = 'deterministic_lexical_v1'
SEMANTIC_FALLBACK_METHOD = 'lexical_plus_semantic_fallback_v1'
SEMANTIC_SELECT_THRESHOLD = 0.55
SEMANTIC_AMBIGUITY_MARGIN = 0.12
STATES = ('selected', 'no_skill', 'ambiguous', 'unavailable', 'error')

MAX_SHORTLIST = 5
MAX_AUTO_SELECTED = 3
SHORTLIST_THRESHOLD = 2.0
SELECT_THRESHOLD = 4.0
AMBIGUITY_MARGIN = 1.5
AMBIGUITY_TERM_OVERLAP = 0.7
MAX_IDF = 1.6

# Bilingual (EN + PT-BR) filler words ignored during lexical matching so ordinary phrasing abstains cleanly.
_STOPWORDS = frozenset({
    'a', 'about', 'after', 'all', 'also', 'an', 'and', 'any', 'are', 'as', 'at', 'be', 'before',
    'both', 'but', 'by', 'can', 'could', 'do', 'each', 'every', 'for', 'from', 'has', 'have',
    'help', 'how', 'in', 'into', 'is', 'it', 'just', 'me', 'more', 'most', 'my', 'need', 'no',
    'not', 'of', 'on', 'one', 'only', 'or', 'other', 'our', 'out', 'over', 'please', 'run', 'same',
    'see', 'should', 'some', 'such', 'than', 'that', 'the', 'their', 'them', 'then', 'there',
    'these', 'they', 'this', 'to', 'use', 'using', 'very', 'want', 'we', 'well', 'what', 'when',
    'where', 'which', 'will', 'with', 'without', 'work', 'would', 'you', 'your',
    'ao', 'aos', 'aqui', 'as', 'ate', 'com', 'como', 'criar', 'da', 'das', 'de', 'dele', 'dela',
    'depois', 'do', 'dos', 'ela', 'ele', 'em', 'entre', 'era', 'essa', 'esse', 'esta', 'este',
    'eu', 'fazer', 'faz', 'foi', 'isso', 'isto', 'ja', 'mais', 'mas', 'me', 'meu', 'minha', 'na',
    'nao', 'nas', 'nem', 'no', 'nos', 'nossa', 'nosso', 'num', 'numa', 'os', 'ou', 'para', 'pela',
    'pelo', 'pode', 'por', 'pra', 'preciso', 'qual', 'quando', 'que', 'quem', 'quero', 'se', 'sem',
    'ser', 'seu', 'sua', 'tambem', 'tem', 'ter', 'toda', 'todo', 'tudo', 'um', 'uma', 'usar', 'vai',
    'ver', 'voce',
})

_TOKEN_RE = re.compile(r'[a-z0-9]{2,}')
_HEADING_RE = re.compile(r'^#{1,3}\s+(.+)$', re.MULTILINE)
_NEG_DESC_CLAUSE_RE = re.compile(
    r'(?:^|[.;\n])\s*(?:not\s+for\b|do\s+not\s+use\b|don\'?t\s+use\b|never\s+use\b|nao\s+usar\b|nao\s+serve\s+para\b).*$',
    re.IGNORECASE | re.DOTALL,
)


def _fold(text: str) -> str:
    """Lowercase ASCII-folded normalization so Portuguese diacritics match cleanly."""
    norm = unicodedata.normalize('NFKD', text or '')
    return norm.encode('ascii', 'ignore').decode('ascii').lower()


def _tokenize(text: str) -> list[str]:
    folded = _fold(text)
    tokens: list[str] = []
    seen: set[str] = set()
    for raw in _TOKEN_RE.findall(folded):
        if raw in _STOPWORDS:
            continue
        if raw not in seen:
            seen.add(raw)
            tokens.append(raw)
    return tokens


def _extract_headings(text: str, limit: int = 12) -> list[str]:
    headings: list[str] = []
    for match in _HEADING_RE.finditer(text or ''):
        h = match.group(1).strip()
        if h:
            headings.append(h[:120])
        if len(headings) >= limit:
            break
    return headings


def _build_lightweight_record(view: dict) -> dict:
    """Extract only lightweight metadata for lexical scoring (never passes full SKILL.md body downstream)."""
    sid = view['skill_id']
    slug_tokens = set(_tokenize(sid.replace('-', ' ').replace('_', ' ')))
    name_tokens = set(_tokenize(view.get('skill_name', '')))
    desc_positive = _NEG_DESC_CLAUSE_RE.sub('', _fold(view.get('description', '')))
    desc_tokens = set(_tokenize(desc_positive))
    headings = _extract_headings(view.get('effective_text', ''))
    heading_tokens = set(_tokenize(' '.join(headings)))
    triggers = [_fold(t).strip() for t in (view.get('triggers') or ()) if isinstance(t, str) and t.strip()]
    trigger_tokens = set()
    for t in triggers:
        trigger_tokens.update(_tokenize(t))
    return {
        'skill_id': sid,
        'skill_name': view.get('skill_name', sid),
        'description': view.get('description', ''),
        'effective_sha256': view['effective_sha256'],
        'effective_roles': list(view['effective_roles']),
        'allowed_roles': list(view['allowed_roles']),
        'disabled_by_policy_roles': list(view.get('disabled_by_policy_roles') or ()),
        'bundle_id': view['origin']['bundle_id'],
        'snapshot_id': view['origin']['snapshot_id'],
        'triggers': triggers,
        'trigger_tokens': trigger_tokens,
        'slug_folded': _fold(sid),
        'slug_tokens': slug_tokens,
        'name_tokens': name_tokens,
        'desc_tokens': desc_tokens,
        'heading_tokens': heading_tokens,
    }


def _has_exact_phrase(text_folded: str, phrase: str) -> bool:
    return len(phrase) >= 2 and bool(re.search(rf'(?<![a-z0-9]){re.escape(phrase)}(?![a-z0-9])', text_folded))


def _tokens_without_other_compound_slugs(
    query_folded: str,
    own_slug: str,
    matched_compound_slugs: list[str],
    default_tokens: list[str],
) -> list[str]:
    others = [s for s in matched_compound_slugs if s != own_slug]
    if not others:
        return default_tokens
    masked = query_folded
    for other in others:
        masked = re.sub(rf'(?<![a-z0-9]){re.escape(other)}(?![a-z0-9])', ' ', masked)
    return _tokenize(masked)


def _score_record(
    rec: dict,
    *,
    query_folded: str,
    query_tokens: list[str],
    idf_map: dict[str, float],
) -> tuple[float, list[str], list[str]]:
    """Deterministic lexical score across triggers, slug, name, description, and headings."""
    score = 0.0
    matched_terms: list[str] = []
    matched_fields: list[str] = []
    seen_terms: set[str] = set()
    seen_fields: set[str] = set()

    def add_match(term: str, field: str):
        if term not in seen_terms:
            seen_terms.add(term)
            matched_terms.append(term)
        if field not in seen_fields:
            seen_fields.add(field)
            matched_fields.append(field)

    # 1. Explicit triggers (phrase match or exact token match).
    for trig in rec['triggers']:
        if _has_exact_phrase(query_folded, trig):
            score += 5.0
            add_match(trig, 'trigger')

    # 2. Exact full skill_id slug mention in prompt (e.g. "use pxl-pixel-art").
    slug = rec['slug_folded']
    if len(slug) >= 3 and _has_exact_phrase(query_folded, slug):
        score += 6.0
        add_match(slug, 'skill_id')

    # 3. Token-level weighted lexical matching with gentle IDF multiplier.
    # Multi-token slugs/names scale per-token weights so a single shared prefix (e.g. kiro-*, ponytail-*)
    # never crosses SELECT_THRESHOLD on its own while multi-token matches still select cleanly.
    slug_weight = 4.0 if len(rec['slug_tokens']) <= 1 else 2.0
    name_weight = 3.0 if len(rec['name_tokens']) <= 1 else 1.8
    for tok in query_tokens:
        idf = idf_map.get(tok, 1.0)
        if tok in rec['trigger_tokens'] and tok not in seen_terms:
            score += 3.5 * idf
            add_match(tok, 'trigger')
        elif tok in rec['slug_tokens']:
            score += slug_weight * idf
            add_match(tok, 'skill_id')
        elif tok in rec['name_tokens']:
            score += name_weight * idf
            add_match(tok, 'skill_name')
        elif tok in rec['desc_tokens']:
            score += 1.5 * idf
            add_match(tok, 'description')
        elif tok in rec['heading_tokens']:
            score += 1.0 * idf
            add_match(tok, 'heading')

    return round(score, 3), matched_terms, matched_fields


def _term_overlap(terms_a: list[str], terms_b: list[str]) -> float:
    sa, sb = set(terms_a), set(terms_b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / float(min(len(sa), len(sb)))


# Compact bilingual (EN + PT-BR) concept stems used ONLY by the opt-in local semantic fallback
# when deterministic lexical scoring abstains (`no_skill` / `ambiguous`).
_CONCEPT_CLUSTERS = (
    ('pixel', 'sprite', 'sprites', 'tileset', 'tilemap', 'canvas', 'retro', '8bit', '16bit', 'pxl', 'arte', 'desenhar', 'desenho', 'personagem'),
    ('audio', 'sound', 'sfx', 'voice', 'synth', 'synthesizer', 'melody', 'music', 'wav', 'ogg', 'midi', 'jingle', 'som', 'voz', 'trilha', 'efeito'),
    ('binary', 'executable', 'pe', 'elf', 'disassembly', 'decompile', 'ghidra', 'reverse', 'symbols', 'imports', 'binario', 'engenharia', 'reversa', 'executavel'),
    ('database', 'sql', 'schema', 'migration', 'migrations', 'postgres', 'sqlite', 'table', 'index', 'banco', 'migracao', 'tabela'),
    ('security', 'vulnerability', 'cve', 'secret', 'secrets', 'owasp', 'xss', 'sqli', 'seguranca', 'vulnerabilidade', 'auditoria'),
    ('release', 'changelog', 'semver', 'wheel', 'package', 'publish', 'tag', 'versao', 'empacotar', 'publicar'),
    ('accessibility', 'a11y', 'wcag', 'aria', 'contrast', 'screenreader', 'keyboard', 'acessibilidade', 'contraste'),
)
_STEM_TO_CONCEPT = {
    word: f'__concept_{idx}'
    for idx, cluster in enumerate(_CONCEPT_CLUSTERS)
    for word in cluster
}


def _semantic_features(text: str) -> set[str]:
    """Build lightweight concept + token + char-4gram features for deterministic local semantic fallback."""
    tokens = _tokenize(text)
    feats: set[str] = set()
    for tok in tokens:
        feats.add(tok)
        if tok in _STEM_TO_CONCEPT:
            feats.add(_STEM_TO_CONCEPT[tok])
        if len(tok) >= 5:
            feats.add(tok[:5])
            for i in range(len(tok) - 3):
                feats.add('~' + tok[i:i + 4])
    return feats


def default_semantic_ranker(query: str, candidates: list[dict]) -> dict:
    """Zero-token deterministic local semantic fallback over lightweight metadata only (never loads SKILL.md bodies)."""
    q_tokens = _tokenize(query)
    q_concepts = {_STEM_TO_CONCEPT[t] for t in q_tokens if t in _STEM_TO_CONCEPT}
    q_feats = _semantic_features(query)
    scores: dict[str, float] = {}
    if not q_feats:
        return {'scores': scores, 'tokens': {'input': 0, 'output': 0}, 'cost_usd': 0.0}
    for cand in candidates:
        sid = cand['skill_id']
        meta_text = ' '.join([
            sid.replace('-', ' ').replace('_', ' '),
            cand.get('skill_name', ''),
            _NEG_DESC_CLAUSE_RE.sub('', _fold(cand.get('description', ''))),
            ' '.join(cand.get('triggers') or ()),
        ])
        c_tokens = _tokenize(meta_text)
        c_concepts = {_STEM_TO_CONCEPT[t] for t in c_tokens if t in _STEM_TO_CONCEPT}
        c_feats = _semantic_features(meta_text)
        if not c_feats:
            scores[sid] = 0.0
            continue
        # Require multi-token concept evidence or corroborating lexical/char-gram alignment so a single
        # broad domain-adjacent word (e.g. "canvas" or "keyboard") cannot cross SEMANTIC_SELECT_THRESHOLD alone.
        concept_hits = len(q_concepts & c_concepts)
        q_matched_domain_words = sum(1 for t in q_tokens if t in _STEM_TO_CONCEPT and _STEM_TO_CONCEPT[t] in c_concepts)
        concept_score = 0.56 if q_matched_domain_words >= 2 else (0.34 if concept_hits >= 1 else 0.0)
        token_overlap = len(set(q_tokens) & set(c_tokens)) / float(max(1, min(len(q_tokens), len(c_tokens))))
        gram_inter = len(q_feats & c_feats)
        gram_cos = gram_inter / float(math.sqrt(len(q_feats) * len(c_feats)))
        score = min(1.0, concept_score + (0.25 * token_overlap) + (0.45 * gram_cos))
        scores[sid] = round(score, 4)
    return {'scores': scores, 'tokens': {'input': 0, 'output': 0}, 'cost_usd': 0.0}


def select_skills(
    query: str,
    *,
    project=None,
    role: str | None = None,
    max_shortlist: int = MAX_SHORTLIST,
    max_selected: int = MAX_AUTO_SELECTED,
    storage_root=None,
    safe: bool = False,
    semantic_fallback: bool = False,
    semantic_ranker=None,
) -> dict:
    """Deterministically rank eligible managed skills into a bounded shortlist with explicit 5-state abstention.

    Hard eligibility gates (`role_policy` ∩ `allowed_roles`, plus verified backing snapshots for shortlisted
    candidates) are enforced before selection: an ineligible skill never becomes eligible by lexical score.
    """
    if role is not None:
        role = _managed._validate_role(role)
    if not isinstance(max_shortlist, int) or not 1 <= max_shortlist <= MAX_SHORTLIST:
        raise ValueError(f'max_shortlist must be an integer between 1 and {MAX_SHORTLIST}')
    if not isinstance(max_selected, int) or not 1 <= max_selected <= MAX_AUTO_SELECTED:
        raise ValueError(f'max_selected must be an integer between 1 and {MAX_AUTO_SELECTED}')
    if type(semantic_fallback) is not bool:
        raise ValueError('semantic_fallback must be a boolean')
    if semantic_ranker is not None and not callable(semantic_ranker):
        raise ValueError('semantic_ranker must be callable')

    query_text = query if isinstance(query, str) else ''
    query_sha = hashlib.sha256(query_text.encode('utf-8')).hexdigest()

    def _error_receipt(msg: str) -> dict:
        return {
            'schema': SCHEMA,
            'method': METHOD,
            'authority': 'NONE',
            'effects_authorized': False,
            'status': 'error',
            'reason': 'selector_technical_error',
            'role': role,
            'query_sha256': query_sha,
            'catalog_sha256': None,
            'eligible_count': 0,
            'selected_ids': [],
            'shortlist': [],
            'unavailable_matches': [],
            'fallback_used': False,
            'fallback_tokens': {'input': 0, 'output': 0},
            'fallback_cost_usd': 0.0,
            'error': msg,
        }

    if not query_text.strip():
        if safe:
            return _error_receipt('Selection query must be a non-empty string')
        raise ValueError('Selection query must be a non-empty string')

    try:
        store = _managed.load_store(storage_root=storage_root)
        catalog_sha = _managed.catalog_index_fingerprint(project=project, storage_root=storage_root)
    except (OSError, ValueError) as exc:
        if safe:
            return _error_receipt(str(exc))
        raise

    eligible_records: list[dict] = []
    ineligible_records: list[tuple[dict, str]] = []

    for sid in sorted(store['skills']):
        try:
            view = _managed.effective_view(
                sid, project=project, role=role, include_status=False, storage_root=storage_root,
            )
        except (OSError, ValueError) as exc:
            if safe:
                return _error_receipt(f'Failed to resolve managed skill {sid!r}: {exc}')
            raise
        rec = _build_lightweight_record(view)
        if role is not None:
            ra = view['role_access']
            if ra['allowed']:
                eligible_records.append(rec)
            else:
                ineligible_records.append((rec, ra['reason']))
        else:
            if view['effective_roles']:
                eligible_records.append(rec)
            else:
                reason = 'role_disabled_by_policy' if view.get('disabled_by_policy_roles') else 'no_allowed_roles'
                ineligible_records.append((rec, reason))

    query_folded = _fold(query_text)
    query_tokens = _tokenize(query_text)
    all_records = eligible_records + [r for r, _ in ineligible_records]
    n_docs = max(1, len(all_records))
    doc_freq: dict[str, int] = {}
    for rec in all_records:
        vocab = rec['trigger_tokens'] | rec['slug_tokens'] | rec['name_tokens'] | rec['desc_tokens'] | rec['heading_tokens']
        for tok in vocab:
            doc_freq[tok] = doc_freq.get(tok, 0) + 1
    idf_map = {
        tok: round(min(MAX_IDF, 1.0 + math.log((1.0 + n_docs) / (1.0 + doc_freq.get(tok, 0))) / 2.0), 3)
        for tok in query_tokens
    }

    matched_compound_slugs = sorted(
        {
            rec['slug_folded']
            for rec in all_records
            if ('-' in rec['slug_folded'] or '_' in rec['slug_folded'])
            and len(rec['slug_folded']) >= 3
            and _has_exact_phrase(query_folded, rec['slug_folded'])
        },
        key=len,
        reverse=True,
    )

    scored_eligible: list[dict] = []
    for rec in eligible_records:
        rec_tokens = _tokens_without_other_compound_slugs(
            query_folded, rec['slug_folded'], matched_compound_slugs, query_tokens,
        )
        score, terms, fields = _score_record(
            rec, query_folded=query_folded, query_tokens=rec_tokens, idf_map=idf_map,
        )
        if score >= SHORTLIST_THRESHOLD:
            scored_eligible.append({
                'skill_id': rec['skill_id'],
                'skill_name': rec['skill_name'],
                'score': score,
                'matched_terms': terms,
                'matched_fields': fields,
                'effective_roles': rec['effective_roles'],
                'effective_sha256': rec['effective_sha256'],
                'meets_threshold': score >= SELECT_THRESHOLD,
                '_bundle_id': rec['bundle_id'],
                '_snapshot_id': rec['snapshot_id'],
            })

    scored_eligible.sort(key=lambda item: (-item['score'], item['skill_id']))

    unavailable_matches: list[dict] = []
    for rec, inelig_reason in ineligible_records:
        rec_tokens = _tokens_without_other_compound_slugs(
            query_folded, rec['slug_folded'], matched_compound_slugs, query_tokens,
        )
        score, terms, fields = _score_record(
            rec, query_folded=query_folded, query_tokens=rec_tokens, idf_map=idf_map,
        )
        if score >= SELECT_THRESHOLD:
            unavailable_matches.append({
                'skill_id': rec['skill_id'],
                'skill_name': rec['skill_name'],
                'score': score,
                'matched_terms': terms,
                'matched_fields': fields,
                'reason': inelig_reason,
            })

    # Verify backing inert snapshots for every threshold-passing candidate (so max_shortlist truncation
    # never hides a competing tie) and enough sub-threshold candidates to populate the bounded shortlist.
    shortlist: list[dict] = []
    passing: list[dict] = []
    for cand in scored_eligible:
        if not cand['meets_threshold'] and len(shortlist) >= max_shortlist:
            break
        try:
            _bundles.load_snapshot(
                cand['_bundle_id'], cand['_snapshot_id'], storage_root=storage_root, verify=True,
            )
        except (OSError, ValueError):
            if cand['meets_threshold']:
                unavailable_matches.append({
                    'skill_id': cand['skill_id'],
                    'skill_name': cand['skill_name'],
                    'score': cand['score'],
                    'matched_terms': cand['matched_terms'],
                    'matched_fields': cand['matched_fields'],
                    'reason': 'snapshot_invalid',
                })
            continue
        item = {k: v for k, v in cand.items() if not k.startswith('_')}
        if item['meets_threshold']:
            passing.append(item)
        if len(shortlist) < max_shortlist:
            shortlist.append(item)

    unavailable_matches.sort(key=lambda item: (-item['score'], item['skill_id']))
    effective_max_selected = min(max_selected, max_shortlist)

    status: str
    reason: str
    selected_ids: list[str] = []

    if not passing:
        if unavailable_matches:
            status = 'unavailable'
            reason = (
                'Matching skill(s) exist in the catalog but are ineligible or have invalid snapshots: '
                + ', '.join(f"{u['skill_id']} ({u['reason']})" for u in unavailable_matches[:3])
            )
        else:
            status = 'no_skill'
            reason = (
                'No managed skills are eligible for this scope.'
                if not eligible_records else
                'No eligible managed skill crossed the deterministic selection threshold; abstaining.'
            )
    else:
        # Check for genuine ambiguity across ALL verified passing candidates before any shortlist cutoff.
        competing_pair = None
        for i, first in enumerate(passing):
            for second in passing[i + 1:]:
                if abs(first['score'] - second['score']) <= AMBIGUITY_MARGIN:
                    overlap = _term_overlap(first['matched_terms'], second['matched_terms'])
                    if overlap >= AMBIGUITY_TERM_OVERLAP:
                        competing_pair = (first['skill_id'], second['skill_id'])
                        break
            if competing_pair:
                break

        if competing_pair is not None:
            status = 'ambiguous'
            reason = (
                f"Competing eligible skills matched overlapping terms within score margin: "
                f"{competing_pair[0]} vs {competing_pair[1]}; abstaining until explicitly chosen."
            )
        elif (
            len(passing) > effective_max_selected
            and (passing[effective_max_selected - 1]['score'] - passing[effective_max_selected]['score']) <= AMBIGUITY_MARGIN
        ):
            status = 'ambiguous'
            reason = (
                f'More than {effective_max_selected} eligible skills clustered at the selection cutoff; '
                'abstaining until explicitly narrowed.'
            )
        else:
            selected_ids = [item['skill_id'] for item in passing[:effective_max_selected]]
            status = 'selected'
            reason = f"Deterministically selected {len(selected_ids)} eligible skill(s) from {len(shortlist)} shortlisted."

    fallback_used = False
    fallback_tokens = {'input': 0, 'output': 0}
    fallback_cost_usd = 0.0
    method = METHOD

    # Opt-in SKL-06 Corte B semantic fallback: ONLY when explicitly enabled AND lexical abstained (`no_skill`/`ambiguous`),
    # strictly over verified eligible candidates (hard eligibility gates and snapshot integrity are NEVER bypassed).
    if semantic_fallback and status in ('no_skill', 'ambiguous') and eligible_records:
        # Restrict fallback pool to ambiguous passing candidates (when disambiguating) or all eligible verified skills.
        if status == 'ambiguous' and passing:
            pool_ids = {item['skill_id'] for item in passing}
            pool_recs = [r for r in eligible_records if r['skill_id'] in pool_ids]
        else:
            pool_recs = list(eligible_records)

        verified_pool: list[dict] = []
        for rec in pool_recs:
            try:
                _bundles.load_snapshot(
                    rec['bundle_id'], rec['snapshot_id'], storage_root=storage_root, verify=True,
                )
            except (OSError, ValueError):
                continue
            verified_pool.append({
                'skill_id': rec['skill_id'],
                'skill_name': rec['skill_name'],
                'description': rec['description'],
                'triggers': list(rec['triggers']),
                'effective_roles': list(rec['effective_roles']),
                'effective_sha256': rec['effective_sha256'],
            })

        if verified_pool:
            ranker = semantic_ranker if semantic_ranker is not None else default_semantic_ranker
            # Freeze validated candidate identities BEFORE calling callback so in-place mutation cannot inject IDs.
            verified_by_id = {c['skill_id']: dict(c) for c in verified_pool}
            ranker_input = [{**c, 'triggers': list(c['triggers']), 'effective_roles': list(c['effective_roles'])}
                            for c in verified_pool]
            try:
                fallback_used = True
                raw_sem = ranker(query_text, ranker_input)
                # Record token/cost spend before score validation so failed ranker calls still account full cost.
                if isinstance(raw_sem, dict):
                    toks = raw_sem.get('tokens') or {}
                    if isinstance(toks, dict):
                        in_t = toks.get('input', 0)
                        out_t = toks.get('output', 0)
                        if type(in_t) is int and in_t >= 0:
                            fallback_tokens['input'] = in_t
                        if type(out_t) is int and out_t >= 0:
                            fallback_tokens['output'] = out_t
                    cost_v = raw_sem.get('cost_usd', 0.0)
                    if type(cost_v) in (int, float) and float(cost_v) >= 0.0 and not math.isnan(float(cost_v)):
                        fallback_cost_usd = round(float(cost_v), 6)
                if not isinstance(raw_sem, dict) or not isinstance(raw_sem.get('scores'), dict):
                    raise ValueError('semantic_ranker_invalid_output')
                sem_scores: dict[str, float] = {}
                for sid, sc in raw_sem['scores'].items():
                    if sid not in verified_by_id:
                        raise ValueError(f'semantic_ranker_unknown_or_ineligible_skill: {sid}')
                    if type(sc) not in (int, float) or not 0.0 <= float(sc) <= 1.0 or math.isnan(float(sc)):
                        raise ValueError(f'semantic_ranker_invalid_score: {sid}={sc!r}')
                    sem_scores[sid] = round(float(sc), 4)
                method = SEMANTIC_FALLBACK_METHOD

                ranked_sem = sorted(
                    (
                        {
                            'skill_id': c['skill_id'],
                            'skill_name': c['skill_name'],
                            'score': sem_scores.get(c['skill_id'], 0.0),
                            'matched_terms': [],
                            'matched_fields': ['semantic_fallback'],
                            'effective_roles': list(c['effective_roles']),
                            'effective_sha256': c['effective_sha256'],
                            'meets_threshold': sem_scores.get(c['skill_id'], 0.0) >= SEMANTIC_SELECT_THRESHOLD,
                        }
                        for c in verified_by_id.values()
                        if sem_scores.get(c['skill_id'], 0.0) > 0.0
                    ),
                    key=lambda item: (-item['score'], item['skill_id']),
                )
                sem_passing = [item for item in ranked_sem if item['meets_threshold']]
                if sem_passing:
                    if len(sem_passing) >= 2 and (sem_passing[0]['score'] - sem_passing[1]['score']) <= SEMANTIC_AMBIGUITY_MARGIN:
                        status = 'ambiguous'
                        selected_ids = []
                        shortlist = ranked_sem[:max_shortlist]
                        reason = (
                            f"Semantic fallback remained ambiguous between {sem_passing[0]['skill_id']} "
                            f"({sem_passing[0]['score']:.2f}) and {sem_passing[1]['skill_id']} "
                            f"({sem_passing[1]['score']:.2f}); abstaining."
                        )
                    else:
                        selected_ids = [sem_passing[0]['skill_id']]
                        shortlist = ranked_sem[:max_shortlist]
                        status = 'selected'
                        reason = (
                            f"Opt-in semantic fallback selected {selected_ids[0]} "
                            f"(score={sem_passing[0]['score']:.2f}) after lexical abstention."
                        )
            except Exception as exc:
                if safe:
                    # Fail-closed: preserve original lexical abstention on semantic ranker error without elevating anything.
                    reason = f'{reason} (semantic fallback failed closed: {exc})'
                else:
                    raise

    return {
        'schema': SCHEMA,
        'method': method,
        'authority': 'NONE',
        'effects_authorized': False,
        'status': status,
        'reason': reason,
        'role': role,
        'query_sha256': query_sha,
        'catalog_sha256': catalog_sha,
        'eligible_count': len(eligible_records),
        'selected_ids': selected_ids,
        'shortlist': shortlist,
        'unavailable_matches': unavailable_matches,
        'fallback_used': fallback_used,
        'fallback_tokens': fallback_tokens,
        'fallback_cost_usd': fallback_cost_usd,
        'error': None,
    }


def format_selection(receipt: dict) -> str:
    """Human-readable summary of a deterministic skill selection / abstention receipt."""
    lines = [
        f"Skill selection ({receipt['method']}): status={receipt['status']}  "
        f"role={receipt['role'] or 'conversation'}  eligible={receipt['eligible_count']}",
        f"Reason: {receipt['reason']}",
        f"Catalog SHA-256: {(receipt.get('catalog_sha256') or 'n/a')[:16]}  "
        f"Authority: {receipt['authority']}  Effects authorized: {receipt['effects_authorized']}",
    ]
    if receipt.get('selected_ids'):
        lines.append('Selected: ' + ', '.join(receipt['selected_ids']))
    if receipt.get('shortlist'):
        lines.append(f"Shortlist ({len(receipt['shortlist'])}/{MAX_SHORTLIST}):")
        for item in receipt['shortlist']:
            mark = '*' if item['skill_id'] in receipt['selected_ids'] else ' '
            terms = ', '.join(item['matched_terms']) or '-'
            roles = _managed.format_role_tags(item['effective_roles'])
            lines.append(
                f"  {mark} {item['skill_id']:<24} score={item['score']:5.2f}  "
                f"roles={roles:<16}  matched=[{terms}]"
            )
    if receipt.get('unavailable_matches'):
        lines.append('Ineligible / unavailable matches (never promoted by score):')
        for u in receipt['unavailable_matches']:
            lines.append(
                f"  ! {u['skill_id']:<24} reason={u['reason']}  matched=[{', '.join(u['matched_terms'])}]"
            )
    if receipt.get('error'):
        lines.append(f"Error: {receipt['error']}")
    return '\n'.join(lines)
