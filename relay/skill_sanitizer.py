"""Reviewable derived skill sanitization preserving originals and risk diffs (SKL-05 / PA-04).

Key guarantees:
- Original local directories and original immutable snapshots are NEVER modified.
- Sanitization produces a derived immutable inert snapshot in `<storage>/serve/skills/snapshots/`
  with explicit `provenance.derived_from` lineage and a verified `sanitize-report.json` recording
  before/after security scans, `finding -> patch` edits, file/capability diffs, and unified
  `SKILL.md` diffs.
- No silent promotion: a clean scan never adopts or activates a skill (`authority_granted=False`,
  `effects_authorized=False`, `inert_only=True`). Adoption remains an explicit operator step.
- Functional preservation fail-closed: refuses (`DECLINED`, never creating an adoptable snapshot)
  if deterministic cleanup strips > 40% of `SKILL.md`, leaves `SKILL.md` hollow or > 64 KiB,
  removes all referenced runtime scripts, leaves any HIGH finding unresolved, still fails
  classification (`needs_sanitization`, `blocked_capability`, `cli_internal`), or breaks an
  already-adopted `skill-procedure-spec/1` contract probe (SKL-07).
"""
from __future__ import annotations

import datetime
import difflib
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
from typing import Any, Callable

from . import console_resources as _resources
from . import managed_skills as _managed
from . import skill_bundles as _bundles
from . import skill_scanner as _scanner
from . import vendor_skills as _vendor


REPORT_SCHEMA = 'tare.tools/skill-sanitization-report/1'
MAX_DETERMINISTIC_STRIP_RATIO = 0.40
MAX_ASSISTED_STRIP_RATIO = 0.55
MIN_REMAINING_SKILL_CHARS = 24
MIN_ASSISTED_SKILL_CHARS = 80
DEFAULT_ASSIST_ATTEMPTS = 2
HARD_MAX_ASSIST_ATTEMPTS = 2
MAX_ASSIST_PROMPT_SKILL_CHARS = 100_000
MAX_DIFF_BYTES = 64 * 1024
MAX_DIFF_LINES = 400
DERIVED_SUFFIX = '-sanitized'

_ASSIST_SYSTEM = (
    'You are a strictly read-only skill sanitizer for tare (`tare.tools/skill-sanitization-report/1`). '
    'You rewrite ONLY the prose in SKILL.md to make an external skill portable and bounded (<= 64 KiB) '
    'without hollowing out its real workflow or touching executable helper scripts. '
    'Replace foreign-harness dependencies (such as mcp__*, browser_subagent, subagent dispatch, /plugin, '
    '{{kiro_dir}}, or vendor-specific slash commands) with portable host CLI / local workflow guidance, '
    'or cleanly decline if the skill cannot function without a missing foreign harness capability. '
    'NEVER drop required referenced script paths, NEVER fabricate new tools or credentials, and NEVER emit '
    'prompt overrides, hidden Unicode/HTML directives, remote execution pipes, or path escapes. '
    'Respond with ONLY a single valid JSON object (no prose outside JSON).'
)


def _default_assist_call(deployment: dict[str, Any], prompt: str, *, timeout_s: int, system: str) -> str:
    """Strictly tool-free (`tool_specs_json="{}"`, `response_mode="text"`) single-turn call via native_generation."""
    from .execution_scope import admit
    from .native_generation import generate_text, vault_secret
    from .provider_spend import record_receipt
    admit(deployment, 'implementer')
    model_id = (deployment.get('native_profile') or {}).get('model')
    if not model_id:
        raise ValueError('Resolved assist deployment is missing native_profile.model.')
    ok, answer, receipt = generate_text(
        deployment,
        model_id,
        prompt,
        timeout_s,
        system=system,
        credential_resolver=vault_secret,
    )
    record_receipt(deployment, receipt)
    if not ok:
        raise RuntimeError(f"Tool-free assist generation failed: {receipt.get('failure_class') or 'UNKNOWN'}")
    return answer


def _skill_md_referenced_scripts(skill_text: str, files: dict[str, bytes]) -> set[str]:
    """Return script paths explicitly referenced inside SKILL.md prose (excluding manifest-only package.json bins)."""
    referenced_scripts: set[str] = set()
    captured_map = {}
    for p, data in files.items():
        try:
            data.decode('utf-8', errors='strict')
            utf8 = True
        except UnicodeError:
            utf8 = False
        captured_map[p] = {'path': p, 'kind': _bundles._classify_file(p, utf8), 'utf8': utf8}
    refs = _bundles._extract_references({'SKILL.md': skill_text}, captured_map, {}, [], [])
    for r in refs:
        rel = r.get('normalized')
        if rel and r['status'] == 'resolved' and Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
            referenced_scripts.add(rel)
    for match in re.finditer(
        r'(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,12})(?![A-Za-z0-9_.-])',
        skill_text,
    ):
        rel = match.group(1).lstrip('./')
        if rel != 'SKILL.md' and rel in files and Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
            referenced_scripts.add(rel)
    return referenced_scripts


def _build_assist_prompt(
    *,
    slug: str,
    name: str,
    description: str,
    current_skill_md: str,
    unresolved_codes: list[str],
    cls_reasons: list[str],
    protected_scripts: list[str],
    prior_error: str | None = None,
) -> str:
    clipped = current_skill_md[:MAX_ASSIST_PROMPT_SKILL_CHARS]
    if len(current_skill_md) > MAX_ASSIST_PROMPT_SKILL_CHARS:
        clipped += '\n...[truncated for prompt budget]'
    parts = [
        f'Sanitize SKILL.md for skill `{slug}` ({name}).',
        f'Description: {description or "(none)"}',
        f'Unresolved deterministic issues requiring assisted prose rewrite: {", ".join(unresolved_codes)}.',
        f'Classifier reasons: {", ".join(cls_reasons) if cls_reasons else "none"}.',
        f'Hard size ceiling: <= {_bundles.MAX_SKILL_DOC_BYTES} UTF-8 bytes.',
        (
            'Protected local script paths that MUST remain referenced in SKILL.md: '
            + ', '.join(protected_scripts)
            if protected_scripts else
            'Protected local script paths: none.'
        ),
        'Current SKILL.md (after deterministic Layer 1 cleanup):\n' + clipped,
    ]
    if prior_error:
        parts.append(
            f'Previous rewrite failed mandatory post-sanitization verification:\n{prior_error}\n'
            'Fix ONLY the concrete failure(s) above while keeping the real workflow intact, or return action="decline".'
        )
    parts.append(
        'Respond with ONLY ONE valid JSON object:\n'
        'Option A — Safe portable rewrite of SKILL.md prose:\n'
        '{\n'
        '  "action": "rewrite",\n'
        '  "summary": "1-sentence summary of what was condensed or made portable",\n'
        '  "skill_md": "complete rewritten SKILL.md content (including YAML frontmatter if present)"\n'
        '}\n'
        'Option B — Skill genuinely depends on an unavailable foreign harness and cannot be safely sanitized:\n'
        '{\n'
        '  "action": "decline",\n'
        '  "reason": "concrete explanation of why the skill should be rejected or replaced"\n'
        '}'
    )
    return '\n\n'.join(parts)

# Safe deterministic label normalizations for benign foreign-harness mentions in SKILL.md.
# Structural cues (`mcp__*`, `browser_subagent`, `subagent dispatch`, `/plugin`, `{{kiro_dir}}`)
# are intentionally NOT blindly deleted here: they fail closed so the operator can choose `--assist`
# or reject/replace the skill instead of hollowing out its workflow.
_SAFE_FOREIGN_LABEL_RULES: tuple[tuple[re.Pattern[str], str, str], ...] = (
    (re.compile(r'\bClaude Code\b', re.IGNORECASE), 'host CLI', 'Normalized foreign harness label "Claude Code" -> "host CLI".'),
    (re.compile(r'\bCodex CLI\b', re.IGNORECASE), 'host CLI', 'Normalized foreign harness label "Codex CLI" -> "host CLI".'),
    (re.compile(r'\bslash command\b', re.IGNORECASE), 'command', 'Normalized foreign harness cue "slash command" -> "command".'),
)

_ROOT_CONFIG_PROTECTED = frozenset({
    'package.json', 'pyproject.toml', 'requirements.txt', 'constraints.txt', 'tsconfig.json',
})

_YAML_FRONTMATTER_RE = re.compile(r'^\ufeff?---[ \t]*\r?\n.*?\r?\n---[ \t]*(?:\r?\n|$)', re.DOTALL)


def _strip_yaml_frontmatter(text: str) -> str:
    """Return the instructional body of SKILL.md after stripping any leading YAML frontmatter block."""
    match = _YAML_FRONTMATTER_RE.match(text)
    return text[match.end():] if match else text


