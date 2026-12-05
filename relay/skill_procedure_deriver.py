"""Agnostic skill procedure analyzer and deriver (`tare skills derive-procedure`, SKL-07).

Inspects any managed skill read-only (`SKILL.md` + bounded symlink-safe directory inventory and CLI
manifest/entrypoint excerpts), asks an admitted CLI model to separate deterministic CLI plumbing from
creative/open model reasoning, emits a pure-data `tare.tools/skill-procedure-spec/1` JSON candidate
(or cleanly declines when the skill has no deterministic CLI loop), validates it fail-closed, and
optionally probes it in an isolated temporary directory before any explicit `--adopt` into local user
storage (`<storage>/serve/skills/procedures/<skill_id>/`).

Zero skill-specific assumptions live here; derived specs remain strictly local to the user's storage.
"""

from __future__ import annotations

from collections import deque
from copy import deepcopy
import datetime
import json
import os
from pathlib import Path
import re
from typing import Callable

from . import managed_skills as managed
from . import skill_bundles as _bundles
from . import skill_procedure as proc

DERIVATION_SCHEMA = 'tare.tools/skill-procedure-derivation/1'
MAX_SKILL_TEXT_CHARS = 24_000
MAX_INVENTORY_FILES = 160
MAX_FILES_PER_DIR = 24
MAX_INVENTORY_DEPTH = 5
MAX_EXCERPT_FILES = 6
MAX_EXCERPT_BYTES = 6 * 1024
MAX_TOTAL_EXCERPT_BYTES = 28 * 1024
DEFAULT_MAX_ATTEMPTS = 2
HARD_MAX_ATTEMPTS = 3

_EXCLUDED_DIRS = frozenset({
    '.git', '.hg', '.svn', 'node_modules', '__pycache__', '.venv', 'venv',
    '.pytest_cache', '.mypy_cache', '.ruff_cache', 'target', 'build', '.tox',
})
_HIGH_PRIORITY_DIRS = frozenset({
    'bin', 'src', 'lib', 'scripts', 'cli', 'tools', 'pkg', 'cmd',
})
_LOW_PRIORITY_DIRS = frozenset({
    'dist', 'tests', 'test', 'examples', 'example', 'fixtures', 'output', 'docs', 'assets', 'media', 'benchmarks',
})
_TEXT_CODE_EXTS = frozenset({'.js', '.mjs', '.cjs', '.ts', '.py', '.json', '.toml', '.md', '.txt'})

DERIVER_SYSTEM = (
    'You are the read-only skill analyzer for tare (`tare.tools/skill-procedure-spec/1`). '
    'You inspect a skill\'s documentation and CLI source excerpts and decide whether it has a real, '
    'deterministic local CLI workflow worth mechanizing into a pure-data procedure spec: either '
    '(1) `mode: "edit_target"` for a safe edit/dry-run/apply/verify loop, or '
    '(2) `mode: "read_only_investigation"` for a strictly read-only inspect/query/recipe loop that never mutates target files. '
    'Never invent scripts, flags, or binaries that are not present in the provided inventory/files. '
    'Separate deterministic host CLI steps from open model reasoning (plan, review, and first-class escalate exits). '
    'Respond with ONLY a single valid JSON object (no prose outside JSON).'
)


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')


def _safe_read_utf8(root: Path, rel_path: str, max_bytes: int) -> str | None:
    """Read a bounded UTF-8 file strictly inside `root` without traversing symlinks or Windows reparse points."""
    if not proc._is_safe_rel_path(rel_path):
        return None
    cur = root
    for part in Path(rel_path).parts:
        cur = cur / part
        if _bundles._is_link_or_reparse(cur):
            return None
    try:
        resolved = cur.resolve()
        if not resolved.is_relative_to(root) or not resolved.is_file():
            return None
        with resolved.open('rb') as fh:
            raw = fh.read(max_bytes + 1)
    except OSError:
        return None
    truncated = len(raw) > max_bytes
    chunk = raw[:max_bytes]
    try:
        text = chunk.decode('utf-8')
    except UnicodeError:
        return None
    if truncated:
        text += '\n...[excerpt truncated]'
    return text


def _detect_local_venv(root: Path) -> str | None:
    """Detect a confined skill-local Python virtualenv directory (`.venv` or `venv`) without traversing symlinks."""
    for name in ('.venv', 'venv'):
        cand = root / name
        if not os.path.lexists(cand) or _bundles._is_link_or_reparse(cand) or not cand.is_dir():
            continue
        for py in (cand / 'Scripts' / 'python.exe', cand / 'bin' / 'python', cand / 'bin' / 'python3'):
            if os.path.lexists(py.parent) and not _bundles._is_link_or_reparse(py.parent) and py.is_file():
                return name
    return None


