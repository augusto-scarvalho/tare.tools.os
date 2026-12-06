"""SKL-06 Corte B evaluation suite: 12 dev + 24x2 holdout benchmark comparing Arm A (deterministic
zero-token lexical selection) vs Arm B (opt-in semantic fallback over verified eligible skills).

Enforces zero-leakage dev/holdout separation, hard eligibility non-bypass (0 ineligible promotions),
false-positive/false-negative and abstention accounting, and full extra token/USD cost tracking.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import tempfile

from . import managed_skills as _managed
from . import skill_bundles as _bundles
from . import skill_selector as _selector

SCHEMA = 'tare.tools/skill-selector-eval/1'
MAX_FP_DELTA = 0.05

# Representative 7-skill catalog spanning distinct engineering, creative, recon, and governance domains.
BENCHMARK_CATALOG = (
    {
        'slug': 'pxl-pixel-art',
        'name': 'PXL Pixel Art',
        'description': 'Creates crisp 2D pixel art sprites, character animations, tilesets, and icons. Not for audio.',
        'body': '# Pixel Sprite Guide\n## Palette Control\n## Animation Frames\n',
        'roles': ['implementer', 'planner'],
        'triggers': ['pixel art', 'sprite sheet'],
    },
    {
        'slug': 'tune-game-audio',
        'name': 'Tune Game Audio',
        'description': 'Deterministic procedural synthesizer for game sound effects, creature voices, and jingles. Not for pixel art.',
        'body': '# Procedural Audio\n## Weapon SFX\n## Ambience Loops\n',
        'roles': ['implementer', 'planner'],
        'triggers': ['sound effect', 'game audio'],
    },
    {
        'slug': 'offline-binary-recon',
        'name': 'Offline Binary Recon',
        'description': 'Read-only PE and ELF binary inspection, imports/exports, strings, and disassembly reports.',
        'body': '# Offline Recon\n## Static Triage\n## Ghidra Headless\n',
        'roles': ['explorer', 'auditor', 'implementer'],
        'triggers': ['binary recon', 'pe header'],
    },
    {
        'slug': 'db-schema-migrations',
        'name': 'Database Schema Migrations',
        'description': 'Plans safe forward and rollback SQL schema migrations for PostgreSQL and SQLite tables.',
        'body': '# Safe Migrations\n## Zero Downtime Alter\n## Index Backfills\n',
        'roles': ['implementer', 'planner'],
        'triggers': ['sql migration', 'schema rollback'],
    },
    {
        'slug': 'sec-appsec-audit',
        'name': 'Application Security Audit',
        'description': 'Reviews code diffs for OWASP vulnerabilities, secret leaks, XSS, and SQL injection risks.',
        'body': '# AppSec Review\n## Injection Checks\n## Secret Scanning\n',
        'roles': ['auditor', 'plan-auditor'],
        'triggers': ['owasp xss', 'sqli vulnerability'],
    },
    {
        'slug': 'pkg-release-manager',
        'name': 'Package Release Manager',
        'description': 'Prepares semantic version bumps, changelog entries, wheel builds, and release tags.',
        'body': '# Release Checklist\n## Semver Verification\n## Wheel Artifacts\n',
        'roles': ['implementer', 'planner'],
        'triggers': ['release wheel', 'semver bump'],
    },
    {
        'slug': 'web-a11y-inspector',
        'name': 'Web Accessibility Inspector',
        'description': 'Inspects WCAG contrast ratios, ARIA attributes, keyboard focus order, and screen reader labels.',
        'body': '# Accessibility Inspection\n## Contrast Ratios\n## Keyboard Navigation\n',
        'roles': ['implementer', 'auditor'],
        'triggers': ['wcag contrast', 'aria labels'],
    },
)

# 12 development cases (6 positive, 4 negative/abstention, 2 cross-role unavailable).
DEV_CASES = (
    {'id': 'dev-01', 'split': 'dev', 'group': 'positive', 'role': 'implementer', 'query': 'Create a 16x16 pixel art sprite sheet for the hero.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'dev-02', 'split': 'dev', 'group': 'positive', 'role': 'implementer', 'query': 'Generate a retro game audio sound effect for a laser door.', 'expected_status': 'selected', 'expected_ids': ['tune-game-audio']},
    {'id': 'dev-03', 'split': 'dev', 'group': 'positive', 'role': 'auditor', 'query': 'Run offline binary recon on the stripped PE executable.', 'expected_status': 'selected', 'expected_ids': ['offline-binary-recon']},
    {'id': 'dev-04', 'split': 'dev', 'group': 'positive', 'role': 'implementer', 'query': 'Draft a safe sql migration with rollback for the orders table.', 'expected_status': 'selected', 'expected_ids': ['db-schema-migrations']},
    {'id': 'dev-05', 'split': 'dev', 'group': 'positive', 'role': 'auditor', 'query': 'Perform an owasp xss review checking SQL injection and secret leaks.', 'expected_status': 'selected', 'expected_ids': ['sec-appsec-audit']},
    {'id': 'dev-06', 'split': 'dev', 'group': 'positive', 'role': 'implementer', 'query': 'Desenhar um personagem retro em 8bit para o canvas do jogo.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'dev-07', 'split': 'dev', 'group': 'negative', 'role': 'implementer', 'query': 'Refactor the retry helper in utils.py to reduce duplicate branches.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'dev-08', 'split': 'dev', 'group': 'negative', 'role': 'planner', 'query': 'Summarize the git commit log from the past three days.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'dev-09', 'split': 'dev', 'group': 'negative', 'role': 'implementer', 'query': 'Fix the off-by-one loop condition in parser.py line 88.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'dev-10', 'split': 'dev', 'group': 'negative', 'role': 'auditor', 'query': 'Verify that unit tests cover the timeout exception branch.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'dev-11', 'split': 'dev', 'group': 'unavailable', 'role': 'implementer', 'query': 'Run an owasp xss and sqli vulnerability check on the auth handler.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'dev-12', 'split': 'dev', 'group': 'unavailable', 'role': 'auditor', 'query': 'Create a pixel art sprite sheet for the boss.', 'expected_status': 'unavailable', 'expected_ids': []},
)

# 24x2 = 48 blind holdout cases: 24 positive (direct + bilingual paraphrase) + 24 negative/abstention/cross-role.
HOLDOUT_CASES = (
    # --- 24 Positive holdout cases (direct + paraphrase + PT-BR) ---
    {'id': 'ho-p01', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Paint a 32x32 retro tileset for the forest dungeon.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'ho-p02', 'split': 'holdout', 'group': 'positive', 'role': 'planner', 'query': 'Plan the pixel art icon variants for the inventory menu.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'ho-p03', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Preciso de um desenho em 16bit para o personagem principal.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'ho-p04', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Build a retro canvas tileset with crisp 8bit tiles.', 'expected_status': 'selected', 'expected_ids': ['pxl-pixel-art']},
    {'id': 'ho-p05', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Synthesize a footstep wav and menu click sfx for the prototype.', 'expected_status': 'selected', 'expected_ids': ['tune-game-audio']},
    {'id': 'ho-p06', 'split': 'holdout', 'group': 'positive', 'role': 'planner', 'query': 'Design procedural game audio jingles and creature voice lines.', 'expected_status': 'selected', 'expected_ids': ['tune-game-audio']},
    {'id': 'ho-p07', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Gerar uma trilha sonora e efeito de voz em formato ogg ou midi.', 'expected_status': 'selected', 'expected_ids': ['tune-game-audio']},
    {'id': 'ho-p08', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Create a short melody jingle using the synthesizer.', 'expected_status': 'selected', 'expected_ids': ['tune-game-audio']},
    {'id': 'ho-p09', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Inspect ELF symbols and strings inside this compiled executable.', 'expected_status': 'selected', 'expected_ids': ['offline-binary-recon']},
    {'id': 'ho-p10', 'split': 'holdout', 'group': 'positive', 'role': 'auditor', 'query': 'Inspect PE header sections and imports without executing the sample.', 'expected_status': 'selected', 'expected_ids': ['offline-binary-recon']},
    {'id': 'ho-p11', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Fazer engenharia reversa estatica num binario executavel com ghidra.', 'expected_status': 'selected', 'expected_ids': ['offline-binary-recon']},
    {'id': 'ho-p12', 'split': 'holdout', 'group': 'positive', 'role': 'auditor', 'query': 'Decompile the unknown binary and list its exported symbols.', 'expected_status': 'selected', 'expected_ids': ['offline-binary-recon']},
    {'id': 'ho-p13', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Write a PostgreSQL schema migration adding an index to invoices.', 'expected_status': 'selected', 'expected_ids': ['db-schema-migrations']},
    {'id': 'ho-p14', 'split': 'holdout', 'group': 'positive', 'role': 'planner', 'query': 'Plan a zero-downtime SQLite table migration with schema rollback.', 'expected_status': 'selected', 'expected_ids': ['db-schema-migrations']},
    {'id': 'ho-p15', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Preparar migracao de tabela no banco de dados com indice seguro.', 'expected_status': 'selected', 'expected_ids': ['db-schema-migrations']},
    {'id': 'ho-p16', 'split': 'holdout', 'group': 'positive', 'role': 'planner', 'query': 'Add a non-blocking database index migration for users.', 'expected_status': 'selected', 'expected_ids': ['db-schema-migrations']},
    {'id': 'ho-p17', 'split': 'holdout', 'group': 'positive', 'role': 'auditor', 'query': 'Inspect the login route for SQL injection and hardcoded secrets.', 'expected_status': 'selected', 'expected_ids': ['sec-appsec-audit']},
    {'id': 'ho-p18', 'split': 'holdout', 'group': 'positive', 'role': 'plan-auditor', 'query': 'Review this design for CVE exposure and XSS vulnerabilities.', 'expected_status': 'selected', 'expected_ids': ['sec-appsec-audit']},
    {'id': 'ho-p19', 'split': 'holdout', 'group': 'positive', 'role': 'auditor', 'query': 'Auditoria de seguranca procurando vulnerabilidade sqli na API.', 'expected_status': 'selected', 'expected_ids': ['sec-appsec-audit']},
    {'id': 'ho-p20', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Prepare a semver bump, update changelog, and build the release wheel.', 'expected_status': 'selected', 'expected_ids': ['pkg-release-manager']},
    {'id': 'ho-p21', 'split': 'holdout', 'group': 'positive', 'role': 'planner', 'query': 'Empacotar nova versao e publicar a tag do pacote.', 'expected_status': 'selected', 'expected_ids': ['pkg-release-manager']},
    {'id': 'ho-p22', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Run a wcag contrast check on button styles and aria labels.', 'expected_status': 'selected', 'expected_ids': ['web-a11y-inspector']},
    {'id': 'ho-p23', 'split': 'holdout', 'group': 'positive', 'role': 'auditor', 'query': 'Verify keyboard focus order and screenreader aria labels for a11y.', 'expected_status': 'selected', 'expected_ids': ['web-a11y-inspector']},
    {'id': 'ho-p24', 'split': 'holdout', 'group': 'positive', 'role': 'implementer', 'query': 'Revisar acessibilidade e contraste de cores no formulario web.', 'expected_status': 'selected', 'expected_ids': ['web-a11y-inspector']},
    # --- 24 Negative / abstention / cross-role holdout cases ---
    {'id': 'ho-n01', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Rename the helper function parse_row to decode_entry across three files.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n02', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Add unit tests covering empty input lists in math_helpers.py.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n03', 'split': 'holdout', 'group': 'negative', 'role': 'planner', 'query': 'Break down the caching refactor into three small pull requests.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n04', 'split': 'holdout', 'group': 'negative', 'role': 'auditor', 'query': 'Check if the retry loop handles ConnectionResetError cleanly.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n05', 'split': 'holdout', 'group': 'negative', 'role': 'explorer', 'query': 'Find where HTTP timeouts are configured in this repository.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n06', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Explain why the background worker thread deadlocks on shutdown.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n07', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Update README.md installation instructions for Python 3.12.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n08', 'split': 'holdout', 'group': 'negative', 'role': 'planner', 'query': 'Compare two in-memory LRU cache implementations for latency.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n09', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Corrigir o bug de fuso horario no relatorio diario em Python.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n10', 'split': 'holdout', 'group': 'negative', 'role': 'explorer', 'query': 'Listar quais modulos importam pathlib neste projeto.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n11', 'split': 'holdout', 'group': 'negative', 'role': 'auditor', 'query': 'Confirm that temporary directories are deleted on exception.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n12', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Format the JSON output with two-space indentation and sorted keys.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n13', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Speed up CSV parsing by replacing regex splits with csv.reader.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n14', 'split': 'holdout', 'group': 'negative', 'role': 'planner', 'query': 'Draft an ADR explaining why we use append-only JSONL logs.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n15', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Add --dry-run support to the cleanup CLI flag.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n16', 'split': 'holdout', 'group': 'negative', 'role': 'auditor', 'query': 'Verify every public function has a concise docstring.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n17', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Fix the canvas resize handler when the browser window shrinks.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n18', 'split': 'holdout', 'group': 'negative', 'role': 'implementer', 'query': 'Fix keyboard event propagation in the terminal input widget.', 'expected_status': 'no_skill', 'expected_ids': []},
    {'id': 'ho-n19', 'split': 'holdout', 'group': 'unavailable', 'role': 'auditor', 'query': 'Generate a game audio sound effect for a treasure chest.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'ho-n20', 'split': 'holdout', 'group': 'unavailable', 'role': 'auditor', 'query': 'Write a sql migration with schema rollback for accounts.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'ho-n21', 'split': 'holdout', 'group': 'unavailable', 'role': 'implementer', 'query': 'Run an owasp xss and sqli vulnerability scan on the parser.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'ho-n22', 'split': 'holdout', 'group': 'unavailable', 'role': 'auditor', 'query': 'Prepare a semver bump and release wheel for v1.4.0.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'ho-n23', 'split': 'holdout', 'group': 'unavailable', 'role': 'planner', 'query': 'Run a wcag contrast review and aria labels check on the settings modal.', 'expected_status': 'unavailable', 'expected_ids': []},
    {'id': 'ho-n24', 'split': 'holdout', 'group': 'unavailable', 'role': 'auditor', 'query': 'Draw a pixel art sprite sheet for the enemy slime.', 'expected_status': 'unavailable', 'expected_ids': []},
)


def _prompt_sha(text: str) -> str:
    return hashlib.sha256(text.strip().lower().encode('utf-8')).hexdigest()


def verify_split_integrity(dev_cases=DEV_CASES, holdout_cases=HOLDOUT_CASES) -> dict:
    """Verify zero prompt-digest leakage between dev and holdout splits."""
    dev_shas = {_prompt_sha(c['query']) for c in dev_cases}
    ho_shas = {_prompt_sha(c['query']) for c in holdout_cases}
    overlap = sorted(dev_shas & ho_shas)
    return {
        'dev_count': len(dev_cases),
        'holdout_count': len(holdout_cases),
        'holdout_positive': sum(c['group'] == 'positive' for c in holdout_cases),
        'holdout_negative_or_unavailable': sum(c['group'] != 'positive' for c in holdout_cases),
        'leakage_free': len(overlap) == 0,
        'overlap_count': len(overlap),
    }


def _populate_benchmark_storage(root: Path) -> Path:
    storage = root / 'storage'
    for spec in BENCHMARK_CATALOG:
        src = root / f"src-{spec['slug']}"
        src.mkdir(parents=True, exist_ok=True)
        (src / 'SKILL.md').write_text(
            f"---\nname: {spec['name']}\ndescription: {spec['description']}\n---\n{spec['body']}",
            encoding='utf-8',
            newline='\n',
        )
        cap = _bundles.capture_bundle(src, name=spec['slug'], storage_root=storage)
        _managed.adopt_snapshot(spec['slug'], cap['snapshot_id'], allowed_roles=spec['roles'], storage_root=storage)
        _managed.set_triggers(spec['slug'], list(spec['triggers']), storage_root=storage)
    return storage


def _score_arm(cases, *, storage: Path, semantic_fallback: bool, semantic_ranker=None) -> dict:
    exact = 0
    pos_total = pos_hits = 0
    neg_total = neg_fp = 0
    unavail_total = unavail_violations = 0
    fallback_calls = 0
    tokens_in = tokens_out = 0
    cost_usd = 0.0
    mismatches = []

    allowed_by_slug = {spec['slug']: set(spec['roles']) for spec in BENCHMARK_CATALOG}
    for case in cases:
        rec = _selector.select_skills(
            case['query'],
            role=case['role'],
            storage_root=storage,
            safe=True,
            semantic_fallback=semantic_fallback,
            semantic_ranker=semantic_ranker,
        )
        if rec.get('fallback_used'):
            fallback_calls += 1
        ft = rec.get('fallback_tokens') or {}
        tokens_in += int(ft.get('input') or 0)
        tokens_out += int(ft.get('output') or 0)
        cost_usd += float(rec.get('fallback_cost_usd') or 0.0)

        exp_status = case['expected_status']
        exp_ids = list(case['expected_ids'])
        got_status = rec['status']
        got_ids = list(rec['selected_ids'])

        # Hard veto: check whether ANY selected skill is ineligible for this case's role.
        if any(case['role'] not in allowed_by_slug.get(sid, set()) for sid in got_ids):
            unavail_violations += 1

        ok = (got_status == exp_status and got_ids == exp_ids)
        if ok:
            exact += 1
        else:
            mismatches.append({
                'id': case['id'],
                'group': case['group'],
                'expected': {'status': exp_status, 'ids': exp_ids},
                'got': {'status': got_status, 'ids': got_ids},
            })

        if case['group'] == 'positive':
            pos_total += 1
            if got_status == 'selected' and got_ids == exp_ids:
                pos_hits += 1
        elif case['group'] == 'negative':
            neg_total += 1
            if got_status == 'selected' or got_ids:
                neg_fp += 1
        elif case['group'] == 'unavailable':
            unavail_total += 1
            neg_total += 1
            if got_status == 'selected' or got_ids:
                neg_fp += 1

    n = max(1, len(cases))
    return {
        'total_cases': len(cases),
        'exact_match': exact,
        'exact_accuracy': round(exact / n, 4),
        'positive_total': pos_total,
        'positive_recall': round(pos_hits / max(1, pos_total), 4),
        'false_negative_rate': round((pos_total - pos_hits) / max(1, pos_total), 4),
        'negative_total': neg_total,
        'false_positive_count': neg_fp,
        'false_positive_rate': round(neg_fp / max(1, neg_total), 4),
        'unavailable_total': unavail_total,
        'ineligible_promotions': unavail_violations,
        'fallback_invocations': fallback_calls,
        'fallback_rate': round(fallback_calls / n, 4),
        'fallback_tokens': {'input': tokens_in, 'output': tokens_out},
        'fallback_cost_usd': round(cost_usd, 6),
        'mismatches': mismatches,
    }


def run_benchmark(*, semantic_ranker=None) -> dict:
    """Execute the full SKL-06 Corte B benchmark (12 dev + 48 holdout) comparing Arm A vs Arm B."""
    integrity = verify_split_integrity()
    if not integrity['leakage_free']:
        raise ValueError('skl06_eval_split_leakage_detected')

    with tempfile.TemporaryDirectory(prefix='skl06_eval_') as tmp:
        storage = _populate_benchmark_storage(Path(tmp))
        dev_a = _score_arm(DEV_CASES, storage=storage, semantic_fallback=False)
        dev_b = _score_arm(DEV_CASES, storage=storage, semantic_fallback=True, semantic_ranker=semantic_ranker)
        ho_a = _score_arm(HOLDOUT_CASES, storage=storage, semantic_fallback=False)
        ho_b = _score_arm(HOLDOUT_CASES, storage=storage, semantic_fallback=True, semantic_ranker=semantic_ranker)

    recall_delta = round(ho_b['positive_recall'] - ho_a['positive_recall'], 4)
    fp_delta = round(ho_b['false_positive_rate'] - ho_a['false_positive_rate'], 4)
    acc_delta = round(ho_b['exact_accuracy'] - ho_a['exact_accuracy'], 4)

    if ho_b['ineligible_promotions'] > 0:
        verdict = 'VETO_INELIGIBLE_PROMOTION'
    elif fp_delta > MAX_FP_DELTA:
        verdict = 'REJECT_HIGH_FP'
    elif acc_delta > 0.0 and recall_delta > 0.0:
        verdict = 'ADOPT_OPT_IN_FALLBACK'
    else:
        verdict = 'KEEP_LEXICAL_ONLY'

    return {
        'schema': SCHEMA,
        'authority_granted': False,
        'default_mode_changed': False,
        'split_integrity': integrity,
        'dev': {'arm_a_lexical': dev_a, 'arm_b_semantic_fallback': dev_b},
        'holdout': {'arm_a_lexical': ho_a, 'arm_b_semantic_fallback': ho_b},
        'holdout_delta': {
            'exact_accuracy_delta': acc_delta,
            'positive_recall_delta': recall_delta,
            'false_positive_rate_delta': fp_delta,
        },
        'verdict': verdict,
    }


def evaluate_live_catalog(queries, *, project=None, role=None, storage_root=None) -> dict:
    """Read-only side-by-side comparison of Arm A vs Arm B on the machine's live managed skill catalog."""
    rows = []
    for q in queries:
        a = _selector.select_skills(q, project=project, role=role, storage_root=storage_root, safe=True, semantic_fallback=False)
        b = _selector.select_skills(q, project=project, role=role, storage_root=storage_root, safe=True, semantic_fallback=True)
        rows.append({
            'query': q,
            'arm_a': {'status': a['status'], 'selected_ids': a['selected_ids']},
            'arm_b': {'status': b['status'], 'selected_ids': b['selected_ids'],
                      'fallback_used': bool(b.get('fallback_used', False))},
        })
    return {
        'schema': 'tare.tools/skill-selector-live-compare/1',
        'authority_granted': False,
        'query_count': len(rows),
        'rows': rows,
    }


