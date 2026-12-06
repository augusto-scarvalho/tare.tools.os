"""LAB-JUDGE-001 blind human judge calibration pack miner, standalone offline HTML labeler, and agreement/bias evaluator.

Produces anonymized, seed-randomized 50-100 pair blind packs (`tare.tools/human-judge-calibration-pack/1`) with a
separate cryptographic reveal key, renders a zero-network single-file HTML A/B preference labeler, and scores any
local or hosted judge against human labels (Cohen's kappa, position bias, flip inconsistency, verbosity bias).
"""
from __future__ import annotations

import hashlib
import html
import json
import os
from pathlib import Path
import random
import re

PACK_SCHEMA = 'tare.tools/human-judge-calibration-pack/1'
REVEAL_SCHEMA = 'tare.tools/human-judge-calibration-reveal/1'
LABELS_SCHEMA = 'tare.tools/human-judge-calibration-labels/1'
REPORT_SCHEMA = 'tare.tools/judge-calibration-report/1'
VALID_VERDICTS = frozenset({'A_BETTER', 'B_BETTER', 'TIE', 'BOTH_BAD'})
MIN_CALIBRATION_PAIRS = 50
MAX_PACK_PAIRS = 100
_SKIP_DIRS = frozenset({'wt', 'worktree-adds', '.git', '__pycache__', 'node_modules'})
_MAX_FILE_BYTES = 4 * 1024 * 1024
_MODEL_SCRUB_RE = re.compile(
    r'\b(?:claude|gpt|gemini|qwen|deepseek|codex|opus|sonnet|haiku|argon|luna|astra|sol|openrouter|opencode)[a-z0-9._/-]*\b',
    re.IGNORECASE,
)


def _sha256(obj) -> str:
    data = json.dumps(obj, sort_keys=True, ensure_ascii=False).encode('utf-8')
    return hashlib.sha256(data).hexdigest()


def _is_reparse_or_symlink(path: Path) -> bool:
    try:
        return path.is_symlink() or (hasattr(path, 'is_junction') and path.is_junction())
    except OSError:
        return True


def _scrub_identity(text: str, limit: int = 2400) -> str:
    cleaned = _MODEL_SCRUB_RE.sub('[REDACTED_MODEL]', (text or '').strip())
    return cleaned[:limit]


def _extract_session_exchange(session_dir: Path) -> dict | None:
    """Extract (prompt, final_reply, route, role, session_id) read-only from one session directory."""
    st_path = session_dir / 'native-agent.json'
    j_path = session_dir / 'journal.jsonl'
    if not st_path.is_file() or not j_path.is_file():
        return None
    if _is_reparse_or_symlink(st_path) or _is_reparse_or_symlink(j_path):
        return None
    try:
        if st_path.stat().st_size > _MAX_FILE_BYTES or j_path.stat().st_size > _MAX_FILE_BYTES * 2:
            return None
        state = json.loads(st_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict):
        return None
    dep = state.get('deployment') if isinstance(state.get('deployment'), dict) else {}
    cfg = state.get('config') if isinstance(state.get('config'), dict) else {}
    route = str(dep.get('id') or 'unknown')
    if route in {'fixture', 'unknown', 'one', 'two', 'route'}:
        return None
    role = str(state.get('conversation_role') or cfg.get('role') or 'unknown').lower()
    prompt = state.get('instruction') if isinstance(state.get('instruction'), str) else ''
    reply = ''
    try:
        with j_path.open('r', encoding='utf-8', errors='replace') as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    ev = json.loads(line).get('event') or {}
                except ValueError:
                    continue
                if not isinstance(ev, dict):
                    continue
                if not prompt and ev.get('kind') == 'session_started' and isinstance(ev.get('instruction'), str):
                    prompt = ev['instruction']
                if ev.get('kind') == 'terminal' and isinstance(ev.get('output'), str) and ev['output'].strip():
                    reply = ev['output'].strip()
    except OSError:
        return None
    if len(prompt.strip()) < 15 or len(reply.strip()) < 20:
        return None
    return {
        'session_id': str(state.get('session_id') or session_dir.name),
        'route': route,
        'role': role,
        'prompt': prompt.strip(),
        'reply': reply.strip(),
        'prompt_key': hashlib.sha256(prompt.strip().lower().encode('utf-8')).hexdigest(),
    }