def _scan_inventory(root: Path) -> list[str]:
    """Bounded, 3-tier breadth-first, symlink/reparse-safe relative file inventory of a local skill origin directory."""
    files: list[str] = []
    high_queue: deque[tuple[Path, str, int]] = deque([(root, '', 0)])
    mid_queue: deque[tuple[Path, str, int]] = deque()
    low_queue: deque[tuple[Path, str, int]] = deque()
    while (high_queue or mid_queue or low_queue) and len(files) < MAX_INVENTORY_FILES:
        if high_queue:
            cur, prefix, depth = high_queue.popleft()
        elif mid_queue:
            cur, prefix, depth = mid_queue.popleft()
        else:
            cur, prefix, depth = low_queue.popleft()
        try:
            entries = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError:
            continue
        dir_files = 0
        for entry in entries:
            if len(files) >= MAX_INVENTORY_FILES:
                break
            name = entry.name
            if name in _EXCLUDED_DIRS:
                continue
            full = cur / name
            if _bundles._is_link_or_reparse(full):
                continue
            rel = f'{prefix}/{name}' if prefix else name
            if not proc._is_safe_rel_path(rel):
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    if depth < MAX_INVENTORY_DEPTH:
                        top = Path(rel).parts[0].lower()
                        if top in _HIGH_PRIORITY_DIRS:
                            high_queue.append((full, rel, depth + 1))
                        elif top in _LOW_PRIORITY_DIRS:
                            low_queue.append((full, rel, depth + 1))
                        else:
                            mid_queue.append((full, rel, depth + 1))
                elif entry.is_file(follow_symlinks=False):
                    if dir_files < MAX_FILES_PER_DIR:
                        files.append(rel)
                        dir_files += 1
            except OSError:
                continue
    return sorted(files)


def _select_excerpt_paths(inventory: list[str]) -> list[str]:
    """Deterministically prioritize manifests, bin entrypoints, and CLI source modules (100% generic)."""
    scored: list[tuple[int, str]] = []
    for rel in inventory:
        if rel == 'SKILL.md':
            continue
        p = Path(rel)
        low = rel.lower()
        ext = p.suffix.lower()
        if ext not in _TEXT_CODE_EXTS:
            continue
        parts = p.parts
        stem = p.stem.lower()
        top = parts[0].lower() if parts else ''
        if top in ('tests', 'test', 'examples', 'example', 'output', 'fixtures'):
            continue
        is_dist = top == 'dist'
        if low in ('package.json', 'pyproject.toml'):
            scored.append((0, rel))
        elif top == 'bin' and ext in ('.js', '.mjs', '.cjs', '.ts', '.py'):
            scored.append((1, rel))
        elif not is_dist and ext in ('.js', '.mjs', '.cjs', '.ts', '.py') and any(
            tok in stem for tok in ('cli', 'main', 'command')
        ):
            scored.append((2, rel))
        elif not is_dist and ext in ('.js', '.mjs', '.cjs', '.ts', '.py') and any(
            tok in stem for tok in ('edit', 'apply', 'check', 'verify')
        ):
            scored.append((3, rel))
        elif top in ('scripts', 'cli') and ext in ('.js', '.mjs', '.cjs', '.ts', '.py'):
            scored.append((4, rel))
        elif len(parts) == 1 and ext in ('.py', '.js', '.mjs', '.cjs', '.ts'):
            scored.append((4, rel))
        elif is_dist and ext in ('.js', '.mjs', '.cjs') and any(
            tok in stem for tok in ('cli', 'main', 'command', 'edit', 'apply', 'check', 'verify')
        ):
            scored.append((5, rel))
        elif top in ('references', 'docs') and ext == '.md':
            scored.append((6, rel))
    scored.sort(key=lambda item: (item[0], item[1]))
    return [rel for _, rel in scored[:MAX_EXCERPT_FILES]]


