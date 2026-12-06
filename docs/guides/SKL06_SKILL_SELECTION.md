# SKL-06 Skill Selection, Shortlist, Abstention & Corte B Evaluation

`relay/skill_selector.py` implements bounded managed-skill selection with explicit 5-state abstention (`selected`, `no_skill`, `ambiguous`, `unavailable`, `error`) and hard pre-selection eligibility enforcement (`role_policy ∩ allowed_roles` + verified inert snapshot integrity).

## Corte A (default, zero tokens)

`select_skills(query, ...)` runs strictly deterministic lexical scoring (`deterministic_lexical_v1`) over lightweight metadata (`triggers`, `skill_id`, `skill_name`, `description`, top-level headings). Full `SKILL.md` bodies are never loaded into selector context, and ineligible or corrupted-snapshot skills never become eligible through scores.

## Corte B (opt-in semantic fallback + evaluation suite)

Passing `semantic_fallback=True` (default `False`) enables a bounded fallback **only** when deterministic lexical scoring abstains (`no_skill` or `ambiguous`) over non-empty verified eligible candidates:

- **Zero extra work when lexical already settled:** `selected` and `unavailable` receipts never invoke the semantic ranker (`fallback_used: False`).
- **Hard eligibility gates cannot be bypassed:** only verified eligible candidates enter the ranker pool, and any unknown/ineligible skill ID or out-of-range score returned by a custom `semantic_ranker` fails closed.
- **Full accounting:** every receipt records `fallback_used`, `fallback_tokens`, and `fallback_cost_usd`.
- **Built-in zero-token fallback:** `default_semantic_ranker()` combines bilingual (EN + PT-BR) concept alignment and character 4-gram cosine similarity over lightweight metadata alone (`0` extra model tokens, `$0.00`).

## Running the 12 dev + 24×2 holdout benchmark

```bash
python -m relay.skill_selector_eval --format md
python -m relay.skill_selector_eval --format json
```

The benchmark verifies zero prompt-digest leakage between the `12` dev cases and `48` holdout cases (`24` positive direct/paraphrase + `24` negative/cross-role abstention) and compares Arm A (lexical zero-token) vs Arm B (opt-in semantic fallback) with hard vetoes against any ineligible promotion or false-positive regression (`> +5pp`).