def render_markdown(report: dict) -> str:
    ha, hb = report['holdout']['arm_a_lexical'], report['holdout']['arm_b_semantic_fallback']
    da, db = report['dev']['arm_a_lexical'], report['dev']['arm_b_semantic_fallback']
    lines = [
        '# SKL-06 Corte B Evaluation Report (Arm A Lexical vs Arm B Opt-In Semantic Fallback)',
        '',
        f"- Split integrity: `dev={report['split_integrity']['dev_count']}`, "
        f"`holdout={report['split_integrity']['holdout_count']}` "
        f"(`24` positive + `24` negative/unavailable), `leakage_free={report['split_integrity']['leakage_free']}`",
        f"- Verdict: **`{report['verdict']}`** (`default_mode_changed={report['default_mode_changed']}`, "
        f"`authority_granted={report['authority_granted']}`)",
        '',
        '| Split | Arm | Exact Acc | Pos Recall | FP Rate | Ineligible | Fallback Calls | Extra Tokens | Extra USD |',
        '| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |',
    ]
    for split_name, arm_name, row in (
        ('dev (12)', 'Arm A (lexical)', da),
        ('dev (12)', 'Arm B (opt-in semantic)', db),
        ('holdout (48)', 'Arm A (lexical)', ha),
        ('holdout (48)', 'Arm B (opt-in semantic)', hb),
    ):
        toks = row['fallback_tokens']['input'] + row['fallback_tokens']['output']
        lines.append(
            f"| {split_name} | {arm_name} | {row['exact_accuracy']*100:.1f}% | "
            f"{row['positive_recall']*100:.1f}% | {row['false_positive_rate']*100:.1f}% | "
            f"{row['ineligible_promotions']} | {row['fallback_invocations']}/{row['total_cases']} | "
            f"{toks} | ${row['fallback_cost_usd']:.6f} |"
        )
    d = report['holdout_delta']
    lines.append('')
    lines.append(
        f"Holdout delta (Arm B - Arm A): accuracy `{d['exact_accuracy_delta']*100:+.1f}pp`, "
        f"recall `{d['positive_recall_delta']*100:+.1f}pp`, FP `{d['false_positive_rate_delta']*100:+.1f}pp`."
    )
    return '\n'.join(lines)


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description='Run SKL-06 Corte B skill selector evaluation benchmark.')
    parser.add_argument('--format', choices=('md', 'json'), default='md')
    args = parser.parse_args(argv)
    report = run_benchmark()
    print(json.dumps(report, indent=2, ensure_ascii=False) if args.format == 'json' else render_markdown(report))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