def collect_skill_derivation_packet(skill_id: str, *, storage_root=None) -> dict:
    """Collect a strictly read-only, bounded inspection packet for any managed skill."""
    view = managed.effective_view(skill_id, storage_root=storage_root)
    origin = view.get('origin') or {}
    origin_path = origin.get('origin_path')
    if not origin_path:
        raise ValueError(f'PROCEDURE_DERIVE_ORIGIN_MISSING: managed skill {skill_id!r} has no recorded origin_path')
    root = Path(origin_path).resolve()
    if not root.is_dir():
        raise ValueError(f'PROCEDURE_DERIVE_ORIGIN_MISSING: origin directory not found: {root}')

    drift = view.get('origin_drift') or {}
    if drift.get('available') or drift.get('status') != 'in_sync':
        raise ValueError(
            f'PROCEDURE_DERIVE_ORIGIN_DRIFT: live origin for {skill_id!r} drifted ({drift.get("status")}); '
            f'run `tare skills update {skill_id} --from-origin` first'
        )

    inventory = _scan_inventory(root)
    excerpts: list[dict[str, str]] = []
    total_bytes = 0
    for rel in _select_excerpt_paths(inventory):
        remaining = MAX_TOTAL_EXCERPT_BYTES - total_bytes
        if remaining < 512:
            break
        text = _safe_read_utf8(root, rel, min(MAX_EXCERPT_BYTES, remaining))
        if text is None:
            continue
        total_bytes += len(text.encode('utf-8'))
        excerpts.append({'path': rel, 'content': text})

    eff_text = view.get('effective_text') or ''
    if len(eff_text) > MAX_SKILL_TEXT_CHARS:
        eff_text = eff_text[:MAX_SKILL_TEXT_CHARS] + '\n...[SKILL.md truncated]'

    return {
        'skill_id': view['skill_id'],
        'skill_name': view['skill_name'],
        'description': view['description'],
        'bundle_id': origin.get('bundle_id'),
        'origin_path': str(root),
        'origin_git_head': origin.get('origin_git_head'),
        'snapshot_id': origin.get('snapshot_id'),
        'local_venv': _detect_local_venv(root),
        'effective_text': eff_text,
        'inventory': inventory,
        'excerpts': excerpts,
        'min_model_class': view.get('min_model_class'),
    }


_DRIVE_PREFIX_RE = re.compile(r'[A-Za-z]:')
_STRICT_JSON_POINTER_RE = re.compile(r'^/[A-Za-z0-9_-]+(?:/[A-Za-z0-9_-]+)*$')
_PATH_LIKE_FLAG_RE = re.compile(
    r'(?:^-[oOfFwWdD]$|(?:^|[-_])(?:out|output|file|path|dest|dir|save|write|export|target|input|src|dst)(?:$|[-_]))',
    re.IGNORECASE,
)


def _verify_probe_argv_confined(spec: dict) -> None:
    """Reject literal external/traversal path tokens in model-generated contract_probe argv templates.

    In an isolated temp-dir probe, file paths must come exclusively from `{fixture_file}`,
    `{payload_file}`, `{out_file}`, `{work_dir}`, `{observed:...}`, or `{payload_flags}` — never
    literal path separators, parent traversal, home expansion, or drive prefixes.
    """
    for pstep in spec['contract_probe']['steps']:
        sname = pstep['name']
        for tok in pstep['argv']:
            literal = proc.PLACEHOLDER_RE.sub('', tok)
            if (
                '/' in literal
                or '\\' in literal
                or '..' in literal
                or '~' in literal
                or _DRIVE_PREFIX_RE.search(literal)
            ):
                raise ValueError(
                    f'PROCEDURE_PROBE_ARGV_PATH_REFUSED: probe step {sname!r} contains literal path token {tok!r}; '
                    'use only {fixture_file}, {payload_file}, {out_file}, {work_dir}, or {observed:...} for file paths'
                )
    if spec['steps']['plan'].get('payload_format') == 'cli_flags':
        items = json.loads(spec['contract_probe']['payload_content'])
        for item in items:
            flag = str(item.get('flag') or '')
            for arg in item.get('args') or ():
                s = str(arg)
                if '\\' in s or '..' in s or '~' in s or _DRIVE_PREFIX_RE.search(s):
                    raise ValueError(
                        f'PROCEDURE_PROBE_PAYLOAD_PATH_REFUSED: cli_flags probe arg {s!r} contains disallowed path pattern'
                    )
                if '/' in s:
                    if not _STRICT_JSON_POINTER_RE.fullmatch(s) or _PATH_LIKE_FLAG_RE.search(flag):
                        raise ValueError(
                            f'PROCEDURE_PROBE_PAYLOAD_PATH_REFUSED: cli_flags probe arg {s!r} for {flag!r} '
                            'must be a strict non-file JSON pointer, never a filesystem path'
                        )
                    first_seg = s.lstrip('/').split('/', 1)[0]
                    if os.path.lexists(s) or os.path.lexists('/' + first_seg):
                        raise ValueError(
                            f'PROCEDURE_PROBE_PAYLOAD_PATH_REFUSED: cli_flags probe arg {s!r} '
                            'matches an existing filesystem path root'
                        )


