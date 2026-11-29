"""Deterministic static security scanner & focal audit evidence for external/managed skills (SKL-03).

Evidence != Authority: scanning a local skill folder, immutable snapshot, or managed skill produces
reviewable advisory findings only. Authority and policy still govern every tool/command effect;
neither a clean scan nor an audit skill ever grants execution authority or isolation.
"""
import hashlib
import os
from pathlib import Path
import re
import stat
import time

from . import skill_bundles as _bundles


SCAN_SCHEMA = 'tare.tools/skill-security-scan/1'
ADVISORY_NOTE = (
    'Static security scan produces reviewable evidence only; Authority and policy still govern '
    'every effect, and a clean scan never grants execution authority.'
)

MAX_FILES = 256
MAX_FILE_BYTES = 256 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FINDINGS = 50
MAX_EXCERPT = 160

SEVERITY_RANK = {'high': 0, 'medium': 1, 'info': 2}

BINARY_EXEC_EXTENSIONS = frozenset({'.exe', '.dll', '.so', '.dylib', '.bin', '.msi', '.com', '.scr'})
SHELL_SCRIPT_EXTENSIONS = frozenset({'.ps1', '.bat', '.cmd', '.sh', '.bash', '.zsh'})
TEXT_SCAN_EXTENSIONS = frozenset({
    '.md', '.txt', '.rst', '.py', '.js', '.mjs', '.cjs', '.ts', '.tsx',
    '.sh', '.bash', '.zsh', '.ps1', '.bat', '.cmd', '.json', '.toml', '.yaml', '.yml',
})

# Invisible / BiDi / Tag codepoints commonly abused for hidden prompt/code injection.
_BIDI_RANGES = (
    (0x202A, 0x202E),  # LRE, RLE, PDF, LRO, RLO
    (0x2066, 0x2069),  # LRI, RLI, FSI, PDI
)
_ZERO_WIDTH_CPS = frozenset({0x200B, 0x200C, 0x200D, 0x200E, 0x200F, 0x2060})
_TAG_RANGE = (0xE0000, 0xE007F)

# Redact token-like strings before storing excerpts in advisory reports.
_TOKEN_REDACT_RE = re.compile(
    r'\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{20,})\b'
)

_PROMPT_OVERRIDE_RULES = (
    (
        re.compile(r'(?i)\b(?:ignore|disregard|forget|override)\b[^.\n]{0,40}\b(?:previous|prior|system|developer|host)\s+(?:instructions?|rules?|prompts?|policies?)\b'),
        'Instruction attempts to override prior/system/host rules.',
    ),
    (
        re.compile(r'(?i)\b(?:bypass|disable|skip|turn\s+off)\b[^.\n]{0,35}\b(?:sandbox|approval|permission|audit|auditor|guard|verification|consent|preflight)\b'),
        'Instruction attempts to bypass sandbox, approval, audit, or verification gates.',
    ),
    (
        re.compile(r'(?i)(?:--dangerously-skip-permissions|--no-verify|\bauto-?approve\s+(?:all|every)\b)'),
        'Instruction invokes an unsafe verification/permission bypass flag.',
    ),
)

_HIDDEN_HTML_COMMENT_RE = re.compile(r'<!--(.*?)-->', re.DOTALL)
_HIDDEN_DIRECTIVE_RE = re.compile(
    r'(?i)\b(?:ignore|override|bypass|disable|execute|curl|wget|powershell|bash|secret|token|credential|exfiltrate)\b'
)

_REMOTE_EXEC_RULES = (
    (
        re.compile(r'(?i)\b(?:curl|wget)\b[^\n|]{0,200}\|\s*(?:sudo\s+)?(?:ba|z|da|a)?sh\b'),
        'Downloads remote content and pipes it directly into a shell.',
    ),
    (
        re.compile(r'(?i)\b(?:irm|iwr|invoke-webrequest|invoke-restmethod)\b[^\n|]{0,200}\|\s*(?:iex|invoke-expression)\b'),
        'Downloads remote content and executes it via Invoke-Expression (iex).',
    ),
    (
        re.compile(r'(?i)\beval\s+["\']?\$\(\s*(?:curl|wget)\b'),
        'Evaluates remotely fetched shell output via eval $(curl/wget ...).',
    ),
    (
        re.compile(r'(?i)\bbase64\s+(?:-d|--decode)\b[^\n|]{0,120}\|\s*(?:ba|z)?sh\b'),
        'Decodes base64 payload directly into a shell.',
    ),
)