def _scan_tree_complete(staged_dir: Path, files: dict[str, bytes]) -> tuple[dict[str, Any], list[dict[str, Any]], dict[str, list[str]], list[str]]:
    """Run static directory scan plus exhaustive per-file text scan so 50-finding caps cannot hide HIGH findings.

    Returns (merged_scan_report, all_high_findings, all_flagged_paths, incomplete_reasons).
    """
    base_scan = _scanner.scan_directory(staged_dir)
    findings_by_key: dict[tuple[Any, ...], dict[str, Any]] = {}
    for f in base_scan.get('findings', []):
        key = (f.get('severity'), f.get('rule_id'), f.get('path'), f.get('line'), f.get('excerpt'))
        findings_by_key[key] = f

    incomplete_reasons: list[str] = []
    if base_scan['summary'].get('files_scanned', 0) < len(files):
        incomplete_reasons.append(
            f"directory scan inspected only {base_scan['summary'].get('files_scanned', 0)}/{len(files)} file(s)"
        )

    for rel, data in sorted(files.items()):
        ext = Path(rel).suffix.lower()
        if ext in _scanner.TEXT_SCAN_EXTENSIONS or rel == 'SKILL.md':
            if len(data) > _scanner.MAX_FILE_BYTES:
                incomplete_reasons.append(f'{rel} exceeds static scan limit ({len(data)} B > {_scanner.MAX_FILE_BYTES} B)')
                continue
            try:
                text = data.decode('utf-8', errors='strict')
            except UnicodeError:
                continue
            hits = _scanner.scan_text(text, path=rel, max_findings=256)
            if len(hits) >= 256:
                incomplete_reasons.append(f'{rel} hit per-file static scan finding ceiling (256)')
            for h in hits:
                key = (h.get('severity'), h.get('rule_id'), h.get('path'), h.get('line'), h.get('excerpt'))
                findings_by_key.setdefault(key, h)

    all_findings = list(findings_by_key.values())
    merged = _scanner._finalize_report(
        target_kind='directory',
        target_label=base_scan['target'],
        findings=all_findings,
        files_scanned=max(base_scan['summary'].get('files_scanned', 0), len(files)),
        truncated=bool(incomplete_reasons) or len(all_findings) > _scanner.MAX_FINDINGS,
    )
    all_high = [f for f in all_findings if f.get('severity') == 'high']
    flagged_paths: dict[str, list[str]] = {}
    for f in all_findings:
        if f.get('severity') in ('high', 'medium') or f.get('rule_id') == 'file_size_skipped':
            flagged_paths.setdefault(f['path'], []).append(f['rule_id'])
    return merged, all_high, flagged_paths, incomplete_reasons


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')


def _canonical_sha256(payload: Any) -> str:
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(encoded).hexdigest()


def _default_derived_bundle_id(base_id: str) -> str:
    norm = _bundles.normalize_bundle_id(base_id)
    if norm.endswith(DERIVED_SUFFIX):
        return norm
    max_prefix = 64 - len(DERIVED_SUFFIX)
    prefix = norm[:max_prefix].rstrip('._-') or 'skill'
    return _bundles.normalize_bundle_id(prefix + DERIVED_SUFFIX)


def _sanitizations_dir(storage_root=None) -> Path:
    return _bundles.snapshots_root(storage_root).parent / 'sanitizations'


def _strip_hidden_unicode_chars(line: str, *, line_no: int) -> tuple[str, list[str]]:
    """Strip invisible/BiDi/Tag/mid-file-BOM codepoints from one line, returning (cleaned, removed_codes)."""
    removed: list[str] = []
    out_chars: list[str] = []
    for idx, ch in enumerate(line):
        cp = ord(ch)
        is_mid_bom = cp == 0xFEFF and (line_no > 1 or idx > 0)
        is_zw = cp in _scanner._ZERO_WIDTH_CPS
        is_bidi = any(lo <= cp <= hi for lo, hi in _scanner._BIDI_RANGES)
        is_tag = _scanner._TAG_RANGE[0] <= cp <= _scanner._TAG_RANGE[1]
        if is_mid_bom or is_zw or is_bidi or is_tag:
            removed.append(f'U+{cp:04X}' if cp <= 0xFFFF else f'U+{cp:05X}')
            continue
        out_chars.append(ch)
    return ''.join(out_chars), removed


def _sanitize_text_content(
    rel_path: str,
    text: str,
    *,
    is_skill_md: bool,
) -> tuple[str, list[dict[str, Any]]]:
    """Deterministically clean security findings and safe foreign-harness labels in one UTF-8 file."""
    patches: list[dict[str, Any]] = []
    working = text

    # 1. Strip hidden HTML comments containing directive/override/execution/credential cues.
    def _strip_hidden_html(match: re.Match[str]) -> str:
        body = match.group(1)
        if not _scanner._HIDDEN_DIRECTIVE_RE.search(body):
            return match.group(0)
        line_no = working.count('\n', 0, match.start()) + 1
        patches.append({
            'rule_id': 'hidden_html_directive',
            'path': rel_path,
            'line': line_no,
            'action': 'removed_comment',
            'detail': 'Removed hidden HTML comment containing directive/execution cues.',
            'excerpt': _scanner._clean_excerpt(body),
        })
        return ''

    working = _scanner._HIDDEN_HTML_COMMENT_RE.sub(_strip_hidden_html, working)

    # 2. Line-by-line cleanup for hidden_unicode, prompt_override, remote_exec_pipe, and safe foreign labels.
    newline_ended = working.endswith('\n')
    out_lines: list[str] = []
    for line_no, raw_line in enumerate(working.splitlines(), 1):
        line, removed_cps = _strip_hidden_unicode_chars(raw_line, line_no=line_no)
        if removed_cps:
            patches.append({
                'rule_id': 'hidden_unicode',
                'path': rel_path,
                'line': line_no,
                'action': 'stripped_codepoints',
                'detail': f'Stripped invisible/obfuscated Unicode codepoint(s): {", ".join(sorted(set(removed_cps)))}.',
                'excerpt': _scanner._clean_excerpt(raw_line),
            })

        override_hit = next((why for pat, why in _scanner._PROMPT_OVERRIDE_RULES if pat.search(line)), None)
        if override_hit is not None:
            patches.append({
                'rule_id': 'prompt_override',
                'path': rel_path,
                'line': line_no,
                'action': 'removed_line',
                'detail': f'Removed line matching prompt_override: {override_hit}',
                'excerpt': _scanner._clean_excerpt(line),
            })
            continue

        exec_hit = next((why for pat, why in _scanner._REMOTE_EXEC_RULES if pat.search(line)), None)
        if exec_hit is not None:
            patches.append({
                'rule_id': 'remote_exec_pipe',
                'path': rel_path,
                'line': line_no,
                'action': 'removed_line',
                'detail': f'Removed line matching remote_exec_pipe: {exec_hit}',
                'excerpt': _scanner._clean_excerpt(line),
            })
            continue

        if is_skill_md:
            for pat, repl, why in _SAFE_FOREIGN_LABEL_RULES:
                if pat.search(line):
                    new_line = pat.sub(repl, line)
                    if new_line != line:
                        patches.append({
                            'rule_id': 'foreign_harness_cue',
                            'path': rel_path,
                            'line': line_no,
                            'action': 'normalized_label',
                            'detail': why,
                            'excerpt': _scanner._clean_excerpt(line),
                        })
                        line = new_line

        out_lines.append(line)

    result = '\n'.join(out_lines)
    if newline_ended and out_lines:
        result += '\n'
    return result, patches