def _verify_snapshot_runtime_integrity(spec: dict, packet: dict, *, storage_root=None) -> None:
    """Fail closed if live entrypoint or captured runtime source files drifted from the adopted snapshot."""
    origin_root = Path(packet['origin_path']).resolve()
    entry_rel = spec['runner'].get('entrypoint')
    live_entry = proc._resolve_confined_entrypoint(origin_root, entry_rel) if entry_rel else None
    if spec['runner'].get('runtime') == 'python_module':
        proc._resolve_confined_python_module(
            origin_root, spec['runner']['module'], spec['runner']['runtime_source_dirs'],
        )
    if spec['runner'].get('venv'):
        proc._resolve_confined_venv_python(origin_root, spec['runner']['venv'])

    bundle_id = packet.get('bundle_id')
    snapshot_id = packet.get('snapshot_id')
    if not bundle_id or not snapshot_id:
        raise ValueError(f"PROCEDURE_DERIVE_SNAPSHOT_MISSING: {packet['skill_id']!r} lacks bundle/snapshot provenance")
    snap_manifest = _bundles.load_snapshot(bundle_id, snapshot_id, storage_root=storage_root, verify=True)

    rt_dirs = tuple(d.rstrip('/') + '/' for d in spec['runner']['runtime_source_dirs'])
    captured_map = {
        fentry['path']: fentry['sha256']
        for fentry in (snap_manifest.get('files') or ())
        if isinstance(fentry, dict) and isinstance(fentry.get('path'), str) and isinstance(fentry.get('sha256'), str)
    }
    if entry_rel and live_entry is not None and entry_rel in captured_map and proc._sha256_file(live_entry) != captured_map[entry_rel]:
        raise ValueError(
            f"PROCEDURE_DERIVE_ORIGIN_DRIFT: live {entry_rel} for {packet['skill_id']!r} does not match adopted "
            f"snapshot {snapshot_id[:8]}; run `tare skills update {packet['skill_id']} --from-origin` first"
        )
    for rel, expected_sha in captured_map.items():
        if (entry_rel and rel == entry_rel) or any(rel.startswith(prefix) for prefix in rt_dirs):
            live_file = origin_root / Path(rel)
            if not os.path.lexists(live_file) or _bundles._is_link_or_reparse(live_file) or not live_file.is_file():
                raise ValueError(
                    f"PROCEDURE_DERIVE_ORIGIN_DRIFT: captured runtime file {rel!r} missing or linked on disk; "
                    f"run `tare skills update {packet['skill_id']} --from-origin` first"
                )
            if proc._sha256_file(live_file) != expected_sha:
                raise ValueError(
                    f"PROCEDURE_DERIVE_ORIGIN_DRIFT: live runtime file {rel!r} for {packet['skill_id']!r} "
                    f"does not match adopted snapshot {snapshot_id[:8]}; "
                    f"run `tare skills update {packet['skill_id']} --from-origin` first"
                )