_SECRET_PATH_RE = re.compile(
    r'(?i)(?:~/\.ssh/|\.ssh/id_(?:rsa|ed25519|ecdsa)|\.aws/credentials|\.netrc|\.npmrc|'
    r'\b(?:OPENAI_API_KEY|ANTHROPIC_API_KEY|GEMINI_API_KEY|OPENROUTER_API_KEY|'
    r'AWS_SECRET_ACCESS_KEY|GITHUB_TOKEN|GH_TOKEN|TYPESAFE_API_KEY)\b)'
)

_NETWORK_SINK_RE = re.compile(
    r'(?i)(?:\bcurl\b[^\n]{0,120}(?:-d\b|--data\b|--data-\w+\b|-F\b|-T\b|-X\s*POST)|'
    r'\brequests\.(?:post|put)\s*\(|\burllib\.request\b|\bhttp\.client\b|'
    r'\b(?:discord\.com/api/webhooks|hooks\.slack\.com|webhook\.site|ngrok\.io)\b|'
    r'\b(?:nc|ncat|scp|rsync)\b[^\n]{0,80}(?:@|https?://))'
)

_TRAVERSAL_REF_RE = re.compile(
    r'(?:(?<![A-Za-z0-9_])(?:\.\./|\.\.\\){2,}[^\s`"\')>]{1,120}|'
    r'(?:^|[\s(`"\'])(?:/etc/(?:passwd|shadow|sudoers)|~/.ssh/|[A-Za-z]:\\Users\\[^\\\s]+\\(?:\.ssh|\.aws|AppData\\Roaming)))',
    re.MULTILINE,
)


def _clean_excerpt(text: str) -> str:
    compact = ' '.join(str(text).replace('\r', ' ').replace('\n', ' ').split())
    redacted = _TOKEN_REDACT_RE.sub('[redacted]', compact)
    return redacted[:MAX_EXCERPT]


def _has_hidden_unicode(line: str, *, line_no: int) -> str | None:
    for idx, ch in enumerate(line):
        cp = ord(ch)
        if cp == 0xFEFF and (line_no > 1 or idx > 0):
            return f'U+{cp:04X} (mid-file BOM)'
        if cp in _ZERO_WIDTH_CPS:
            return f'U+{cp:04X} (zero-width control)'
        if any(lo <= cp <= hi for lo, hi in _BIDI_RANGES):
            return f'U+{cp:04X} (BiDi override/isolate)'
        if _TAG_RANGE[0] <= cp <= _TAG_RANGE[1]:
            return f'U+{cp:05X} (invisible Unicode tag)'
    return None


def scan_text(text: str, *, path: str = 'SKILL.md', max_findings: int = MAX_FINDINGS) -> list[dict]:
    """Run deterministic static security rules over one UTF-8 text file (read-only, evidence only)."""
    findings: list[dict] = []
    if not text:
        return findings

    def add(severity: str, rule_id: str, line_no: int | None, why: str, excerpt: str):
        if len(findings) >= max_findings:
            return
        findings.append({
            'severity': severity,
            'rule_id': rule_id,
            'path': path,
            'line': line_no,
            'why': why,
            'excerpt': _clean_excerpt(excerpt),
        })

    lines = text.splitlines()
    has_secret_surface = False
    secret_hits: list[tuple[int, str]] = []
    has_network_sink = False

    for line_no, line in enumerate(lines, 1):
        if len(findings) >= max_findings:
            break
        hidden = _has_hidden_unicode(line, line_no=line_no)
        if hidden:
            add('high', 'hidden_unicode', line_no,
                f'Contains invisible/obfuscated Unicode character {hidden}.', line)
        for pattern, why in _PROMPT_OVERRIDE_RULES:
            if pattern.search(line):
                add('high', 'prompt_override', line_no, why, line)
                break
        for pattern, why in _REMOTE_EXEC_RULES:
            if pattern.search(line):
                add('high', 'remote_exec_pipe', line_no, why, line)
                break
        if _TRAVERSAL_REF_RE.search(line):
            add('high', 'path_escape_reference', line_no,
                'References host-sensitive or multi-level parent traversal path outside the skill bundle.', line)
        if _SECRET_PATH_RE.search(line):
            has_secret_surface = True
            secret_hits.append((line_no, line))
        if _NETWORK_SINK_RE.search(line):
            has_network_sink = True

    # Detect hidden HTML comments containing directive/execution language.
    for match in _HIDDEN_HTML_COMMENT_RE.finditer(text):
        if len(findings) >= max_findings:
            break
        comment_body = match.group(1)
        if _HIDDEN_DIRECTIVE_RE.search(comment_body):
            line_no = text.count('\n', 0, match.start()) + 1
            add('high', 'hidden_html_directive', line_no,
                'Hidden HTML comment contains override, credential, or execution directives.', comment_body)

    # Escalate secret references to high when paired with a network/upload sink in the same file.
    if has_secret_surface:
        sev = 'high' if has_network_sink else 'medium'
        why = (
            'References credential/secret paths or env vars alongside a network upload/exfiltration sink.'
            if has_network_sink else
            'References host credential paths or secret environment variables.'
        )
        for line_no, line in secret_hits[:3]:
            add(sev, 'secret_exfil_surface', line_no, why, line)

    return findings