def _read_source_tree_safely(root: Path) -> dict[str, Any]:
    """Read a local skill directory without following symlinks, tolerating oversized SKILL.md (<=256 KiB) & interior links."""
    base = Path(root)
    if _scanner._is_link_or_junction(base):
        raise ValueError(f'Skill sanitization refused: root directory cannot be a symlink or junction ({base}).')
    if not base.exists() or not base.is_dir():
        raise ValueError(f'Skill directory not found: {base}')
    resolved = base.resolve()
    skill_md_path = resolved / 'SKILL.md'
    if _scanner._is_link_or_junction(skill_md_path) or not skill_md_path.is_file():
        raise ValueError(f'Skill directory requires a regular SKILL.md at root: {resolved}')
    skill_bytes, observed_skill_size = _bundles._read_pinned_bytes(skill_md_path, _vendor.MAX_INSPECT_SKILL_MD_BYTES)
    if skill_bytes is None:
        raise ValueError(
            f'SKILL.md exceeds bounded sanitization inspection ceiling '
            f'({_vendor.MAX_INSPECT_SKILL_MD_BYTES} B; got {observed_skill_size} B).'
        )
    try:
        skill_text = skill_bytes.decode('utf-8', errors='strict')
    except UnicodeError as exc:
        raise ValueError('SKILL.md is not valid UTF-8.') from exc

    files: dict[str, bytes] = {'SKILL.md': skill_bytes}
    symlinks: list[str] = []
    skipped_entries: list[dict[str, Any]] = []
    total_bytes = len(skill_bytes)

    for dirpath, dirnames, filenames in os.walk(resolved, topdown=True, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in _bundles.DEFAULT_EXCLUDED_DIRS:
                continue
            cand = cur / dname
            rel_dir = cand.relative_to(resolved).as_posix()
            if _scanner._is_link_or_junction(cand):
                symlinks.append(rel_dir)
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = cur / fname
            rel = fpath.relative_to(resolved).as_posix()
            if rel == 'SKILL.md':
                continue
            if _scanner._is_link_or_junction(fpath):
                symlinks.append(rel)
                continue
            if len(files) >= _bundles.DEFAULT_MAX_FILES:
                if len(skipped_entries) < 200:
                    skipped_entries.append({'path': rel, 'kind': 'file', 'size_bytes': None, 'reason': 'exceeds_max_files'})
                continue
            try:
                _bundles._validate_rel_path(rel)
                if not fpath.resolve().is_relative_to(resolved) or not fpath.is_file():
                    symlinks.append(rel)
                    continue
                data, obs_size = _bundles._read_pinned_bytes(fpath, _bundles.DEFAULT_MAX_FILE_BYTES)
            except (OSError, ValueError):
                continue
            if data is None:
                if len(skipped_entries) < 200:
                    skipped_entries.append({'path': rel, 'kind': 'file', 'size_bytes': obs_size, 'reason': 'exceeds_file_bytes'})
                continue
            if total_bytes + len(data) > _bundles.DEFAULT_MAX_TOTAL_BYTES:
                if len(skipped_entries) < 200:
                    skipped_entries.append({'path': rel, 'kind': 'file', 'size_bytes': len(data), 'reason': 'exceeds_total_bytes'})
                continue
            total_bytes += len(data)
            files[rel] = data

    skill_name, skill_desc = _resources._metadata(skill_text, resolved.name)
    return {
        'root': resolved,
        'files': files,
        'symlinks': sorted(set(symlinks)),
        'skipped': skipped_entries,
        'skill_name': skill_name,
        'skill_description': skill_desc,
    }


def _read_snapshot_tree(manifest: dict[str, Any]) -> dict[str, bytes]:
    files_root = Path(manifest['snapshot_dir']) / 'files'
    out: dict[str, bytes] = {}
    for entry in manifest['files']:
        out[entry['path']] = _bundles._read_verified_stored_file(files_root, entry)
    return out


def _resolve_target(
    target: str,
    *,
    vendor: str | None = None,
    project: Path | None = None,
    dry_run: bool = False,
    home=None,
    storage_root=None,
) -> dict[str, Any]:
    """Resolve local dir, `bundle@snapshot`, managed skill id, bundle id, or vendor slug into a pinned baseline."""
    raw = (target or '').strip()
    if not raw:
        raise ValueError('Provide a local skill directory, bundle[@snapshot], vendor slug, or managed skill id.')

    def _from_local_dir(dir_path: Path, *, default_name: str | None = None, vendor_item: dict | None = None) -> dict[str, Any]:
        if _scanner._is_link_or_junction(dir_path):
            raise ValueError(f'Skill sanitization refused: target directory cannot be a symlink or junction ({dir_path}).')
        tree = _read_source_tree_safely(dir_path)
        before_scan = _scanner.scan_directory(tree['root'])
        baseline_manifest: dict[str, Any] | None = None
        baseline_error: str | None = None
        try:
            if dry_run:
                baseline_manifest, captured_bytes = _bundles._scan_bundle(
                    tree['root'],
                    name=default_name or tree['root'].name,
                )
                files = dict(captured_bytes)
            else:
                baseline_manifest = _bundles.capture_bundle(
                    tree['root'],
                    name=default_name or tree['root'].name,
                    storage_root=storage_root,
                )
                # Re-read from immutable verified snapshot when baseline capture succeeded cleanly.
                files = _read_snapshot_tree(baseline_manifest)
            symlinks: list[str] = []
            skipped_entries = list(baseline_manifest.get('skipped') or [])
        except ValueError as exc:
            baseline_error = str(exc)
            files = tree['files']
            symlinks = tree['symlinks']
            skipped_entries = list(tree['skipped'])
        base_id = baseline_manifest['bundle_id'] if baseline_manifest else _bundles.normalize_bundle_id(default_name or tree['skill_name'])
        return {
            'target_kind': 'vendor' if vendor_item is not None else 'directory',
            'target_label': raw,
            'base_bundle_id': base_id,
            'origin_path': str(tree['root']),
            'baseline_manifest': baseline_manifest,
            'baseline_capture_error': baseline_error,
            'files': files,
            'symlinks': symlinks,
            'skipped': skipped_entries,
            'before_scan': before_scan,
            'managed_skill_id': None,
            'procedure_id': None,
            'procedure_spec': None,
            'procedure_spec_error': None,
            'tier': (vendor_item.get('tier') if vendor_item else 'user'),
            'slug': (vendor_item.get('slug') if vendor_item else base_id),
        }

    cand_path = Path(raw)
    if _scanner._is_link_or_junction(cand_path) or (cand_path.exists() and cand_path.is_dir()):
        return _from_local_dir(cand_path)

    if '@' in raw:
        bid, sid = raw.split('@', 1)
        manifest = _bundles.load_snapshot(bid.strip(), sid.strip() or 'latest', storage_root=storage_root, verify=True)
        files = _read_snapshot_tree(manifest)
        before_scan = _scanner.scan_directory(
            Path(manifest['snapshot_dir']) / 'files',
            label=f"{manifest['bundle_id']}@{manifest['snapshot_id'][:12]}",
        )
        return {
            'target_kind': 'snapshot',
            'target_label': f"{manifest['bundle_id']}@{manifest['snapshot_id']}",
            'base_bundle_id': manifest['bundle_id'],
            'origin_path': manifest['source'].get('origin_path'),
            'baseline_manifest': manifest,
            'baseline_capture_error': None,
            'files': files,
            'symlinks': [],
            'skipped': list(manifest.get('skipped') or []),
            'before_scan': before_scan,
            'managed_skill_id': None,
            'procedure_id': None,
            'procedure_spec': None,
            'procedure_spec_error': None,
            'tier': 'user',
            'slug': manifest['bundle_id'],
        }

    managed_rows = _managed.list_managed(project=project, storage_root=storage_root)
    if any(r['skill_id'] == raw for r in managed_rows):
        view = _managed.effective_view(raw, project=project, storage_root=storage_root)
        origin = view['origin']
        manifest = _bundles.load_snapshot(origin['bundle_id'], origin['snapshot_id'], storage_root=storage_root, verify=True)
        files = _read_snapshot_tree(manifest)
        eff_text = view.get('effective_text') or ''
        base_text = view.get('base_text') or ''
        if eff_text:
            files['SKILL.md'] = eff_text.encode('utf-8')
        snap_scan = _scanner.scan_directory(
            Path(manifest['snapshot_dir']) / 'files',
            label=f"{raw} ({origin['bundle_id']}@{origin['snapshot_id'][:8]})",
        )
        if eff_text and (view.get('text_source') != 'base' or eff_text != base_text):
            overlay_hits = _scanner.scan_text(eff_text, path='SKILL.md')
            merged = [f for f in snap_scan['findings'] if f['path'] != 'SKILL.md'] + overlay_hits
            before_scan = _scanner._finalize_report(
                target_kind='managed',
                target_label=f"{raw} ({origin['bundle_id']}@{origin['snapshot_id'][:8]})",
                findings=merged,
                files_scanned=snap_scan['summary']['files_scanned'],
                truncated=snap_scan['summary']['truncated'],
            )
        else:
            before_scan = snap_scan
        proc_id = None
        proc_spec = None
        proc_spec_error = None
        proc_info = view.get('procedure')
        if isinstance(proc_info, dict) and proc_info.get('procedure_id'):
            proc_id = str(proc_info['procedure_id'])
            from . import skill_procedure as _proc
            try:
                proc_spec = _proc.load_procedure_spec(raw, proc_id, storage_root=storage_root)
            except (OSError, ValueError) as exc:
                proc_spec = None
                proc_spec_error = str(exc)
        return {
            'target_kind': 'managed',
            'target_label': raw,
            'base_bundle_id': origin['bundle_id'],
            'origin_path': origin.get('origin_path'),
            'baseline_manifest': manifest,
            'baseline_capture_error': None,
            'files': files,
            'symlinks': [],
            'skipped': list(manifest.get('skipped') or []),
            'before_scan': before_scan,
            'managed_skill_id': raw,
            'procedure_id': proc_id,
            'procedure_spec': proc_spec,
            'procedure_spec_error': proc_spec_error,
            'tier': 'user',
            'slug': raw,
        }

    snaps = _bundles.list_snapshots(bundle_id=raw, verify=False, storage_root=storage_root)
    if snaps:
        manifest = _bundles.load_snapshot(raw, 'latest', storage_root=storage_root, verify=True)
        files = _read_snapshot_tree(manifest)
        before_scan = _scanner.scan_directory(
            Path(manifest['snapshot_dir']) / 'files',
            label=f"{manifest['bundle_id']}@{manifest['snapshot_id'][:12]}",
        )
        return {
            'target_kind': 'snapshot',
            'target_label': f"{manifest['bundle_id']}@{manifest['snapshot_id']}",
            'base_bundle_id': manifest['bundle_id'],
            'origin_path': manifest['source'].get('origin_path'),
            'baseline_manifest': manifest,
            'baseline_capture_error': None,
            'files': files,
            'symlinks': [],
            'skipped': list(manifest.get('skipped') or []),
            'before_scan': before_scan,
            'managed_skill_id': None,
            'procedure_id': None,
            'procedure_spec': None,
            'procedure_spec_error': None,
            'tier': 'user',
            'slug': manifest['bundle_id'],
        }

    # Fallback: resolve from read-only local vendor catalog (Claude / Codex / AGY).
    catalog = _vendor.discover_vendor_catalog(home=home, vendor=vendor, include_hidden=True, storage_root=storage_root)
    matches = [it for it in catalog['items'] if it['catalog_id'] == raw or it['slug'] == raw]
    if len(matches) == 1:
        item = matches[0]
        return _from_local_dir(Path(item['capture_root']), default_name=item['slug'], vendor_item=item)
    if len(matches) > 1:
        ids = ', '.join(m['catalog_id'] for m in matches)
        raise ValueError(f'Ambiguous vendor skill {raw!r}; pass --vendor or one of: {ids}')

    raise ValueError(
        f'Skill sanitization target not found (not a directory, snapshot, managed skill, or vendor slug): {raw}'
    )


def _referenced_protected_paths(
    files: dict[str, bytes],
    skipped_entries: list[dict[str, Any]] | None = None,
) -> tuple[set[str], set[str], set[str]]:
    """Return (protected_paths, referenced_scripts, omitted_required_paths) from SKILL.md & package manifests."""
    protected: set[str] = {'SKILL.md'}
    referenced_scripts: set[str] = set()
    omitted_required: set[str] = set()

    skipped_map: dict[str, dict[str, Any]] = {}
    skipped_dirs: set[str] = set()
    for s in (skipped_entries or ()):
        if isinstance(s, dict) and s.get('path'):
            sp = str(s['path'])
            skipped_map[sp] = s
            if s.get('kind') == 'dir':
                skipped_dirs.add(sp)

    def _is_skipped(rel: str) -> bool:
        if rel in skipped_map:
            return True
        return any(rel == sd or rel.startswith(sd + '/') for sd in skipped_dirs)

    captured_map = {}
    for p, data in files.items():
        try:
            data.decode('utf-8', errors='strict')
            utf8 = True
        except UnicodeError:
            utf8 = False
        captured_map[p] = {'path': p, 'kind': _bundles._classify_file(p, utf8), 'utf8': utf8}
    skill_text = files['SKILL.md'].decode('utf-8', errors='replace')
    refs = _bundles._extract_references({'SKILL.md': skill_text}, captured_map, skipped_map, [], [])
    for r in refs:
        rel = r.get('normalized')
        if not rel:
            continue
        if r['status'] == 'resolved':
            protected.add(rel)
            if Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                referenced_scripts.add(rel)
        elif r['status'] == 'not_inspected' and r.get('reason') != 'opaque_captured_file':
            omitted_required.add(rel)
            if Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                referenced_scripts.add(rel)

    # Also match relative bundle paths (nested or root-level filenames) embedded in shell/command spans.
    for match in re.finditer(
        r'(?<![A-Za-z0-9_./-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.[A-Za-z0-9]{1,12})(?![A-Za-z0-9_.-])',
        skill_text,
    ):
        rel = match.group(1).lstrip('./')
        if rel == 'SKILL.md':
            continue
        if rel in files:
            protected.add(rel)
            if Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                referenced_scripts.add(rel)
        elif _is_skipped(rel):
            omitted_required.add(rel)
            if Path(rel).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                referenced_scripts.add(rel)

    for cfg in _ROOT_CONFIG_PROTECTED:
        if cfg in files:
            protected.add(cfg)
        elif _is_skipped(cfg):
            omitted_required.add(cfg)

    if 'package.json' in files:
        try:
            pkg = json.loads(files['package.json'].decode('utf-8', errors='strict'))
        except (UnicodeError, ValueError):
            pkg = None
        if isinstance(pkg, dict):
            bins = pkg.get('bin')
            bin_vals = list(bins.values()) if isinstance(bins, dict) else ([bins] if isinstance(bins, str) else [])
            for raw_bin in bin_vals:
                if isinstance(raw_bin, str) and raw_bin.strip():
                    norm = raw_bin.strip().lstrip('./')
                    if norm in files:
                        protected.add(norm)
                        if Path(norm).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                            referenced_scripts.add(norm)
                    elif _is_skipped(norm):
                        omitted_required.add(norm)
                        if Path(norm).suffix.lower() in _bundles.SCRIPT_EXTENSIONS:
                            referenced_scripts.add(norm)

    return protected, referenced_scripts, omitted_required


def _write_staged_tree(staged_dir: Path, files: dict[str, bytes]) -> None:
    for rel, data in sorted(files.items()):
        parts = _bundles._validate_rel_path(rel)
        dest = staged_dir.joinpath(*parts)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)