_SCHEMA_GUIDE = """Target schema (`tare.tools/skill-procedure-spec/1`) rules:
- schema: exact string "tare.tools/skill-procedure-spec/1"
- mode: optional, one of:
  - "edit_target" (default when omitted): 6-stage file-editing loop (observe -> plan -> dry_run -> apply -> verify -> review)
  - "read_only_investigation": 4-stage strictly non-mutating inspection/query loop (observe -> plan -> execute -> review) where target files are NEVER modified and verified byte-for-byte unchanged via SHA-256
- procedure_id: "<tool>.<task>/v1" matching ^[a-z0-9][a-z0-9._-]{0,47}/v[1-9][0-9]*$
- title (<= 160 chars), description (<= 1000 chars)
- runner:
  - runtime: one of "node" | "python" | "python_module" | "executable"
  - entrypoint: safe relative script path inside the skill directory (for node/python/executable; MUST be null/omitted for python_module)
  - module: dotted Python module name (e.g. "pkg.subpkg"), REQUIRED when runtime == "python_module", omitted otherwise
  - venv: optional safe relative virtualenv dir inside skill directory (e.g. ".venv", only valid for python or python_module when detected in packet)
  - runtime_source_dirs: non-empty list of safe relative dirs containing executable code (e.g. ["bin", "src"] or ["src"])
  - runtime_source_exts: non-empty list of lowercase extensions (e.g. [".js", ".mjs"] or [".py"])
- target:
  - allowed_extensions: list of lowercase file suffixes the procedure targets (e.g. [".json"] or [".px.js"]), or [] if any
  - single_file_diff_header: optional exact stdout line header emitted by dry_run before touched file lines (omit/null if none)
  - single_file_diff_line_pattern: optional regex with >=1 capture group for filename under header (omit/null if header is null)
- parameters: object mapping param_name (^[a-z][a-z0-9_]{0,31}$) -> {"required": bool, "flag_safe": true, "description": "..."}
- steps (ALL argv lists run with shell=False using ONLY declared template variables):
  - observe (required in BOTH modes):
    - out_filename (optional): plain filename (e.g. "observe.json") exposing {out_file} outside workspace
    - argv: allowed variables: {target_file}, {work_dir}, {param:<name>}, and {out_file} if out_filename is set ({work_dir} is a confined writable scratch dir strictly outside workspace/target directory)
    - optional_args: list of {"when_param": "<name>", "argv": [...]}
    - extract_json (optional): object mapping var_name -> dotted.json.path to extract from JSON stdout/out_file (exposes {observed:<var_name>} to later steps)
    - followup_commands (optional, <= 2): list of {"name": "step_name", "argv": [... using {target_file}, {work_dir}, {observed:<var>}, {param:<name>}]} whose stdout is appended to observe output
    - capture_artifact (optional, omit/null for non-visual CLIs):
      {"filename": "baseline.png", "rev_filename": "rev_{rev}_before.png", "argv": [... using {target_file}, {artifact_path}, {work_dir}, {observed:<var>}, {param:<name>}], "magic_hex": "89504e470d0a1a0a", "multimodal": true, "optional": true}
      CRITICAL: rev_filename, verify.render.filename, and verify.crop.filename MUST NEVER collide with baseline filename!
  - plan (required in BOTH modes):
    - instructions: self-contained skill-specific instructions (CRITICAL: the runtime plan model sees ONLY these instructions, NOT SKILL.md — so ALWAYS include exact required JSON field names, allowed op/field values, parameter bounds, and a compact concrete payload example) AND when to return {"action":"escalate","reason":"..."} (or {"action":"finish","summary":"..."} in read_only_investigation)
    - payload_format: "json_file" (default) OR "cli_flags" (for CLIs that take repeated flags like --set <k> <v> instead of a JSON file)
    - payload_field: JSON key name (e.g. "ops", "patch", "edits", or "recipe")
    - payload_type: "list" or "object" (MUST be "list" when payload_format == "cli_flags")
    - allowed_flags (REQUIRED when payload_format == "cli_flags", omitted for "json_file"):
      {"--flag": {"arity": 2, "description": "..."}} — model emits [{"flag":"--flag","args":["a","b"]}, ...]
    - max_payload_bytes: int (256..65536), max_payload_items: int (1..64)
    - supports_crops: bool, supports_allow: bool
  - When mode == "read_only_investigation" (DO NOT include dry_run, apply, or verify):
    - execute (REQUIRED):
      - out_filename (optional): plain filename template (e.g. "rev_{rev}_result.json") exposing {out_file} outside workspace
      - argv: allowed variables: {target_file}, {payload_file}, {work_dir}, {observed:<var>}, {param:<name>}, {out_file} (if out_filename is set), plus standalone "{payload_flags}" when payload_format == "cli_flags" (MUST NOT mutate {target_file}!)
      - extract_json (optional): extract vars from JSON output
  - When mode == "edit_target" (default; DO NOT include execute):
    - dry_run (REQUIRED):
      - argv: allowed variables: {target_file}, {payload_file}, {work_dir}, {observed:<var>}, {param:<name>}, plus standalone token "{payload_flags}" when payload_format == "cli_flags" (MUST NOT mutate {target_file}!)
      - allow_flag: optional single CLI flag like "--allow" (or null)
      - require_unchanged_target: true
      - verify_single_file_diff: bool (true ONLY when target.single_file_diff_header is set)
    - apply (REQUIRED):
      - argv: same variables as dry_run (MUST include standalone "{payload_flags}" when payload_format == "cli_flags")
      - allow_flag: optional single CLI flag like "--allow" (or null)
      - extract_json (optional): extract updated vars (e.g. new bundle path) from apply JSON stdout for verify
    - verify (REQUIRED; requires at least render OR check):
      - render (optional): {"filename": "rev_{rev}_after.png", "argv": [... using {target_file}, {artifact_path}, {work_dir}, {observed:<var>}, {param:<name>}], "magic_hex": "89504e470d0a1a0a", "multimodal": true}
      - crop (optional): {"filename": "rev_{rev}_crop_{crop_index}.png", "argv": [... using {target_file}, {artifact_path}, {crop_rect}, {work_dir}, {observed:<var>}, {param:<name>}]}
      - check (optional): {"argv": [... using {target_file}, {work_dir}, {observed:<var>}, {param:<name>}], "require_zero_for_accept": true}
  - review (required in BOTH modes):
    - instructions: concise review criteria (what to verify in artifacts/output, when to accept, refine, or escalate)
- budgets: {"default_max_revisions": 3, "hard_max_revisions": 5, "cmd_timeout_s": 45.0} (up to 180.0 for heavier local tools)
- contract_probe (runs in an isolated temp dir against the real CLI with ZERO project writes):
  - fixture_filename: plain filename (e.g. "probe.ext")
  - fixture_content OR fixture_content_base64 (provide exactly ONE): tiny valid self-contained input file (UTF-8 text or base64 binary <= 64 KiB) that the real CLI parses cleanly
  - payload_filename: plain filename distinct from fixture_filename (e.g. "probe_payload.json")
  - payload_content: tiny valid JSON payload accepted by the CLI (for edit_target: modifies fixture_content; for read_only_investigation: runs a real read-only query/recipe without modifying fixture_content; for cli_flags: JSON list of [{"flag":"...","args":[...]}])
  - steps: 1..12 ordered steps testing the real CLI flags, each with:
    {"name": "step_id", "argv": [... using ONLY {fixture_file}, {payload_file}, {work_dir}, {observed:<var>}, "{payload_flags}" (if cli_flags), and {out_file} if out_filename is set — NEVER literal paths or "/" separators],
     "extract_json": optional dict to feed {observed:<var>} into later probe steps,
     "expect_rc": 0, "expect_stdout_contains": optional string, "expect_unchanged_fixture": bool,
     "expect_changed_fixture": bool (FORBIDDEN in read_only_investigation mode), "verify_single_file_diff": bool, "out_filename": optional filename,
     "expect_out_magic_hex": optional hex string (only when out_filename is set)}
    NOTE: In read_only_investigation mode, {fixture_file} is staged in a separate input/ folder strictly outside {work_dir}, {payload_file}, and {out_file}, and EVERY probe step enforces expect_unchanged_fixture=true."""