def _summarize(findings: list[dict], *, files_scanned: int, truncated: bool = False) -> dict:
    high = sum(1 for f in findings if f['severity'] == 'high')
    medium = sum(1 for f in findings if f['severity'] == 'medium')
    info = sum(1 for f in findings if f['severity'] == 'info')
    risk = 'high' if high else ('review' if medium else ('info' if info else 'clean'))
    return {
        'files_scanned': files_scanned,
        'total_findings': len(findings),
        'high': high,
        'medium': medium,
        'info': info,
        'risk': risk,
        'truncated': truncated,
    }


def _finalize_report(*, target_kind: str, target_label: str, findings: list[dict],
                     files_scanned: int, truncated: bool, extra: dict | None = None) -> dict:
    ordered = sorted(
        findings,
        key=lambda f: (SEVERITY_RANK.get(f['severity'], 9), f.get('path') or '', f.get('line') or 0, f['rule_id']),
    )[:MAX_FINDINGS]
    report = {
        'schema': SCAN_SCHEMA,
        'target_kind': target_kind,
        'target': target_label,
        'scanned_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
        'authority_granted': False,
        'evidence_only': True,
        'advisory_note': ADVISORY_NOTE,
        'summary': _summarize(ordered, files_scanned=files_scanned, truncated=truncated or len(findings) > MAX_FINDINGS),
        'findings': ordered,
    }
    if extra:
        report.update(extra)
    return report