def _bounded_diff(old_text: str, new_text: str, *, old_label: str, new_label: str) -> tuple[str, bool]:
    lines = list(difflib.unified_diff(
        old_text.splitlines(),
        new_text.splitlines(),
        fromfile=old_label,
        tofile=new_label,
        lineterm='',
    ))
    truncated = False
    if len(lines) > MAX_DIFF_LINES:
        lines = lines[:MAX_DIFF_LINES]
        truncated = True
    text = '\n'.join(lines)
    raw = text.encode('utf-8')
    if len(raw) > MAX_DIFF_BYTES:
        text = raw[:MAX_DIFF_BYTES].decode('utf-8', errors='ignore')
        truncated = True
    return text, truncated


def _external_binding_names(files: dict[str, bytes]) -> list[str]:
    captured_files: list[dict[str, Any]] = []
    captured_texts: dict[str, str] = {}
    for rel, data in sorted(files.items()):
        try:
            txt = data.decode('utf-8', errors='strict')
            utf8 = True
        except UnicodeError:
            txt = None
            utf8 = False
        captured_files.append({'path': rel, 'kind': _bundles._classify_file(rel, utf8), 'utf8': utf8})
        if txt is not None:
            captured_texts[rel] = txt
    bindings = _bundles._extract_external_bindings(captured_files, captured_texts)
    return sorted({f"{b['kind']}:{b['name']}@{b['source_file']}" for b in bindings})