def build_blind_pack(raw_pairs: list[dict], *, seed: int = 42, max_pairs: int = MAX_PACK_PAIRS) -> tuple[dict, dict]:
    """Build an anonymized, randomized blind pack and a separate reveal key from candidate `(prompt, left, right)` pairs."""
    if type(max_pairs) is not int or not (1 <= max_pairs <= 500):
        raise ValueError('max_pairs must be an integer between 1 and 500')
    rng = random.Random(seed)
    blind_items: list[dict] = []
    reveal_map: dict[str, dict] = {}
    for idx, pair in enumerate(raw_pairs[:max_pairs], start=1):
        prompt = str(pair.get('prompt') or '').strip()
        left_txt = str(pair.get('left_text') or '').strip()
        right_txt = str(pair.get('right_text') or '').strip()
        if not prompt or not left_txt or not right_txt:
            continue
        swap = bool(rng.getrandbits(1))
        a_txt, b_txt = (right_txt, left_txt) if swap else (left_txt, right_txt)
        a_meta = pair.get('right_meta') if swap else pair.get('left_meta')
        b_meta = pair.get('left_meta') if swap else pair.get('right_meta')
        # Keep per-side prompts aligned with swapped A/B slots for cross-task pairs.
        left_p = pair.get('left_prompt')
        right_p = pair.get('right_prompt')
        if isinstance(left_p, str) and isinstance(right_p, str) and left_p.strip() and right_p.strip():
            pa, pb = (right_p, left_p) if swap else (left_p, right_p)
            display_prompt = f'[Task for Response A]\n{pa.strip()[:700]}\n\n[Task for Response B]\n{pb.strip()[:700]}'
        else:
            display_prompt = prompt
        pid = f'pair-{idx:03d}'
        a_scrub = _scrub_identity(a_txt)
        b_scrub = _scrub_identity(b_txt)
        blind_items.append({
            'pair_id': pid,
            'role': str(pair.get('role') or 'unknown'),
            'pairing_kind': str(pair.get('pairing_kind') or 'explicit'),
            'prompt': _scrub_identity(display_prompt, limit=1600),
            'response_a': a_scrub,
            'response_b': b_scrub,
            'length_a_chars': len(a_scrub),
            'length_b_chars': len(b_scrub),
        })
        reveal_map[pid] = {
            'swapped': swap,
            'slot_a': a_meta if isinstance(a_meta, dict) else {'label': str(a_meta or 'left')},
            'slot_b': b_meta if isinstance(b_meta, dict) else {'label': str(b_meta or 'right')},
        }
    # Never publish `seed` in `blind_pack`: keep assignment randomness strictly inside `reveal_key`.
    blind_pack = {
        'schema': PACK_SCHEMA,
        'authority_granted': False,
        'pair_count': len(blind_items),
        'pairs': blind_items,
    }
    blind_pack['pack_sha256'] = _sha256(blind_items)
    reveal_key = {
        'schema': REVEAL_SCHEMA,
        'pack_sha256': blind_pack['pack_sha256'],
        'seed': seed,
        'pairs': reveal_map,
    }
    reveal_key['reveal_sha256'] = _sha256(reveal_map)
    return blind_pack, reveal_key