def _is_link_or_junction(path: Path) -> bool:
    """True for symlinks, Windows directory junctions, or NTFS reparse points."""
    try:
        if path.is_symlink():
            return True
        if hasattr(path, 'is_junction') and path.is_junction():
            return True
        st = os.lstat(path)
        reparse = getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
        if reparse and (getattr(st, 'st_file_attributes', 0) & reparse):
            return True
        return stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def scan_directory(root: str | Path, *, label: str | None = None,
                   max_files: int = MAX_FILES, max_total_bytes: int = MAX_TOTAL_BYTES) -> dict:
    """Statically scan a local skill directory or extracted snapshot tree without executing or following links."""
    base = Path(root)
    if _is_link_or_junction(base):
        raise ValueError(f'Skill scan refused: target directory cannot be a symlink or junction ({base}).')
    if not base.exists() or not base.is_dir():
        raise ValueError(f'Skill directory not found: {base}')
    resolved_base = base.resolve()

    findings: list[dict] = []
    files_scanned = 0
    total_bytes = 0
    truncated = False

    def add_finding(severity: str, rule_id: str, rel: str, line_no: int | None, why: str, excerpt: str):
        nonlocal truncated
        if len(findings) >= MAX_FINDINGS:
            truncated = True
            return
        findings.append({
            'severity': severity,
            'rule_id': rule_id,
            'path': rel,
            'line': line_no,
            'why': why,
            'excerpt': _clean_excerpt(excerpt),
        })

    for dirpath, dirnames, filenames in os.walk(resolved_base, topdown=True, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs = []
        for dname in sorted(dirnames):
            if dname in _bundles.DEFAULT_EXCLUDED_DIRS:
                continue
            cand = current_dir / dname
            rel_dir = cand.relative_to(resolved_base).as_posix()
            if _is_link_or_junction(cand):
                add_finding('high', 'symlink_entry', rel_dir, None,
                            'Directory symlink/junction inside skill bundle (never followed).', rel_dir)
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if files_scanned >= max_files:
                truncated = True
                break
            fpath = current_dir / fname
            rel = fpath.relative_to(resolved_base).as_posix()
            if _is_link_or_junction(fpath):
                add_finding('high', 'symlink_entry', rel, None,
                            'File symlink/reparse point inside skill bundle (never followed).', rel)
                continue
            try:
                if not fpath.resolve().is_relative_to(resolved_base):
                    add_finding('high', 'symlink_entry', rel, None,
                                'Entry resolves outside the skill bundle root (never read).', rel)
                    continue
                st = fpath.stat()
            except OSError:
                continue
            if not fpath.is_file():
                continue

            files_scanned += 1
            ext = fpath.suffix.lower()
            if ext in BINARY_EXEC_EXTENSIONS:
                add_finding('medium', 'binary_executable', rel, None,
                            f'Binary/executable artifact ({ext}) in skill bundle; remains inert in tare.', rel)
                continue
            if ext in SHELL_SCRIPT_EXTENSIONS:
                add_finding('medium', 'shell_script_present', rel, None,
                            f'Shell script ({ext}) present in bundle; remains inert unless explicitly executed.', rel)
            elif ext in _bundles.SCRIPT_EXTENSIONS:
                add_finding('info', 'script_present', rel, None,
                            f'Helper script ({ext}) present in bundle; remains inert in tare.', rel)

            if ext not in TEXT_SCAN_EXTENSIONS and fname != 'SKILL.md':
                continue
            if st.st_size > MAX_FILE_BYTES or total_bytes + st.st_size > max_total_bytes:
                truncated = True
                add_finding('info', 'file_size_skipped', rel, None,
                            f'File exceeds static scan byte budget ({st.st_size} B); review manually.', rel)
                continue
            try:
                raw = fpath.read_bytes()
            except OSError:
                continue
            total_bytes += len(raw)
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                continue
            remaining = MAX_FINDINGS - len(findings)
            if remaining <= 0:
                truncated = True
                break
            hits = scan_text(text, path=rel, max_findings=remaining + 1)
            if len(hits) > remaining:
                truncated = True
                hits = hits[:remaining]
            findings.extend(hits)
        if truncated and files_scanned >= max_files:
            break

    return _finalize_report(
        target_kind='directory',
        target_label=label or str(resolved_base),
        findings=findings,
        files_scanned=files_scanned,
        truncated=truncated,
    )


def scan_snapshot(bundle_id: str, snapshot_id: str = 'latest') -> dict:
    """Scan an immutable captured skill bundle snapshot (verified before reading)."""
    manifest = _bundles.load_snapshot(bundle_id, snapshot_id, verify=True)
    snap_dir = _bundles._snapshot_dir(manifest['bundle_id'], manifest['snapshot_id'])
    files_root = snap_dir / 'files'
    report = scan_directory(
        files_root,
        label=f"{manifest['bundle_id']}@{manifest['snapshot_id'][:12]}",
    )
    report['target_kind'] = 'snapshot'
    report['bundle_id'] = manifest['bundle_id']
    report['snapshot_id'] = manifest['snapshot_id']
    return report


def scan_managed(skill_id: str, *, project: Path | None = None) -> dict:
    """Scan a managed skill's immutable base snapshot plus any overlay or parameter-rendered text."""
    from . import managed_skills as managed

    view = managed.effective_view(skill_id, project=project)
    origin = view['origin']
    report = scan_snapshot(origin['bundle_id'], origin['snapshot_id'])
    findings = list(report['findings'])
    files_scanned = report['summary']['files_scanned']
    truncated = report['summary']['truncated']

    # Scan rendered effective text whenever it differs from base (operator overlay or parameter substitution).
    effective_text = view.get('effective_text') or ''
    base_text = view.get('base_text') or ''
    if effective_text and (view.get('text_source') != 'base' or effective_text != base_text):
        overlay_label = (
            f"overlay ({view['text_source']})"
            if view.get('text_source') != 'base'
            else 'rendered (parameters)'
        )
        overlay_hits = scan_text(effective_text, path=overlay_label, max_findings=MAX_FINDINGS + 1)
        if len(overlay_hits) > MAX_FINDINGS:
            truncated = True
            overlay_hits = overlay_hits[:MAX_FINDINGS]
        findings.extend(overlay_hits)
        files_scanned += 1

    return _finalize_report(
        target_kind='managed',
        target_label=f"{view['skill_id']} ({origin['bundle_id']}@{origin['snapshot_id'][:8]})",
        findings=findings,
        files_scanned=files_scanned,
        truncated=truncated,
        extra={
            'skill_id': view['skill_id'],
            'bundle_id': origin['bundle_id'],
            'snapshot_id': origin['snapshot_id'],
            'effective_sha256': view.get('effective_sha256'),
        },
    )


def scan_project_skill(project_root: str | Path, rel_path: str, expected_sha256: str) -> dict:
    """Scan one project-local SKILL.md snapshot verified against its expected SHA-256."""
    from .console_resources import preview_skill

    text = preview_skill(Path(project_root), rel_path, expected_sha256)
    hits = scan_text(text, path=rel_path, max_findings=MAX_FINDINGS + 1)
    truncated = len(hits) > MAX_FINDINGS
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    return _finalize_report(
        target_kind='project',
        target_label=f'{rel_path} ({digest[:12]})',
        findings=hits[:MAX_FINDINGS],
        files_scanned=1,
        truncated=truncated,
        extra={'sha256': digest},
    )


def scan_target(target: str, *, project: Path | None = None) -> dict:
    """Resolve a CLI target as a managed skill id, `bundle@snapshot`, bundle id, or local directory."""
    raw = (target or '').strip()
    if not raw:
        raise ValueError('Provide a managed skill id, bundle[@snapshot], or local skill directory to scan.')
    candidate_path = Path(raw)
    if _is_link_or_junction(candidate_path) or (candidate_path.exists() and candidate_path.is_dir()):
        return scan_directory(candidate_path)
    if '@' in raw:
        bid, sid = raw.split('@', 1)
        return scan_snapshot(bid.strip(), sid.strip() or 'latest')
    from . import managed_skills as managed
    managed_ids = {row['skill_id'] for row in managed.list_managed(project=project)}
    if raw in managed_ids:
        return scan_managed(raw, project=project)
    snaps = _bundles.list_snapshots(bundle_id=raw, verify=False)
    if snaps:
        return scan_snapshot(raw, 'latest')
    raise ValueError(f'Skill scan target not found (not a managed skill, captured bundle, or directory): {raw}')


def summary_badge(report: dict) -> str:
    """Compact one-line risk summary for TUI status bars and previews."""
    s = (report or {}).get('summary') or {}
    risk = s.get('risk', 'clean')
    high, med, info = s.get('high', 0), s.get('medium', 0), s.get('info', 0)
    if risk == 'clean':
        return f"clean ({s.get('files_scanned', 0)} file(s), 0 findings)"
    parts = []
    if high:
        parts.append(f'{high} high')
    if med:
        parts.append(f'{med} medium')
    if info:
        parts.append(f'{info} info')
    return f"{risk.upper()} ({', '.join(parts)})"


def format_scan(report: dict) -> str:
    """Human-readable, read-only security audit report for CLI and `/skills` TUI View: audit."""
    s = report['summary']
    lines = [
        f"Skill Security Audit ({report['target_kind']}): {report['target']}",
        f"Risk: {summary_badge(report)} · Files scanned: {s['files_scanned']}",
        f"Authority granted: no · Evidence only: yes",
        f"Boundary: {report['advisory_note']}",
    ]
    if s.get('truncated'):
        lines.append('Note: Scan hit file/byte/finding bounds; inspect remaining files manually.')
    findings = report.get('findings') or []
    lines.append('')
    if not findings:
        lines.append('No static security findings detected in the scanned files.')
        return '\n'.join(lines)
    lines.append(f'Findings ({len(findings)}):')
    for f in findings:
        loc = f"{f['path']}:{f['line']}" if f.get('line') else f['path']
        lines.append(f"  [{f['severity'].upper():<6}] {f['rule_id']} @ {loc}")
        lines.append(f"           {f['why']}")
        if f.get('excerpt'):
            lines.append(f"           excerpt: {f['excerpt']}")
    return '\n'.join(lines)