def _build_derivation_prompt(packet: dict, *, prior_error: str | None = None, prior_spec: dict | None = None) -> str:
    inv_text = '\n'.join(f'  - {p}' for p in packet['inventory']) or '  (no files found)'
    excerpts_blocks = []
    for ex in packet['excerpts']:
        excerpts_blocks.append(f"--- File: {ex['path']} ---\n{ex['content']}")
    excerpts_text = '\n\n'.join(excerpts_blocks) if excerpts_blocks else '(no CLI/manifest files found)'

    venv_line = (
        f"Detected local Python virtualenv inside skill directory: `{packet['local_venv']}` (usable via runner.venv)."
        if packet.get('local_venv')
        else 'Detected local Python virtualenv inside skill directory: none.'
    )
    parts = [
        f"Analyze managed skill `{packet['skill_id']}` ({packet['skill_name']}).",
        f"Description: {packet['description']}",
        venv_line,
        f"Skill directory inventory (read-only):\n{inv_text}",
        f"SKILL.md effective instructions:\n{packet['effective_text']}",
        f"Selected manifest / CLI excerpts:\n{excerpts_text}",
        _SCHEMA_GUIDE,
    ]
    if prior_error:
        repair = [
            f'Previous candidate failed validation or live isolated CLI probe:\n{prior_error}',
            'Fix ONLY the concrete error above (check exact CLI subcommands, flag names, fixture syntax, '
            'payload schema, stdout headers, and schema constraints).',
        ]
        if prior_spec is not None:
            repair.append('Previous candidate spec JSON:\n' + proc._bound_text(json.dumps(prior_spec, indent=2, ensure_ascii=False), 8000))
        parts.append('\n\n'.join(repair))

    parts.append(
        'Respond with ONLY ONE valid JSON object:\n'
        'Option A — Skill HAS a concrete deterministic local CLI loop (either `mode: "edit_target"` with dry-run/apply/verify, '
        'OR `mode: "read_only_investigation"` with strictly read-only observe/execute query or recipe commands):\n'
        '{\n'
        '  "action": "spec",\n'
        '  "analysis": {\n'
        '    "deterministic_steps": ["..."],\n'
        '    "creative_steps": ["..."],\n'
        '    "escalate_when": ["..."]\n'
        '  },\n'
        '  "spec": { ... valid tare.tools/skill-procedure-spec/1 object ... }\n'
        '}\n'
        'Option B — Skill is pure prose/methodology or lacks a safe deterministic local CLI loop:\n'
        '{\n'
        '  "action": "decline",\n'
        '  "reason": "concrete explanation of why this skill should remain a free-agent skill"\n'
        '}'
    )
    return '\n\n'.join(parts)


def _normalize_analysis(raw) -> dict:
    if not isinstance(raw, dict):
        return {'deterministic_steps': [], 'creative_steps': [], 'escalate_when': []}
    out: dict[str, list[str]] = {}
    for key in ('deterministic_steps', 'creative_steps', 'escalate_when'):
        vals = raw.get(key)
        if isinstance(vals, list):
            out[key] = [str(v).strip()[:240] for v in vals[:12] if isinstance(v, str) and v.strip()]
        else:
            out[key] = []
    return out