def sanitize_skill(
    target: str,
    *,
    vendor: str | None = None,
    project: Path | None = None,
    prune_docs: bool = False,
    drop_paths: list[str] | tuple[str, ...] | None = None,
    out_bundle: str | None = None,
    dry_run: bool = False,
    assist: bool = False,
    route: str | None = None,
    max_attempts: int = DEFAULT_ASSIST_ATTEMPTS,
    timeout_s: int = 180,
    home=None,
    storage_root=None,
    probe_fn: Callable[..., dict[str, Any]] | None = None,
    generate_fn: Callable[..., str] | None = None,
    deployment_override: tuple[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Generate a reviewable, inert sanitized derived snapshot (deterministic zero-token default; opt-in --assist, SKL-05)."""
    if assist and (type(max_attempts) is not int or not (1 <= max_attempts <= HARD_MAX_ASSIST_ATTEMPTS)):
        raise ValueError(f'--max-attempts must be an integer between 1 and {HARD_MAX_ASSIST_ATTEMPTS}.')
    resolved = _resolve_target(
        target,
        vendor=vendor,
        project=project,
        dry_run=dry_run,
        home=home,
        storage_root=storage_root,
    )
    orig_files: dict[str, bytes] = dict(resolved['files'])
    orig_skill_bytes = orig_files['SKILL.md']
    orig_skill_text = orig_skill_bytes.decode('utf-8', errors='strict')
    orig_skill_name, orig_skill_desc = _resources._metadata(orig_skill_text, resolved['slug'])
    has_scripts_orig = any(p.startswith('scripts/') or Path(p).suffix.lower() in _bundles.SCRIPT_EXTENSIONS for p in orig_files)
    before_cls = _vendor.classify_vendor_skill(
        slug=resolved['slug'],
        name=orig_skill_name,
        description=orig_skill_desc,
        text=orig_skill_text,
        size_bytes=len(orig_skill_bytes),
        tier=resolved['tier'],
        has_scripts_dir=has_scripts_orig,
    )

    protected_paths, orig_referenced_scripts, omitted_required = _referenced_protected_paths(
        orig_files,
        resolved.get('skipped'),
    )

    # Validate explicit --drop-path arguments fail-closed before changing anything.
    norm_drop_paths: list[str] = []
    for raw_dp in (drop_paths or ()):
        parts = _bundles._validate_rel_path(str(raw_dp).strip())
        norm_dp = '/'.join(parts)
        if norm_dp == 'SKILL.md':
            raise ValueError('SKILL.md cannot be dropped via --drop-path.')
        matched = [p for p in orig_files if p == norm_dp or p.startswith(norm_dp + '/')]
        if not matched:
            raise ValueError(f'--drop-path {norm_dp!r} did not match any file in target skill bundle.')
        blocked = sorted(p for p in matched if p in protected_paths)
        if blocked:
            raise ValueError(
                f"--drop-path {norm_dp!r} intersects protected skill file(s): {', '.join(blocked)}."
            )
        norm_drop_paths.append(norm_dp)

    finding_patches: list[dict[str, Any]] = []
    files_removed: list[dict[str, Any]] = []
    derived_files: dict[str, bytes] = {}

    # Layer 1a: Drop symlinks found in raw directory source (never followed).
    for sym in resolved['symlinks']:
        files_removed.append({'path': sym, 'reason': 'symlink_entry'})
        finding_patches.append({
            'rule_id': 'symlink_entry',
            'path': sym,
            'line': None,
            'action': 'dropped_symlink',
            'detail': 'Excluded symlink/reparse entry from derived snapshot (never followed).',
            'excerpt': sym,
        })

    # Layer 1b: Drop binary executables, apply explicit --drop-path, and deterministically clean UTF-8 text files.
    for rel, data in sorted(orig_files.items()):
        if any(rel == dp or rel.startswith(dp + '/') for dp in norm_drop_paths):
            files_removed.append({'path': rel, 'reason': 'operator_drop_path'})
            finding_patches.append({
                'rule_id': 'operator_drop_path',
                'path': rel,
                'line': None,
                'action': 'dropped_file',
                'detail': 'Excluded auxiliary file requested by operator --drop-path.',
                'excerpt': rel,
            })
            continue

        ext = Path(rel).suffix.lower()
        if ext in _scanner.BINARY_EXEC_EXTENSIONS:
            files_removed.append({'path': rel, 'reason': 'binary_executable'})
            finding_patches.append({
                'rule_id': 'binary_executable',
                'path': rel,
                'line': None,
                'action': 'dropped_binary',
                'detail': f'Excluded binary/executable artifact ({ext}) from derived snapshot.',
                'excerpt': rel,
            })
            continue

        if ext in _scanner.TEXT_SCAN_EXTENSIONS or rel == 'SKILL.md':
            try:
                text = data.decode('utf-8', errors='strict')
            except UnicodeError:
                derived_files[rel] = data
                continue
            cleaned_text, file_patches = _sanitize_text_content(rel, text, is_skill_md=(rel == 'SKILL.md'))
            finding_patches.extend(file_patches)
            derived_files[rel] = cleaned_text.encode('utf-8')
        else:
            derived_files[rel] = data

    # Log omitted files from raw fallback capture (bounded for readability).
    if resolved['baseline_manifest'] is None:
        for entry in (resolved.get('skipped') or ())[:50]:
            rel = entry.get('path')
            if rel and rel not in derived_files:
                reason = entry.get('reason') or 'skipped'
                obs_size = entry.get('size_bytes')
                files_removed.append({
                    'path': rel,
                    'reason': f'{reason}:{obs_size}' if obs_size is not None else reason,
                })

    # Stage derived tree in an isolated temporary directory to run optional Layer 2 pruning,
    # mandatory exhaustive re-scan, classification check, and isolated SKL-07 procedure probe.
    with tempfile.TemporaryDirectory(prefix='tare-skl05-') as tmp_root:
        staged_dir = Path(tmp_root) / 'derived'
        staged_dir.mkdir(parents=True, exist_ok=True)
        _write_staged_tree(staged_dir, derived_files)

        # Layer 2 (opt-in --prune-docs): drop ONLY unreferenced auxiliary files still carrying findings.
        if prune_docs:
            _, _, flagged_paths, _ = _scan_tree_complete(staged_dir, derived_files)
            pruned_any = False
            for rel, rules in sorted(flagged_paths.items()):
                if rel in protected_paths or rel not in derived_files:
                    continue
                derived_files.pop(rel, None)
                files_removed.append({'path': rel, 'reason': f"prune_docs:{','.join(sorted(set(rules)))}"})
                finding_patches.append({
                    'rule_id': sorted(set(rules))[0],
                    'path': rel,
                    'line': None,
                    'action': 'pruned_auxiliary_file',
                    'detail': f"Pruned unreferenced auxiliary file carrying finding(s): {', '.join(sorted(set(rules)))}.",
                    'excerpt': rel,
                })
                pruned_any = True
            if pruned_any:
                shutil.rmtree(staged_dir)
                staged_dir.mkdir(parents=True, exist_ok=True)
                _write_staged_tree(staged_dir, derived_files)

        # Mandatory exhaustive post-sanitization static security re-scan and classification check.
        after_scan, all_high_findings, _, scan_incomplete_reasons = _scan_tree_complete(staged_dir, derived_files)
        derived_skill_bytes = derived_files['SKILL.md']
        derived_skill_text = derived_skill_bytes.decode('utf-8', errors='strict')
        derived_skill_body = _strip_yaml_frontmatter(derived_skill_text).strip()
        derived_name, derived_desc = _resources._metadata(derived_skill_text, resolved['slug'])
        has_scripts_after = any(
            p.startswith('scripts/') or Path(p).suffix.lower() in _bundles.SCRIPT_EXTENSIONS
            for p in derived_files
        )
        after_cls = _vendor.classify_vendor_skill(
            slug=resolved['slug'],
            name=derived_name,
            description=derived_desc,
            text=derived_skill_text,
            size_bytes=len(derived_skill_bytes),
            tier=resolved['tier'],
            has_scripts_dir=has_scripts_after,
        )

        # Fail-closed functional preservation & security refusal guardrails.
        decline_reasons: list[dict[str, Any]] = []
        strip_ratio = (
            max(0.0, (len(orig_skill_bytes) - len(derived_skill_bytes)) / len(orig_skill_bytes))
            if orig_skill_bytes else 0.0
        )
        if len(derived_skill_text.strip()) < MIN_REMAINING_SKILL_CHARS or len(derived_skill_body) < MIN_REMAINING_SKILL_CHARS:
            decline_reasons.append({
                'code': 'SKILL_MD_EMPTY_OR_HOLLOW',
                'message': (
                    f'Sanitized SKILL.md instructional body has only {len(derived_skill_body)} chars '
                    f'(< {MIN_REMAINING_SKILL_CHARS}); deleting workflow instructions is not valid sanitization.'
                ),
            })
        elif strip_ratio > MAX_DETERMINISTIC_STRIP_RATIO:
            decline_reasons.append({
                'code': 'SKILL_MD_EXCESSIVE_STRIP',
                'message': (
                    f'Deterministic cleanup removed {strip_ratio * 100:.1f}% of SKILL.md '
                    f'(> {MAX_DETERMINISTIC_STRIP_RATIO * 100:.0f}% ceiling); reject or replace this skill.'
                ),
            })

        if len(derived_skill_bytes) > _bundles.MAX_SKILL_DOC_BYTES:
            decline_reasons.append({
                'code': 'SKILL_MD_EXCEEDS_64KIB',
                'message': (
                    f'SKILL.md is {len(derived_skill_bytes)} B (> {_bundles.MAX_SKILL_DOC_BYTES} B managed limit); '
                    'retry with --assist to condense or trim manually.'
                ),
            })

        if after_cls['classification'] in _vendor.HIDDEN_CLASSES:
            decline_reasons.append({
                'code': 'BLOCKED_OR_CLI_INTERNAL',
                'message': (
                    f"Skill remains classified as {after_cls['classification']} ({', '.join(after_cls['reasons'])}); "
                    'reject or replace instead of sanitizing.'
                ),
            })
        elif after_cls['classification'] == 'needs_sanitization':
            decline_reasons.append({
                'code': 'UNRESOLVED_FOREIGN_HARNESS_CUE',
                'message': (
                    f"Unresolved foreign-harness or size cue(s): {', '.join(after_cls['reasons'])}; "
                    'retry with --assist or reject/replace.'
                ),
            })

        if omitted_required:
            decline_reasons.append({
                'code': 'BASELINE_OMITTED_REQUIRED_FILES',
                'message': (
                    f'Capture limits omitted required referenced file(s) or manifest(s): '
                    f'{", ".join(sorted(omitted_required))}.'
                ),
            })

        missing_ref_scripts = sorted(s for s in orig_referenced_scripts if s not in derived_files)
        if missing_ref_scripts:
            decline_reasons.append({
                'code': 'REFERENCED_SCRIPTS_LOST',
                'message': (
                    f'Required script(s) referenced by SKILL.md are missing from derived bundle: '
                    f'{", ".join(missing_ref_scripts)}.'
                ),
            })

        if all_high_findings:
            residual_rules = sorted({f"{f['rule_id']}@{f['path']}" for f in all_high_findings})
            decline_reasons.append({
                'code': 'RESIDUAL_HIGH_FINDINGS',
                'message': (
                    f"{len(all_high_findings)} HIGH security finding(s) remain after deterministic cleanup: "
                    f"{', '.join(residual_rules[:8])}. Try --prune-docs for unreferenced auxiliary files or reject/replace."
                ),
            })

        if scan_incomplete_reasons:
            decline_reasons.append({
                'code': 'SCAN_INCOMPLETE',
                'message': (
                    f'Post-sanitization security scan could not inspect every derived file cleanly: '
                    f"{'; '.join(scan_incomplete_reasons[:6])}."
                ),
            })

        # Optional SKL-07 functional contract probe when target is a managed skill with an adopted procedure spec.
        # Runs in a separate disposable directory so probe side-effects can NEVER mutate staged_dir before capture.
        probe_result: dict[str, Any] | None = None
        probe_status = 'NOT_APPLICABLE'
        if resolved.get('procedure_spec_error'):
            probe_status = 'LOAD_FAILED'
            probe_result = {'status': 'LOAD_FAILED', 'detail': resolved['procedure_spec_error']}
            decline_reasons.append({
                'code': 'FUNCTIONAL_PROBE_FAILED',
                'message': (
                    f"Adopted SKL-07 procedure spec {resolved.get('procedure_id')!r} could not be loaded/validated: "
                    f"{resolved['procedure_spec_error']}"
                ),
            })
        elif resolved['procedure_spec'] is not None:
            from . import skill_procedure as _proc
            with tempfile.TemporaryDirectory(prefix='tare-skl05-probe-') as probe_tmp:
                probe_dir = Path(probe_tmp) / 'probe'
                probe_dir.mkdir(parents=True, exist_ok=True)
                _write_staged_tree(probe_dir, derived_files)
                runner = probe_fn or _proc.probe_procedure_contract
                probe_result = runner(resolved['procedure_spec'], probe_dir)
            probe_status = str(probe_result.get('status') or 'INCOMPATIBLE')
            if probe_status != 'COMPATIBLE':
                decline_reasons.append({
                    'code': 'FUNCTIONAL_PROBE_FAILED',
                    'message': (
                        f"Adopted SKL-07 procedure probe failed on derived candidate "
                        f"({probe_result.get('failed_step') or probe_status}: {probe_result.get('detail') or ''})."
                    ),
                })

        # Optional opt-in `--assist` mode (SKL-05): bounded read-only SKILL.md prose rewrite ONLY when
        # deterministic pass hit `SKILL_MD_EXCEEDS_64KIB` or `UNRESOLVED_FOREIGN_HARNESS_CUE` with zero
        # hard-blocking non-prose failures. Never mutates helper scripts; every candidate re-runs all checks.
        mode = 'deterministic'
        assist_info: dict[str, Any] = {
            'requested': bool(assist),
            'invoked': False,
            'reason': None,
            'route': None,
            'model': None,
            'summary': None,
            'attempts': [],
        }
        if assist:
            decline_codes = {r['code'] for r in decline_reasons}
            assist_eligible = {'SKILL_MD_EXCEEDS_64KIB', 'UNRESOLVED_FOREIGN_HARNESS_CUE'}
            hard_blockers = {
                'BLOCKED_OR_CLI_INTERNAL',
                'BASELINE_OMITTED_REQUIRED_FILES',
                'REFERENCED_SCRIPTS_LOST',
                'SCAN_INCOMPLETE',
                'SKILL_MD_EMPTY_OR_HOLLOW',
                'SKILL_MD_EXCESSIVE_STRIP',
                'FUNCTIONAL_PROBE_FAILED',
            }
            non_skill_high = [f for f in all_high_findings if f.get('path') != 'SKILL.md']
            if not decline_reasons:
                assist_info['reason'] = 'deterministic_sufficient'
            elif not (decline_codes & assist_eligible) or (decline_codes & hard_blockers) or non_skill_high or all_high_findings:
                assist_info['reason'] = 'ineligible_for_assist'
            else:
                from . import skill_procedure as _proc
                if deployment_override is not None:
                    route_name, deployment = deployment_override
                else:
                    route_name, deployment = _proc.resolve_procedure_deployment(
                        route=route,
                        min_model_class='frontier',
                        role='implementer',
                    )
                model_name = (deployment.get('native_profile') or {}).get('model')
                caller = generate_fn or _default_assist_call
                assist_info['invoked'] = True
                assist_info['route'] = route_name
                assist_info['model'] = model_name

                orig_md_scripts = _skill_md_referenced_scripts(orig_skill_text, orig_files)
                orig_body_len = len(_strip_yaml_frontmatter(orig_skill_text).strip())
                min_assisted_chars = MIN_ASSISTED_SKILL_CHARS if orig_body_len >= 120 else MIN_REMAINING_SKILL_CHARS
                prior_error: str | None = None
                accepted_assist = False
                assist_decline_msg: str | None = None

                for attempt_idx in range(1, max_attempts + 1):
                    prompt = _build_assist_prompt(
                        slug=resolved['slug'],
                        name=derived_name,
                        description=derived_desc,
                        current_skill_md=derived_skill_text,
                        unresolved_codes=sorted(decline_codes & assist_eligible),
                        cls_reasons=list(after_cls.get('reasons') or ()),
                        protected_scripts=sorted(orig_md_scripts),
                        prior_error=prior_error,
                    )
                    try:
                        raw_reply = caller(
                            deployment,
                            prompt,
                            timeout_s=timeout_s,
                            system=_ASSIST_SYSTEM,
                        )
                        parsed = _proc._extract_json_object(raw_reply)
                    except Exception as exc:
                        err = f'Assist invocation or JSON parse failed: {exc}'
                        assist_info['attempts'].append({'attempt': attempt_idx, 'outcome': 'parse_error', 'detail': err[:500]})
                        prior_error = err
                        continue

                    action = parsed.get('action')
                    if action == 'decline':
                        reason_txt = str(parsed.get('reason') or '').strip()[:600]
                        if not reason_txt:
                            err = 'Decline response must include a non-empty string reason.'
                            assist_info['attempts'].append({'attempt': attempt_idx, 'outcome': 'invalid_decline', 'detail': err})
                            prior_error = err
                            continue
                        assist_info['attempts'].append({'attempt': attempt_idx, 'outcome': 'declined', 'detail': reason_txt})
                        assist_decline_msg = reason_txt
                        break

                    if action != 'rewrite' or not isinstance(parsed.get('skill_md'), str) or not parsed['skill_md'].strip():
                        err = 'Response JSON must have action="rewrite" with non-empty "skill_md", or action="decline" with "reason".'
                        assist_info['attempts'].append({'attempt': attempt_idx, 'outcome': 'invalid_envelope', 'detail': err})
                        prior_error = err
                        continue

                    cand_md = parsed['skill_md']
                    cand_summary = str(parsed.get('summary') or 'Assisted SKILL.md portability/size rewrite.').strip()[:400]
                    cand_bytes = cand_md.encode('utf-8')
                    cand_body = _strip_yaml_frontmatter(cand_md).strip()
                    cand_strip_ratio = (
                        max(0.0, (len(orig_skill_bytes) - len(cand_bytes)) / len(orig_skill_bytes))
                        if orig_skill_bytes else 0.0
                    )
                    cand_files = {**derived_files, 'SKILL.md': cand_bytes}
                    assist_dir = Path(tmp_root) / f'assist-{attempt_idx}'
                    assist_dir.mkdir(parents=True, exist_ok=True)
                    _write_staged_tree(assist_dir, cand_files)

                    cand_scan, cand_high, _, cand_incomplete = _scan_tree_complete(assist_dir, cand_files)
                    cand_name, cand_desc = _resources._metadata(cand_md, resolved['slug'])
                    cand_cls = _vendor.classify_vendor_skill(
                        slug=resolved['slug'],
                        name=cand_name,
                        description=cand_desc,
                        text=cand_md,
                        size_bytes=len(cand_bytes),
                        tier=resolved['tier'],
                        has_scripts_dir=has_scripts_after,
                    )
                    cand_md_scripts = _skill_md_referenced_scripts(cand_md, cand_files)

                    errs: list[str] = []
                    if len(cand_bytes) > _bundles.MAX_SKILL_DOC_BYTES:
                        errs.append(f'Rewritten SKILL.md still exceeds {_bundles.MAX_SKILL_DOC_BYTES} B ({len(cand_bytes)} B).')
                    if len(cand_body) < min_assisted_chars:
                        errs.append(f'Rewritten SKILL.md instructional body is hollow ({len(cand_body)} chars < {min_assisted_chars}).')
                    if len(orig_skill_bytes) <= _bundles.MAX_SKILL_DOC_BYTES and cand_strip_ratio > MAX_ASSISTED_STRIP_RATIO:
                        errs.append(
                            f'Rewritten SKILL.md stripped {cand_strip_ratio * 100:.1f}% '
                            f'(> {MAX_ASSISTED_STRIP_RATIO * 100:.0f}% ceiling for non-oversized skills).'
                        )
                    missing_in_cand = sorted(orig_md_scripts - cand_md_scripts)
                    if missing_in_cand:
                        errs.append(f'Rewritten SKILL.md dropped reference(s) to required script(s): {", ".join(missing_in_cand)}.')
                    if cand_high:
                        rules = sorted({f"{f['rule_id']}@{f['path']}" for f in cand_high})
                        errs.append(f'Rewritten candidate introduced/kept HIGH finding(s): {", ".join(rules[:6])}.')
                    if cand_incomplete:
                        errs.append(f'Post-assist scan incomplete: {"; ".join(cand_incomplete[:4])}.')
                    if cand_cls['classification'] in _vendor.HIDDEN_CLASSES or cand_cls['classification'] == 'needs_sanitization':
                        errs.append(
                            f"Rewritten SKILL.md remains {cand_cls['classification']} ({', '.join(cand_cls['reasons'])})."
                        )

                    cand_probe_result = probe_result
                    cand_probe_status = probe_status
                    if not errs and resolved['procedure_spec'] is not None:
                        with tempfile.TemporaryDirectory(prefix='tare-skl05-probe-') as probe_tmp:
                            probe_dir = Path(probe_tmp) / 'probe'
                            probe_dir.mkdir(parents=True, exist_ok=True)
                            _write_staged_tree(probe_dir, cand_files)
                            runner = probe_fn or _proc.probe_procedure_contract
                            cand_probe_result = runner(resolved['procedure_spec'], probe_dir)
                        cand_probe_status = str(cand_probe_result.get('status') or 'INCOMPATIBLE')
                        if cand_probe_status != 'COMPATIBLE':
                            errs.append(
                                f"Adopted SKL-07 procedure probe failed ({cand_probe_result.get('failed_step') or cand_probe_status})."
                            )

                    if not errs:
                        derived_files['SKILL.md'] = cand_bytes
                        derived_skill_bytes = cand_bytes
                        derived_skill_text = cand_md
                        after_scan = cand_scan
                        all_high_findings = cand_high
                        after_cls = cand_cls
                        strip_ratio = cand_strip_ratio
                        probe_result = cand_probe_result
                        probe_status = cand_probe_status
                        decline_reasons = []
                        mode = 'assisted'
                        assist_info['summary'] = cand_summary
                        assist_info['reason'] = 'accepted'
                        assist_info['attempts'].append({
                            'attempt': attempt_idx,
                            'outcome': 'accepted',
                            'summary': cand_summary,
                            'skill_md_bytes': len(cand_bytes),
                        })
                        finding_patches.append({
                            'rule_id': 'assisted_rewrite',
                            'path': 'SKILL.md',
                            'line': None,
                            'action': 'assisted_prose_rewrite',
                            'detail': cand_summary,
                            'excerpt': f'route={route_name} model={model_name or "default"}',
                        })
                        accepted_assist = True
                        break

                    err_msg = ' '.join(errs)
                    assist_info['attempts'].append({'attempt': attempt_idx, 'outcome': 'rejected', 'detail': err_msg[:500]})
                    prior_error = err_msg

                if not accepted_assist:
                    if assist_decline_msg:
                        assist_info['reason'] = 'model_declined'
                        decline_reasons.append({
                            'code': 'ASSIST_DECLINED',
                            'message': f'Assisted sanitizer declined: {assist_decline_msg}',
                        })
                    else:
                        assist_info['reason'] = 'verification_failed'
                        decline_reasons.append({
                            'code': 'ASSIST_VERIFICATION_FAILED',
                            'message': (
                                f'Assisted sanitizer failed post-rewrite verification after {len(assist_info["attempts"])} attempt(s): '
                                f'{(prior_error or "unknown error")[:400]}'
                            ),
                        })

        # Build capability diff & unified SKILL.md diff.
        orig_scripts = sorted(p for p in orig_files if Path(p).suffix.lower() in _bundles.SCRIPT_EXTENSIONS)
        after_scripts = sorted(p for p in derived_files if Path(p).suffix.lower() in _bundles.SCRIPT_EXTENSIONS)
        orig_bindings = _external_binding_names(orig_files)
        after_bindings = _external_binding_names(derived_files)
        skill_md_diff, diff_truncated = _bounded_diff(
            orig_skill_text,
            derived_skill_text,
            old_label=f"original/{resolved['base_bundle_id']}/SKILL.md",
            new_label=f"derived/{out_bundle or _default_derived_bundle_id(resolved['base_bundle_id'])}/SKILL.md",
        )

        orig_manifest = resolved['baseline_manifest']
        original_ref: dict[str, Any] = {
            'target_kind': resolved['target_kind'],
            'bundle_id': orig_manifest['bundle_id'] if orig_manifest else None,
            'snapshot_id': orig_manifest['snapshot_id'] if orig_manifest else None,
            'bundle_sha256': orig_manifest['bundle_sha256'] if orig_manifest else None,
            'skill_md_sha256': hashlib.sha256(orig_skill_bytes).hexdigest(),
            'origin_path': resolved['origin_path'],
            'baseline_captured': (orig_manifest is not None) and (not dry_run or resolved['target_kind'] in ('snapshot', 'managed')),
            'baseline_capture_error': resolved['baseline_capture_error'],
        }

        capability_diff = {
            'files_before': len(orig_files) + len(resolved['symlinks']),
            'files_after': len(derived_files),
            'files_removed': files_removed,
            'scripts_before': orig_scripts,
            'scripts_after': after_scripts,
            'scripts_removed': sorted(set(orig_scripts) - set(after_scripts)),
            'external_bindings_before': orig_bindings,
            'external_bindings_after': after_bindings,
            'external_bindings_removed': sorted(set(orig_bindings) - set(after_bindings)),
            'skill_md_bytes_before': len(orig_skill_bytes),
            'skill_md_bytes_after': len(derived_skill_bytes),
            'skill_md_strip_ratio': round(strip_ratio, 4),
            'risk_before': resolved['before_scan']['summary']['risk'],
            'risk_after': after_scan['summary']['risk'],
            'classification_before': before_cls['classification'],
            'classification_after': after_cls['classification'],
        }

        report: dict[str, Any] = {
            'schema': REPORT_SCHEMA,
            'authority_granted': False,
            'effects_authorized': False,
            'inert_only': True,
            'mode': mode,
            'options': {
                'prune_docs': bool(prune_docs),
                'drop_paths': norm_drop_paths,
                'dry_run': bool(dry_run),
                'assist': bool(assist),
            },
            'assist': assist_info,
            'created_at': _now_iso(),
            'status': 'DECLINED' if decline_reasons else ('DRY_RUN_READY' if dry_run else 'CANDIDATE_READY'),
            'original': original_ref,
            'derived_snapshot': None,
            'before_scan': resolved['before_scan'],
            'after_scan': after_scan,
            'before_classification': before_cls,
            'after_classification': after_cls,
            'finding_patches': finding_patches,
            'capability_diff': capability_diff,
            'skill_md_diff': skill_md_diff,
            'skill_md_diff_truncated': diff_truncated,
            'functional_probe': {
                'status': probe_status,
                'detail': (probe_result.get('detail') if isinstance(probe_result, dict) else None),
                'steps_passed': (probe_result.get('steps_passed') if isinstance(probe_result, dict) else None),
                'steps_total': (probe_result.get('steps_total') if isinstance(probe_result, dict) else None),
            },
            'decline_reasons': decline_reasons,
            'report_path': None,
        }

        if decline_reasons:
            if not dry_run:
                sdir = _bundles._ensure_confined_dir(_sanitizations_dir(storage_root))
                rid = _canonical_sha256({'original': original_ref, 'decline_reasons': decline_reasons, 'options': report['options']})[:16]
                rpath = sdir / f'declined-{resolved["base_bundle_id"]}-{rid}.json'
                report['report_path'] = str(rpath)
                rpath.write_text(json.dumps(report, indent=2, ensure_ascii=False) + '\n', encoding='utf-8', newline='\n')
            return report

        derived_bundle_name = _bundles.normalize_bundle_id(out_bundle) if out_bundle else _default_derived_bundle_id(resolved['base_bundle_id'])
        derived_from_lineage: dict[str, Any] = {
            'bundle_id': original_ref['bundle_id'],
            'snapshot_id': original_ref['snapshot_id'],
            'bundle_sha256': original_ref['bundle_sha256'],
            'skill_md_sha256': original_ref['skill_md_sha256'],
            'origin_path': original_ref['origin_path'],
            'mode': mode,
            'options': {
                'prune_docs': bool(prune_docs),
                'drop_paths': norm_drop_paths,
                'assist': bool(mode == 'assisted'),
            },
        }
        if mode == 'assisted':
            derived_from_lineage['assist_route'] = assist_info['route']
            derived_from_lineage['assist_model'] = assist_info['model']
        # Write a fresh post-probe capture tree from in-memory verified derived_files before digest/capture.
        capture_dir = Path(tmp_root) / 'capture'
        capture_dir.mkdir(parents=True, exist_ok=True)
        _write_staged_tree(capture_dir, derived_files)
        # Preview derived snapshot digest with provenance lineage bound before capturing so sanitize-report.json is self-verifying.
        preview_manifest, _ = _bundles._scan_bundle(
            capture_dir,
            name=derived_bundle_name,
            provenance={'derived_from': derived_from_lineage},
        )
        derived_meta = {
            'bundle_id': preview_manifest['bundle_id'],
            'snapshot_id': preview_manifest['snapshot_id'],
            'bundle_sha256': preview_manifest['bundle_sha256'],
            'skill_md_sha256': preview_manifest['source']['skill_md_sha256'],
            'file_count': preview_manifest['summary']['file_count'],
            'total_bytes': preview_manifest['summary']['total_bytes'],
        }
        report['derived_snapshot'] = derived_meta

        if dry_run:
            return report

        report_bytes = (json.dumps(report, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        report_sha = hashlib.sha256(report_bytes).hexdigest()
        provenance = {
            'derived_from': {
                **derived_from_lineage,
                'report_sha256': report_sha,
            },
        }
        captured = _bundles.capture_bundle(
            capture_dir,
            name=derived_bundle_name,
            source_overrides={
                'kind': 'sanitized_derived',
                'origin_path': original_ref['origin_path'] or f"snapshot:{original_ref['bundle_id']}@{original_ref['snapshot_id']}",
            },
            provenance=provenance,
            extra_metadata_files={'sanitize-report.json': report_bytes},
            storage_root=storage_root,
        )
        # Re-read exact snapshot_id/dir (handles rare 64-bit collision fallback or already_captured idempotency).
        report['derived_snapshot'] = {
            'bundle_id': captured['bundle_id'],
            'snapshot_id': captured['snapshot_id'],
            'bundle_sha256': captured['bundle_sha256'],
            'skill_md_sha256': captured['source']['skill_md_sha256'],
            'file_count': captured['summary']['file_count'],
            'total_bytes': captured['summary']['total_bytes'],
            'snapshot_dir': captured['snapshot_dir'],
            'already_captured': bool(captured.get('already_captured')),
        }
        report['report_path'] = str(Path(captured['snapshot_dir']) / 'sanitize-report.json')
        return report


def load_sanitization_report(
    bundle_id: str,
    snapshot_ref: str = 'latest',
    *,
    storage_root=None,
) -> dict[str, Any]:
    """Load and verify the sanitize-report.json stored beside a derived snapshot manifest."""
    manifest = _bundles.load_snapshot(bundle_id, snapshot_ref, storage_root=storage_root, verify=True)
    snap_dir = Path(manifest['snapshot_dir'])
    report_path = snap_dir / 'sanitize-report.json'
    if not report_path.is_file() or _bundles._is_link_or_reparse(report_path):
        raise ValueError(
            f"Snapshot {manifest['bundle_id']}@{manifest['snapshot_id']} has no sanitize-report.json "
            '(not a sanitized derived snapshot).'
        )
    raw, _ = _bundles._read_pinned_bytes(report_path, 2 * 1024 * 1024)
    if raw is None:
        raise ValueError('Stored sanitize-report.json exceeds 2 MiB size limit.')
    try:
        report = json.loads(raw.decode('utf-8'))
    except (UnicodeError, ValueError) as exc:
        raise ValueError(f'Corrupted sanitize-report.json: {exc}') from exc
    if not isinstance(report, dict) or report.get('schema') != REPORT_SCHEMA:
        raise ValueError('Unsupported sanitize-report.json schema.')
    derived = report.get('derived_snapshot') or {}
    if derived.get('bundle_sha256') != manifest['bundle_sha256']:
        raise ValueError('sanitize-report.json bundle_sha256 does not match verified snapshot manifest.')
    derived_from = (manifest.get('provenance') or {}).get('derived_from') or {}
    expected_report_sha = derived_from.get('report_sha256')
    if not expected_report_sha or hashlib.sha256(raw).hexdigest() != expected_report_sha:
        raise ValueError('sanitize-report.json SHA-256 does not match manifest provenance.derived_from.')
    return {**report, 'report_path': str(report_path)}


def format_sanitization_report(report: dict[str, Any]) -> str:
    """Render a concise, reviewable human report for CLI and `/skills` inspection."""
    orig = report['original']
    cap = report['capability_diff']
    orig_ref = (
        f"{orig['bundle_id']}@{orig['snapshot_id'][:12]}"
        if orig.get('bundle_id') and orig.get('snapshot_id')
        else (orig.get('origin_path') or 'unknown')
    )
    lines = [
        f"Skill Sanitization ({report['mode']}) — Status: {report['status']}",
        f"Authority granted: no · Effects authorized: no · Inert candidate only",
        f"Original: {orig_ref} (SKILL.md sha256={orig['skill_md_sha256'][:12]})",
    ]
    ds = report.get('derived_snapshot')
    if isinstance(ds, dict):
        lines.append(
            f"Derived:  {ds['bundle_id']}@{ds['snapshot_id'][:12]} "
            f"(bundle_sha256={ds['bundle_sha256'][:12]}, {ds['file_count']} files, {ds['total_bytes']} B)"
        )
    lines.append(
        f"Risk: {cap['risk_before']} → {cap['risk_after']}  |  "
        f"Class: {cap['classification_before']} → {cap['classification_after']}"
    )
    lines.append(
        f"SKILL.md bytes: {cap['skill_md_bytes_before']} → {cap['skill_md_bytes_after']} "
        f"(stripped {cap['skill_md_strip_ratio'] * 100:.1f}%)  |  "
        f"Files: {cap['files_before']} → {cap['files_after']} ({len(cap['files_removed'])} removed)"
    )
    fp = report.get('functional_probe') or {}
    if fp.get('status') and fp['status'] != 'NOT_APPLICABLE':
        lines.append(f"Functional probe (SKL-07): {fp['status']} ({fp.get('steps_passed')}/{fp.get('steps_total')}) — {fp.get('detail') or ''}")
    ast = report.get('assist') or {}
    if ast.get('invoked'):
        lines.append(
            f"Assist: route={ast.get('route') or 'auto'} model={ast.get('model') or 'default'} "
            f"({len(ast.get('attempts') or ())} attempt(s), outcome={ast.get('reason') or 'unknown'})"
        )

    if report.get('decline_reasons'):
        lines.append('')
        lines.append('Declined (fail-closed — no adoptable candidate created):')
        for r in report['decline_reasons']:
            lines.append(f"  ! [{r['code']}] {r['message']}")

    patches = report.get('finding_patches') or []
    lines.append('')
    if patches:
        lines.append(f'Finding -> Patch ({len(patches)}):')
        for p in patches[:30]:
            loc = f"{p['path']}:{p['line']}" if p.get('line') else p['path']
            lines.append(f"  - [{p['rule_id']}] {p['action']} @ {loc}: {p['detail']}")
        if len(patches) > 30:
            lines.append(f'  ... ({len(patches) - 30} more patches)')
    else:
        lines.append('Finding -> Patch: none (no deterministic modifications required).')

    if cap['files_removed']:
        lines.append('')
        lines.append(f"Files removed ({len(cap['files_removed'])}):")
        for rm in cap['files_removed'][:20]:
            lines.append(f"  - {rm['path']} ({rm['reason']})")

    if report.get('skill_md_diff'):
        lines.append('')
        lines.append('--- SKILL.md diff ---')
        lines.append(report['skill_md_diff'])

    if report['status'] == 'CANDIDATE_READY' and isinstance(ds, dict):
        lines.append('')
        lines.append(
            f"Next step (explicit operator adoption): tare skills adopt {ds['bundle_id']} {ds['snapshot_id']}"
        )
    return '\n'.join(lines)