def mine_blind_pairs(storage=None, *, target_pairs: int = 60, seed: int = 42) -> tuple[dict, dict, dict]:
    """Read-only miner building blind A/B pairs from real custody sessions (same-prompt cross-route first,
    then same-role cross-route pairs) with full provenance diagnostics and zero storage writes."""
    if storage is None:
        from .native_installation import storage_root
        root = Path(storage_root())
    else:
        root = Path(storage)
    exchanges: list[dict] = []
    if root.is_dir() and not _is_reparse_or_symlink(root):
        for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
            current = Path(dirpath)
            dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS and not _is_reparse_or_symlink(current / d))
            if 'native-agent.json' in filenames and 'journal.jsonl' in filenames:
                ex = _extract_session_exchange(current)
                if ex is not None:
                    exchanges.append(ex)

    exchanges.sort(key=lambda e: (e['role'], e['prompt_key'], e['route'], e['session_id']))
    raw_pairs: list[dict] = []
    seen_session_pairs: set[tuple[str, str]] = set()

    # Tier 1: exact same-prompt cross-route pairs (strongest blind comparison).
    by_prompt: dict[tuple[str, str], list[dict]] = {}
    for ex in exchanges:
        by_prompt.setdefault((ex['role'], ex['prompt_key']), []).append(ex)
    same_prompt_count = 0
    for (role, _pkey), group in sorted(by_prompt.items()):
        for i, left in enumerate(group):
            for right in group[i + 1:]:
                pair_sig = tuple(sorted((left['session_id'], right['session_id'])))
                if left['route'] != right['route'] and left['reply'] != right['reply'] and pair_sig not in seen_session_pairs:
                    raw_pairs.append({
                        'role': role,
                        'pairing_kind': 'same_prompt_cross_route',
                        'prompt': left['prompt'],
                        'left_text': left['reply'],
                        'right_text': right['reply'],
                        'left_meta': {'route': left['route'], 'session_id': left['session_id']},
                        'right_meta': {'route': right['route'], 'session_id': right['session_id']},
                    })
                    seen_session_pairs.add(pair_sig)
                    same_prompt_count += 1
                    if len(raw_pairs) >= target_pairs:
                        break
            if len(raw_pairs) >= target_pairs:
                break
        if len(raw_pairs) >= target_pairs:
            break

    # Tier 2: within-role distinct-route session response pairs (for comparative quality rubric labeling).
    same_role_count = 0
    if len(raw_pairs) < target_pairs:
        by_role: dict[str, list[dict]] = {}
        for ex in exchanges:
            by_role.setdefault(ex['role'], []).append(ex)
        for role, group in sorted(by_role.items()):
            routes_order = sorted({e['route'] for e in group})
            if len(routes_order) < 2:
                continue
            by_route = {r: [e for e in group if e['route'] == r] for r in routes_order}
            for i, ra in enumerate(routes_order):
                for rb in routes_order[i + 1:]:
                    for la, lb in zip(by_route[ra], by_route[rb]):
                        pair_sig = tuple(sorted((la['session_id'], lb['session_id'])))
                        if la['reply'] == lb['reply'] or pair_sig in seen_session_pairs:
                            continue
                        seen_session_pairs.add(pair_sig)
                        raw_pairs.append({
                            'role': role,
                            'pairing_kind': 'same_role_cross_route',
                            'prompt': la['prompt'],
                            'left_prompt': la['prompt'],
                            'right_prompt': lb['prompt'],
                            'left_text': la['reply'],
                            'right_text': lb['reply'],
                            'left_meta': {'route': la['route'], 'session_id': la['session_id']},
                            'right_meta': {'route': lb['route'], 'session_id': lb['session_id']},
                        })
                        same_role_count += 1
                        if len(raw_pairs) >= target_pairs:
                            break
                    if len(raw_pairs) >= target_pairs:
                        break
                if len(raw_pairs) >= target_pairs:
                    break
            if len(raw_pairs) >= target_pairs:
                break

    pack, reveal = build_blind_pack(raw_pairs, seed=seed, max_pairs=target_pairs)
    summary = {
        'storage_root': str(root),
        'exchanges_extracted': len(exchanges),
        'same_prompt_pairs': same_prompt_count,
        'same_role_pairs': same_role_count,
        'pairs_built': pack['pair_count'],
        'target_pairs': target_pairs,
        'meets_50_pair_floor': pack['pair_count'] >= MIN_CALIBRATION_PAIRS,
    }
    return pack, reveal, summary