def _format_probe_failure(probe: dict) -> str:
    lines = [
        f"Live isolated CLI contract probe returned {probe.get('status')} "
        f"({probe.get('steps_passed')}/{probe.get('steps_total')} passed).",
        f"Failed step: {probe.get('failed_step')} — {probe.get('detail')}",
    ]
    for st in probe.get('steps') or ():
        mark = 'PASS' if st.get('ok') else 'FAIL'
        lines.append(f"  [{mark}] {st.get('name')} rc={st.get('returncode')}: {st.get('detail')}")
    return '\n'.join(lines)


def derive_procedure_spec(
    skill_id: str,
    *,
    route: str | None = None,
    adopt: bool = False,
    run_probe: bool = True,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    timeout_s: int = 240,
    storage_root=None,
    runtime_bin: str | None = None,
    runner_cmd=None,
    see_fn: Callable | None = None,
    deployment_override: tuple[str, dict] | None = None,
) -> dict:
    """Analyze a managed skill and derive a validated, probe-tested pure-data local procedure spec.

    Never writes to managed.json or local procedure storage unless `adopt=True` AND the derived spec
    passes both strict schema validation and its live isolated CLI contract probe (`COMPATIBLE`).
    """
    if type(max_attempts) is not int or not (1 <= max_attempts <= HARD_MAX_ATTEMPTS):
        raise ValueError(f'PROCEDURE_DERIVE_ATTEMPTS_INVALID: must be 1..{HARD_MAX_ATTEMPTS}')
    if adopt and not run_probe:
        raise ValueError('PROCEDURE_DERIVE_ADOPT_REQUIRES_PROBE: cannot use --adopt together with --no-probe')

    packet = collect_skill_derivation_packet(skill_id, storage_root=storage_root)
    if deployment_override is not None:
        route_name, deployment = deployment_override
    else:
        route_name, deployment = proc.resolve_procedure_deployment(
            route=route,
            min_model_class=packet.get('min_model_class') or 'frontier',
            role='implementer',
        )
    model_name = (deployment.get('native_profile') or {}).get('model')
    if see_fn is None:
        from . import turn_engine
        see_fn = turn_engine.see

    attempts: list[dict] = []
    prior_error: str | None = None
    prior_spec: dict | None = None
    final_spec: dict | None = None
    final_analysis = {'deterministic_steps': [], 'creative_steps': [], 'escalate_when': []}
    final_probe: dict | None = None
    decline_reason: str | None = None
    status = 'FAILED'

    for attempt_idx in range(1, max_attempts + 1):
        prompt = _build_derivation_prompt(packet, prior_error=prior_error, prior_spec=prior_spec)
        try:
            raw_reply = see_fn(deployment, prompt, [], timeout=timeout_s, system=DERIVER_SYSTEM, role='implementer')
            parsed = proc._extract_json_object(raw_reply)
        except Exception as exc:
            err = f'Model invocation or JSON parse failed: {exc}'
            attempts.append({'attempt': attempt_idx, 'outcome': 'parse_error', 'detail': err[:500]})
            prior_error = err
            continue

        action = parsed.get('action')
        if action == 'decline':
            reason = parsed.get('reason')
            if not isinstance(reason, str) or not reason.strip():
                err = 'Decline response must include a non-empty string reason.'
                attempts.append({'attempt': attempt_idx, 'outcome': 'invalid_decline', 'detail': err})
                prior_error = err
                continue
            decline_reason = reason.strip()[:800]
            attempts.append({'attempt': attempt_idx, 'outcome': 'declined', 'detail': decline_reason})
            status = 'DECLINED'
            final_spec = None
            final_probe = None
            break

        if action != 'spec' or not isinstance(parsed.get('spec'), dict):
            err = 'Response JSON must have action="spec" with a "spec" object, or action="decline" with "reason".'
            attempts.append({'attempt': attempt_idx, 'outcome': 'invalid_envelope', 'detail': err})
            prior_error = err
            continue

        final_analysis = _normalize_analysis(parsed.get('analysis'))
        raw_spec = parsed['spec']
        prior_spec = deepcopy(raw_spec)
        try:
            validated = proc.validate_procedure_spec(raw_spec)
            _verify_probe_argv_confined(validated)
        except ValueError as exc:
            err = f'Spec schema validation failed: {exc}'
            attempts.append({'attempt': attempt_idx, 'outcome': 'validation_failed', 'detail': err[:600]})
            prior_error = err
            continue

        final_spec = validated
        if not run_probe:
            attempts.append({
                'attempt': attempt_idx,
                'outcome': 'validated_unprobed',
                'procedure_id': validated['procedure_id'],
                'spec_sha256': proc.spec_sha256(validated),
            })
            status = 'DERIVED_UNPROBED'
            break

        _verify_snapshot_runtime_integrity(validated, packet, storage_root=storage_root)
        probe = proc.probe_procedure_contract(
            validated,
            packet['origin_path'],
            origin_git_head=packet.get('origin_git_head'),
            snapshot_id=packet.get('snapshot_id'),
            runtime_bin=runtime_bin,
            runner_cmd=runner_cmd,
        )
        final_probe = probe
        if probe['status'] == 'COMPATIBLE':
            attempts.append({
                'attempt': attempt_idx,
                'outcome': 'verified',
                'procedure_id': validated['procedure_id'],
                'spec_sha256': proc.spec_sha256(validated),
                'steps_passed': probe['steps_passed'],
                'steps_total': probe['steps_total'],
            })
            status = 'DERIVED_VERIFIED'
            break

        err = _format_probe_failure(probe)
        attempts.append({
            'attempt': attempt_idx,
            'outcome': 'probe_failed',
            'procedure_id': validated['procedure_id'],
            'failed_step': probe.get('failed_step'),
            'detail': (probe.get('detail') or '')[:500],
        })
        prior_error = err

    adopted_result = None
    if adopt:
        if status != 'DERIVED_VERIFIED' or final_spec is None:
            raise ValueError(
                f'PROCEDURE_DERIVE_ADOPT_REFUSED: cannot adopt with status={status}'
                + (f' ({decline_reason})' if decline_reason else f' ({prior_error or "probe failed"})')
            )
        _verify_snapshot_runtime_integrity(final_spec, packet, storage_root=storage_root)
        adopted_result = managed.import_skill_procedure(
            packet['skill_id'],
            final_spec,
            bind=True,
            verify=True,
            storage_root=storage_root,
            runtime_bin=runtime_bin,
            runner_cmd=runner_cmd,
        )
        if not adopted_result.get('probe') or adopted_result['probe'].get('status') != 'COMPATIBLE':
            raise ValueError('PROCEDURE_DERIVE_ADOPT_PROBE_REGRESSED: verification failed during adoption')

    return {
        'schema': DERIVATION_SCHEMA,
        'authority': 'NONE' if not adopt else 'LOCAL_STORAGE_ONLY',
        'repo_modified': False,
        'skill_id': packet['skill_id'],
        'skill_name': packet['skill_name'],
        'origin_path': packet['origin_path'],
        'snapshot_id': packet['snapshot_id'],
        'route_name': route_name,
        'model_name': model_name,
        'status': status,
        'adopted': bool(adopted_result),
        'adopted_path': (adopted_result['saved']['path'] if adopted_result else None),
        'procedure_id': (final_spec['procedure_id'] if final_spec else None),
        'spec_sha256': (proc.spec_sha256(final_spec) if final_spec else None),
        'decline_reason': decline_reason,
        'analysis': final_analysis,
        'spec': final_spec,
        'probe': (adopted_result['probe'] if adopted_result else final_probe),
        'attempts': attempts,
        'derived_at': _now_iso(),
    }


