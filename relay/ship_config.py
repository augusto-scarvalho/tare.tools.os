"""Optional per-project Ship configuration in `.tare/ship.toml` (SPEC-OS-SHIP-001 AC-10).

Standard library only, no imports from `relay/`: both `relay/ci_watch.py` and the standalone
`relay/push_preflight.py` pre-push hook load this module directly.

Every section and key is optional; any unknown section, unknown key, wrong type, symlink escape,
or disallowed merge method (`rebase`) fails closed with `ValueError`.
"""
from __future__ import annotations

from pathlib import Path
import re

SHIP_CONFIG_REL = '.tare/ship.toml'
MAX_CONFIG_BYTES = 64 * 1024
MAX_COMMAND_ARGS = 32
MAX_ARG_CHARS = 256
MAX_IDENTITY_ALLOW = 64
MAX_WATCH_WORKFLOWS = 32

_ALLOWED_SECTIONS = frozenset({'verify', 'rerun', 'merge', 'identity', 'after_merge'})
_ALLOWED_KEYS = {
    'verify': frozenset({'command'}),
    'rerun': frozenset({'default'}),
    'merge': frozenset({'method'}),
    'identity': frozenset({'allow'}),
    'after_merge': frozenset({'watch'}),
}
_RERUN_DEFAULTS = frozenset({'strict', 'merge_then_fix'})
_MERGE_METHODS = frozenset({'merge', 'squash'})
_EMAIL_RE = re.compile(r'^[^\s@]+@[^\s@]+$')


def _has_control(text: str) -> bool:
    return any(ord(ch) < 32 or ord(ch) == 127 for ch in text)


def _validate_string_list(value, *, section: str, key: str, max_items: int, non_empty_list: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: [{section}].{key} must be a list of strings.')
    if non_empty_list and not value:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: [{section}].{key} must not be empty.')
    if len(value) > max_items:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: [{section}].{key} exceeds maximum length ({max_items}).')
    out: list[str] = []
    for item in value:
        if not item or not item.strip() or _has_control(item) or len(item) > MAX_ARG_CHARS:
            raise ValueError(f'Invalid {SHIP_CONFIG_REL}: [{section}].{key} contains an invalid entry.')
        out.append(item)
    return out


def validate(data: object) -> dict:
    """Validate a parsed `.tare/ship.toml` dictionary against SPEC-OS-SHIP-001 AC-10."""
    if not isinstance(data, dict):
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: top-level document must be a TOML table.')
    unknown_sections = sorted(set(data) - _ALLOWED_SECTIONS)
    if unknown_sections:
        raise ValueError(f"Invalid {SHIP_CONFIG_REL}: unknown section(s): {', '.join(unknown_sections)}.")
    normalized: dict = {}
    for section, table in data.items():
        if not isinstance(table, dict):
            raise ValueError(f'Invalid {SHIP_CONFIG_REL}: [{section}] must be a TOML table.')
        unknown_keys = sorted(set(table) - _ALLOWED_KEYS[section])
        if unknown_keys:
            raise ValueError(
                f"Invalid {SHIP_CONFIG_REL}: unknown key(s) in [{section}]: {', '.join(unknown_keys)}."
            )
        if section == 'verify' and 'command' in table:
            cmd = _validate_string_list(
                table['command'], section='verify', key='command',
                max_items=MAX_COMMAND_ARGS, non_empty_list=True,
            )
            normalized['verify'] = {'command': cmd}
        elif section == 'rerun' and 'default' in table:
            choice = table['default']
            if not isinstance(choice, str) or choice not in _RERUN_DEFAULTS:
                raise ValueError(
                    f"Invalid {SHIP_CONFIG_REL}: [rerun].default must be 'strict' or 'merge_then_fix'."
                )
            normalized['rerun'] = {'default': choice}
        elif section == 'merge' and 'method' in table:
            method = table['method']
            if method == 'rebase':
                raise ValueError(
                    f"Invalid {SHIP_CONFIG_REL}: [merge].method cannot be 'rebase' (rebase is never used)."
                )
            if not isinstance(method, str) or method not in _MERGE_METHODS:
                raise ValueError(
                    f"Invalid {SHIP_CONFIG_REL}: [merge].method must be 'merge' or 'squash'."
                )
            normalized['merge'] = {'method': method}
        elif section == 'identity' and 'allow' in table:
            allow = _validate_string_list(
                table['allow'], section='identity', key='allow', max_items=MAX_IDENTITY_ALLOW,
            )
            for addr in allow:
                if not _EMAIL_RE.fullmatch(addr):
                    raise ValueError(
                        f'Invalid {SHIP_CONFIG_REL}: [identity].allow entry {addr!r} is not a valid email address.'
                    )
            normalized['identity'] = {'allow': allow}
        elif section == 'after_merge' and 'watch' in table:
            watch = _validate_string_list(
                table['watch'], section='after_merge', key='watch', max_items=MAX_WATCH_WORKFLOWS,
            )
            for name in watch:
                if name.startswith('/') or '\\' in name or '..' in name.split('/') or any(c.isspace() for c in name):
                    raise ValueError(
                        f'Invalid {SHIP_CONFIG_REL}: [after_merge].watch entry {name!r} is not a valid workflow name.'
                    )
            normalized['after_merge'] = {'watch': watch}
    return normalized


def parse(text: str) -> dict:
    """Parse and validate TOML text for `.tare/ship.toml`."""
    try:
        import tomllib
    except ImportError:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: parsing requires Python 3.11+ (tomllib).') from None
    try:
        parsed = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: malformed TOML: {exc}') from None
    return validate(parsed)


def load(repo_dir: str | Path) -> dict:
    """Load and validate `<repo_dir>/.tare/ship.toml`; return `{}` when absent."""
    root = Path(repo_dir)
    if not root.is_dir():
        return {}
    resolved_root = root.resolve()
    tare_dir = root / '.tare'
    if tare_dir.is_symlink():
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: .tare cannot be a symlink.')
    if not tare_dir.exists():
        return {}
    if not tare_dir.is_dir():
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: .tare must be a directory.')
    path = tare_dir / 'ship.toml'
    if path.is_symlink():
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: file cannot be a symlink.')
    if not path.exists():
        return {}
    if not path.is_file():
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: must be a regular file.')
    if not path.resolve().is_relative_to(resolved_root):
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: path escapes repository root.')
    size = path.stat().st_size
    if size > MAX_CONFIG_BYTES:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: exceeds {MAX_CONFIG_BYTES} bytes.')
    try:
        raw = path.read_bytes().decode('utf-8')
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f'Invalid {SHIP_CONFIG_REL}: unreadable UTF-8 file: {exc}') from None
    return parse(raw)