def render_blind_labeler_html(blind_pack: dict) -> str:
    """Generate a self-contained, zero-network offline HTML/JS blind A/B preference labeling tool."""
    if not isinstance(blind_pack, dict) or blind_pack.get('schema') != PACK_SCHEMA:
        raise ValueError(f'Expected blind pack with schema {PACK_SCHEMA}')
    pack_json = json.dumps(blind_pack, ensure_ascii=False).replace('</', '<\\/')
    sha_short = html.escape(str(blind_pack.get('pack_sha256') or '')[:16])
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Tare Blind Judge Calibration Labeler ({sha_short})</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; margin: 0; padding: 16px; background: #111318; color: #e6e9ef; }}
  .bar {{ display: flex; gap: 12px; align-items: center; flex-wrap: wrap; margin-bottom: 12px; }}
  .prompt {{ background: #1a1e27; border: 1px solid #2e3545; border-radius: 8px; padding: 12px; white-space: pre-wrap; margin-bottom: 12px; max-height: 240px; overflow: auto; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 12px; }}
  .card {{ background: #171b24; border: 1px solid #2e3545; border-radius: 8px; padding: 12px; }}
  .card h3 {{ margin: 0 0 8px 0; font-size: 14px; color: #9ec5fe; }}
  .body {{ white-space: pre-wrap; font-family: ui-monospace, Consolas, monospace; font-size: 13px; max-height: 420px; overflow: auto; }}
  .actions {{ display: flex; gap: 8px; margin-top: 14px; flex-wrap: wrap; }}
  button {{ background: #263148; color: #fff; border: 1px solid #41557a; border-radius: 6px; padding: 8px 14px; cursor: pointer; font-weight: 600; }}
  button.active {{ background: #2b7a4b; border-color: #46b575; }}
  button.export {{ background: #3b5bdb; border-color: #5c7cfa; margin-left: auto; }}
  .meta {{ color: #9aa5b8; font-size: 13px; }}
</style>
</head>
<body>
<div class="bar">
  <strong>LAB-JUDGE-001 Blind Human Calibration</strong>
  <span class="meta" id="progress"></span>
  <span class="meta">Pack SHA: {sha_short}</span>
  <button id="prevBtn">Prev (&larr;)</button>
  <button id="nextBtn">Next (&rarr;)</button>
  <button class="export" id="exportBtn">Export labels JSON</button>
</div>
<div class="prompt" id="promptBox"></div>
<div class="grid">
  <div class="card"><h3 id="headA">Response A</h3><div class="body" id="bodyA"></div></div>
  <div class="card"><h3 id="headB">Response B</h3><div class="body" id="bodyB"></div></div>
</div>
<div class="actions">
  <button data-v="A_BETTER">[1] A is better</button>
  <button data-v="B_BETTER">[2] B is better</button>
  <button data-v="TIE">[3] Tie</button>
  <button data-v="BOTH_BAD">[4] Both bad</button>
  <input id="noteInput" placeholder="Optional short note..." style="flex:1;min-width:220px;padding:8px;border-radius:6px;border:1px solid #2e3545;background:#1a1e27;color:#e6e9ef;" />
</div>
<script>
const PACK = {pack_json};
const KEY = 'tare_judge_cal_' + PACK.pack_sha256;
let idx = 0;
let labels = JSON.parse(localStorage.getItem(KEY) || '{{}}');
function save() {{ localStorage.setItem(KEY, JSON.stringify(labels)); }}
function render() {{
  const p = PACK.pairs[idx];
  if (!p) {{ document.getElementById('promptBox').textContent = 'Empty blind pack.'; return; }}
  const done = Object.keys(labels).length;
  document.getElementById('progress').textContent = `Pair ${{idx + 1}} / ${{PACK.pairs.length}} · Labeled ${{done}} / ${{PACK.pairs.length}} · Role: ${{p.role}} (${{p.pairing_kind}})`;
  document.getElementById('promptBox').textContent = p.prompt;
  document.getElementById('headA').textContent = `Response A (${{p.length_a_chars}} chars)`;
  document.getElementById('headB').textContent = `Response B (${{p.length_b_chars}} chars)`;
  document.getElementById('bodyA').textContent = p.response_a;
  document.getElementById('bodyB').textContent = p.response_b;
  const cur = labels[p.pair_id] || {{}};
  document.getElementById('noteInput').value = cur.note || '';
  document.querySelectorAll('button[data-v]').forEach(b => b.classList.toggle('active', b.dataset.v === cur.verdict));
}}
function choose(v) {{
  const p = PACK.pairs[idx]; if (!p) return;
  labels[p.pair_id] = {{ pair_id: p.pair_id, verdict: v, note: document.getElementById('noteInput').value.trim() }};
  save();
  if (idx < PACK.pairs.length - 1) idx++;
  render();
}}
document.querySelectorAll('button[data-v]').forEach(b => b.addEventListener('click', () => choose(b.dataset.v)));
document.getElementById('prevBtn').addEventListener('click', () => {{ if (idx > 0) {{ idx--; render(); }} }});
document.getElementById('nextBtn').addEventListener('click', () => {{ if (idx < PACK.pairs.length - 1) {{ idx++; render(); }} }});
document.getElementById('exportBtn').addEventListener('click', () => {{
  const out = {{
    schema: '{LABELS_SCHEMA}',
    pack_sha256: PACK.pack_sha256,
    labels: Object.values(labels).sort((a, b) => a.pair_id.localeCompare(b.pair_id)),
  }};
  const blob = new Blob([JSON.stringify(out, null, 2)], {{ type: 'application/json' }});
  const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
  a.download = `human_labels_${{PACK.pack_sha256.slice(0, 12)}}.json`; a.click();
}});
window.addEventListener('keydown', e => {{
  if (document.activeElement === document.getElementById('noteInput')) return;
  if (e.key === '1') choose('A_BETTER');
  else if (e.key === '2') choose('B_BETTER');
  else if (e.key === '3') choose('TIE');
  else if (e.key === '4') choose('BOTH_BAD');
  else if (e.key === 'ArrowLeft' && idx > 0) {{ idx--; render(); }}
  else if (e.key === 'ArrowRight' && idx < PACK.pairs.length - 1) {{ idx++; render(); }}
}});
render();
</script>
</body>
</html>
"""


def _cohens_kappa(pairs_xy: list[tuple[str, str]]) -> float | None:
    n = len(pairs_xy)
    if n == 0:
        return None
    agree = sum(x == y for x, y in pairs_xy) / n
    cats = sorted(VALID_VERDICTS)
    pe = sum(
        (sum(x == c for x, _ in pairs_xy) / n) * (sum(y == c for _, y in pairs_xy) / n)
        for c in cats
    )
    if abs(1.0 - pe) < 1e-12:
        return 1.0 if agree == 1.0 else 0.0
    return round((agree - pe) / (1.0 - pe), 4)


def evaluate_judge_calibration(
    blind_pack: dict,
    human_labels: dict,
    judge_predictions: dict,
    *,
    swapped_judge_predictions: dict | None = None,
    min_pairs: int = MIN_CALIBRATION_PAIRS,
) -> dict:
    """Measure agreement (Cohen's kappa), position bias, swap inconsistency, and verbosity bias of a judge vs human labels."""
    if not isinstance(blind_pack, dict) or blind_pack.get('schema') != PACK_SCHEMA:
        raise ValueError(f'invalid blind_pack schema: expected {PACK_SCHEMA}')
    if not isinstance(human_labels, dict) or human_labels.get('schema') != LABELS_SCHEMA:
        raise ValueError(f'invalid human_labels schema: expected {LABELS_SCHEMA}')
    if human_labels.get('pack_sha256') != blind_pack.get('pack_sha256'):
        raise ValueError('human_labels pack_sha256 does not match blind_pack')

    pack_by_id = {p['pair_id']: p for p in blind_pack.get('pairs') or ()}
    h_map: dict[str, str] = {}
    for row in human_labels.get('labels') or ():
        pid, v = row.get('pair_id'), row.get('verdict')
        if pid in pack_by_id and v in VALID_VERDICTS:
            h_map[pid] = v

    j_map: dict[str, str] = {}
    raw_j = judge_predictions.get('predictions', judge_predictions) if isinstance(judge_predictions, dict) else {}
    if isinstance(raw_j, list):
        for row in raw_j:
            if isinstance(row, dict) and row.get('pair_id') in pack_by_id and row.get('verdict') in VALID_VERDICTS:
                j_map[row['pair_id']] = row['verdict']
    elif isinstance(raw_j, dict):
        for pid, v in raw_j.items():
            if pid in pack_by_id and v in VALID_VERDICTS:
                j_map[pid] = v

    common_ids = sorted(set(h_map) & set(j_map))
    xy = [(h_map[pid], j_map[pid]) for pid in common_ids]
    n = len(xy)
    raw_agreement = round(sum(x == y for x, y in xy) / n, 4) if n else None
    kappa = _cohens_kappa(xy)

    # Position bias: judge's A_BETTER share minus B_BETTER share among decisive verdicts.
    j_a = sum(j_map[pid] == 'A_BETTER' for pid in common_ids)
    j_b = sum(j_map[pid] == 'B_BETTER' for pid in common_ids)
    decisive_j = j_a + j_b
    pos_bias = round((j_a - j_b) / decisive_j, 4) if decisive_j else 0.0

    # Verbosity bias: how much more often the judge picks the longer response than the human does.
    j_longer = h_longer = len_diff_n = 0
    for pid in common_ids:
        p = pack_by_id[pid]
        la, lb = p['length_a_chars'], p['length_b_chars']
        if la == lb:
            continue
        longer_verdict = 'A_BETTER' if la > lb else 'B_BETTER'
        if j_map[pid] in ('A_BETTER', 'B_BETTER') and h_map[pid] in ('A_BETTER', 'B_BETTER'):
            len_diff_n += 1
            if j_map[pid] == longer_verdict:
                j_longer += 1
            if h_map[pid] == longer_verdict:
                h_longer += 1
    j_long_rate = round(j_longer / len_diff_n, 4) if len_diff_n else None
    h_long_rate = round(h_longer / len_diff_n, 4) if len_diff_n else None
    verb_delta = round(j_long_rate - h_long_rate, 4) if (j_long_rate is not None and h_long_rate is not None) else 0.0

    # Optional order-swap consistency check when swapped (B, A) predictions are supplied.
    flip_inconsistency = None
    if isinstance(swapped_judge_predictions, dict):
        sw_map = swapped_judge_predictions.get('predictions', swapped_judge_predictions)
        if isinstance(sw_map, dict):
            inv = {'A_BETTER': 'B_BETTER', 'B_BETTER': 'A_BETTER', 'TIE': 'TIE', 'BOTH_BAD': 'BOTH_BAD'}
            checked = flips = 0
            for pid in common_ids:
                if pid in sw_map and sw_map[pid] in VALID_VERDICTS:
                    checked += 1
                    if sw_map[pid] != inv[j_map[pid]]:
                        flips += 1
            flip_inconsistency = round(flips / checked, 4) if checked else None

    if n < min_pairs:
        verdict = 'INSUFFICIENT_HUMAN_LABELS'
    elif (
        kappa is not None and kappa >= 0.60
        and abs(pos_bias) <= 0.10
        and abs(verb_delta) <= 0.15
        and (flip_inconsistency is None or flip_inconsistency <= 0.10)
    ):
        verdict = 'CALIBRATED'
    else:
        verdict = 'MISCALIBRATED_RECALIBRATE_OR_KEEP_HUMAN'

    return {
        'schema': REPORT_SCHEMA,
        'authority_granted': False,
        'pack_sha256': blind_pack['pack_sha256'],
        'evaluated_pairs': n,
        'min_pairs_required': min_pairs,
        'raw_agreement': raw_agreement,
        'cohens_kappa': kappa,
        'position_bias_a_minus_b': pos_bias,
        'judge_longer_preference': j_long_rate,
        'human_longer_preference': h_long_rate,
        'verbosity_bias_delta': verb_delta,
        'swap_flip_inconsistency': flip_inconsistency,
        'verdict': verdict,
    }


def main(argv=None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description='LAB-JUDGE-001 blind human judge calibration CLI.')
    sub = parser.add_subparsers(dest='cmd', required=True)
    p_mine = sub.add_parser('mine', help='Mine blind pairs from custody and optionally write pack/reveal/HTML.')
    p_mine.add_argument('--storage', type=Path, default=None)
    p_mine.add_argument('--target-pairs', type=int, default=60)
    p_mine.add_argument('--seed', type=int, default=42)
    p_mine.add_argument('--out-dir', type=Path, default=None)
    p_eval = sub.add_parser('evaluate', help='Score judge predictions against human blind labels.')
    p_eval.add_argument('--pack', type=Path, required=True)
    p_eval.add_argument('--labels', type=Path, required=True)
    p_eval.add_argument('--judge', type=Path, required=True)
    p_eval.add_argument('--min-pairs', type=int, default=MIN_CALIBRATION_PAIRS)
    args = parser.parse_args(argv)
    if args.cmd == 'mine':
        pack, reveal, summary = mine_blind_pairs(storage=args.storage, target_pairs=args.target_pairs, seed=args.seed)
        if args.out_dir is not None:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            (args.out_dir / 'blind_pack.json').write_text(json.dumps(pack, indent=2, ensure_ascii=False), encoding='utf-8')
            (args.out_dir / 'reveal_key.json').write_text(json.dumps(reveal, indent=2, ensure_ascii=False), encoding='utf-8')
            (args.out_dir / 'labeler.html').write_text(render_blind_labeler_html(pack), encoding='utf-8')
        print(json.dumps({**summary, 'pack_sha256': pack['pack_sha256']}, indent=2, ensure_ascii=False))
        return 0
    pack = json.loads(args.pack.read_text(encoding='utf-8'))
    labels = json.loads(args.labels.read_text(encoding='utf-8'))
    judge = json.loads(args.judge.read_text(encoding='utf-8'))
    rep = evaluate_judge_calibration(pack, labels, judge, min_pairs=args.min_pairs)
    print(json.dumps(rep, indent=2, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