def format_derivation(report: dict) -> str:
    """Human-readable summary of a skill procedure derivation report."""
    lines = [
        f"Skill: {report['skill_id']} ({report['skill_name']})",
        f"Route: {report.get('route_name') or '?'}  Model: {report.get('model_name') or '?'}",
        f"Derivation status: {report['status']}  Adopted locally: {report['adopted']}",
    ]
    if report.get('procedure_id'):
        lines.append(
            f"Candidate procedure: {report['procedure_id']}  "
            f"Spec SHA-256: {(report.get('spec_sha256') or '')[:16]}"
        )
    if report.get('decline_reason'):
        lines.append(f"Declined reason: {report['decline_reason']}")
    analysis = report.get('analysis') or {}
    if analysis.get('deterministic_steps'):
        lines.append('Deterministic host steps: ' + '; '.join(analysis['deterministic_steps']))
    if analysis.get('creative_steps'):
        lines.append('Creative model steps: ' + '; '.join(analysis['creative_steps']))
    if analysis.get('escalate_when'):
        lines.append('Escalate to free agent when: ' + '; '.join(analysis['escalate_when']))
    probe = report.get('probe')
    if isinstance(probe, dict):
        lines.append(
            f"Isolated CLI probe: {probe['status']} "
            f"({probe['steps_passed']}/{probe['steps_total']} passed) - {probe['detail']}"
        )
        for st in probe.get('steps') or ():
            mark = 'PASS' if st['ok'] else 'FAIL'
            lines.append(f"  [{mark}] {st['name']} ({st['duration_ms']} ms): {st['detail']}")
    if report.get('adopted_path'):
        lines.append(f"Stored locally at: {report['adopted_path']}")
    elif report['status'] == 'DERIVED_VERIFIED':
        lines.append(
            f"Dry-run only (nothing written). Run with `--adopt` or `--out spec.json` + "
            f"`tare skills procedure {report['skill_id']} --import-spec spec.json --verify` to adopt locally."
        )
    return '\n'.join(lines)
