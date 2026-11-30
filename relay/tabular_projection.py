"""Deterministic tabular projection (JSON {columns, rows} / typed TSV) and recoverable output pruning (DEC-02 / DEC-07).

Projects homogeneous flat record lists (files, tasks, verification checks, source citations)
into compact, strictly lossless representations for model consumption without mutating canonical
contracts or losing the original payload (recoverable by ref_id with SHA-256 verification).

Also provides recoverable large-output pruning (DEC-07): keeps bounded head/tail context with an
explicit omission marker while storing the full UTF-8 output under a symlink-safe store so any
line range can be recovered losslessly on demand.

Every projection report carries `authority_granted=False` and `evidence_only=True`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import sys
import tempfile
from typing import Any, Callable


SCHEMA = 'tare.tools/tabular-projection/1'
PRUNED_SCHEMA = 'tare.tools/pruned-output/1'
PILOT_SCHEMA = 'tare.tools/tabular-pilot-report/1'

MAX_SNAPSHOT_BYTES = 16 * 1024 * 1024
MAX_RECOVER_BYTES = 2 * 1024 * 1024
MIN_PRUNE_BYTES = 128

_REF_ID_RE = re.compile(r'^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$')
_INT_RE = re.compile(r'^(?:0|-?[1-9][0-9]*)$')
_FLOAT_RE = re.compile(r'^-?(?:0|[1-9][0-9]*)(?:\.[0-9]+(?:[eE][+-]?[0-9]+)?|[eE][+-]?[0-9]+)$')
_NUMBER_LIKE_RE = re.compile(r'^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$')
_LEXEME_RE = re.compile(r'\w+|[^\w\s]', re.UNICODE)


def _no_links(path: Path) -> None:
    """Reject symlinks and Windows reparse points on any path component before resolving."""
    for part in [*reversed(path.parents), path]:
        try:
            info = part.lstat()
        except FileNotFoundError:
            continue
        if stat.S_ISLNK(info.st_mode) or (getattr(info, 'st_file_attributes', 0) & 0x400):
            raise ValueError(f'Refusing symlink or reparse point: {part}')


def _validate_ref_id(ref_id: str) -> str:
    if not isinstance(ref_id, str) or not _REF_ID_RE.fullmatch(ref_id) or '..' in ref_id:
        raise ValueError(f'Invalid ref_id: {ref_id!r}')
    return ref_id


def _safe_store_dir(store: str | Path, *, create: bool) -> Path:
    raw = Path(store).absolute()
    _no_links(raw)
    if create:
        raw.mkdir(parents=True, exist_ok=True)
        _no_links(raw)
    resolved = raw.resolve()
    if not resolved.is_dir():
        raise ValueError(f'Projection store directory does not exist: {resolved}')
    return resolved


def _read_regular_bytes(path: Path, limit: int = MAX_SNAPSHOT_BYTES) -> bytes:
    raw_path = Path(path).absolute()
    _no_links(raw_path)
    info = raw_path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f'Not a regular file: {raw_path}')
    if info.st_size > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    with raw_path.open('rb') as stream:
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f'File exceeds {limit} byte limit: {raw_path}')
    return data


def _atomic_write_bytes(target: Path, data: bytes, *, limit: int = MAX_SNAPSHOT_BYTES) -> None:
    if len(data) > limit:
        raise ValueError(f'Payload exceeds {limit} byte limit')
    raw_target = Path(target).absolute()
    _no_links(raw_target)
    parent = raw_target.parent
    fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix='.tmp-', suffix='.part')
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, 'wb') as handle:
            handle.write(data)
            handle.flush()
        os.replace(tmp_path, raw_target)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_json_scalar(value: Any) -> bool:
    if value is None or type(value) is bool or type(value) is int or type(value) is str:
        return True
    if type(value) is float:
        return math.isfinite(value)
    return False


def strict_equal(left: Any, right: Any) -> bool:
    """Deep equality requiring exact Python scalar types (1 != True, 1 != 1.0, -0.0 != 0.0)."""
    if type(left) is not type(right):
        return False
    if type(left) is float:
        if not (math.isfinite(left) and math.isfinite(right)):
            return False
        return left == right and math.copysign(1.0, left) == math.copysign(1.0, right)
    if isinstance(left, list):
        return len(left) == len(right) and all(strict_equal(a, b) for a, b in zip(left, right))
    if isinstance(left, dict):
        if left.keys() != right.keys():
            return False
        return all(strict_equal(left[k], right[k]) for k in left)
    return left == right


def is_homogeneous_flat_table(items: Any, *, min_rows: int = 2) -> bool:
    """True when `items` is a list of >= min_rows flat dicts with identical non-empty scalar columns."""
    if min_rows < 1:
        raise ValueError('min_rows must be >= 1')
    if not isinstance(items, list) or len(items) < min_rows:
        return False
    first = items[0]
    if type(first) is not dict or not first:
        return False
    columns = tuple(first.keys())
    if any(type(k) is not str or not k for k in columns):
        return False
    expected = set(columns)
    for row in items:
        if type(row) is not dict or set(row.keys()) != expected:
            return False
        if any(not _is_json_scalar(v) for v in row.values()):
            return False
    return True


def encode_json(items: list[dict[str, Any]]) -> str:
    """Minified canonical JSON encoding (rejects NaN/Infinity)."""
    return json.dumps(items, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def decode_json(text: str) -> list[dict[str, Any]]:
    value = json.loads(text)
    if not isinstance(value, list) or any(type(row) is not dict for row in value):
        raise ValueError('Expected JSON array of objects')
    return value


def encode_columns_rows(items: list[dict[str, Any]]) -> str:
    """Encode a homogeneous flat table as compact JSON `{"columns":[...],"rows":[[...],...]}`."""
    if not is_homogeneous_flat_table(items, min_rows=1):
        raise ValueError('Items must be a non-empty homogeneous flat table')
    columns = list(items[0].keys())
    rows = [[row[col] for col in columns] for row in items]
    payload = {'columns': columns, 'rows': rows}
    return json.dumps(payload, ensure_ascii=False, separators=(',', ':'), allow_nan=False)


def decode_columns_rows(text_or_obj: str | dict[str, Any]) -> list[dict[str, Any]]:
    """Reconstruct exact record list from `{"columns":[...],"rows":[...]}`."""
    obj = json.loads(text_or_obj) if isinstance(text_or_obj, str) else text_or_obj
    if type(obj) is not dict or set(obj.keys()) != {'columns', 'rows'}:
        raise ValueError('Invalid columns_rows payload')
    columns = obj['columns']
    rows = obj['rows']
    if (not isinstance(columns, list) or not columns
            or any(type(c) is not str or not c for c in columns)
            or len(set(columns)) != len(columns)):
        raise ValueError('Invalid columns_rows column list')
    if not isinstance(rows, list):
        raise ValueError('Invalid columns_rows row list')
    result: list[dict[str, Any]] = []
    width = len(columns)
    for idx, row in enumerate(rows):
        if not isinstance(row, list) or len(row) != width:
            raise ValueError(f'Row {idx} width mismatch in columns_rows')
        if any(not _is_json_scalar(cell) for cell in row):
            raise ValueError(f'Non-scalar cell in columns_rows row {idx}')
        result.append(dict(zip(columns, row)))
    return result


def _has_non_tab_nl_control(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if (code < 0x20 and ch not in ('\t', '\n', '\r')) or code == 0x7F:
            return True
    return False


def _escape_bare(text: str) -> str:
    return (
        text.replace('\\', '\\\\')
        .replace('\t', '\\t')
        .replace('\n', '\\n')
        .replace('\r', '\\r')
    )


def _unescape_bare(token: str) -> str:
    out: list[str] = []
    i = 0
    n = len(token)
    while i < n:
        ch = token[i]
        if ch != '\\':
            out.append(ch)
            i += 1
            continue
        if i + 1 >= n:
            raise ValueError('Truncated escape sequence in TSV cell')
        nxt = token[i + 1]
        if nxt == '\\':
            out.append('\\')
        elif nxt == 't':
            out.append('\t')
        elif nxt == 'n':
            out.append('\n')
        elif nxt == 'r':
            out.append('\r')
        else:
            raise ValueError(f'Unknown escape sequence \\{nxt} in TSV cell')
        i += 2
    return ''.join(out)


def _encode_tsv_header_cell(name: str) -> str:
    if not name or name.startswith('"') or _has_non_tab_nl_control(name):
        return json.dumps(name, ensure_ascii=False)
    return _escape_bare(name)


def _decode_tsv_header_cell(token: str) -> str:
    if not token:
        raise ValueError('Empty column name in TSV header')
    if token.startswith('"'):
        val = json.loads(token)
        if type(val) is not str or not val:
            raise ValueError('Invalid quoted column name in TSV header')
        return val
    return _unescape_bare(token)


def _encode_tsv_cell(value: Any) -> str:
    if value is None:
        return '\\N'
    if type(value) is bool:
        return 'true' if value else 'false'
    if type(value) is int:
        return str(value)
    if type(value) is float:
        if not math.isfinite(value):
            raise ValueError('Non-finite float is not JSON-safe')
        return repr(value)
    if type(value) is str:
        if (
            value == ''
            or value.startswith('"')
            or value in ('true', 'false')
            or _NUMBER_LIKE_RE.fullmatch(value) is not None
            or _has_non_tab_nl_control(value)
        ):
            return json.dumps(value, ensure_ascii=False)
        return _escape_bare(value)
    raise ValueError(f'Unsupported cell type for TSV: {type(value).__name__}')


def _decode_tsv_cell(token: str) -> Any:
    if token == '':
        raise ValueError('Unexpected bare empty cell in typed TSV')
    if token == '\\N':
        return None
    if token.startswith('"'):
        val = json.loads(token)
        if type(val) is not str:
            raise ValueError('Quoted TSV cell must decode to a string')
        return val
    if token == 'true':
        return True
    if token == 'false':
        return False
    if _INT_RE.fullmatch(token):
        return int(token)
    if _FLOAT_RE.fullmatch(token):
        val = float(token)
        if not math.isfinite(val):
            raise ValueError('Non-finite float in TSV cell')
        return val
    return _unescape_bare(token)


def encode_tsv(items: list[dict[str, Any]]) -> str:
    """Encode a homogeneous flat table as strictly type-preserving, lossless TSV.

    Rules:
    - `None` -> `\\N`; `True`/`False` -> `true`/`false`; ints/floats -> canonical literals.
    - Ambiguous strings (empty, leading `"`, `true`/`false`, numeric/leading-zero strings like
      `"007"`, or strings with ASCII control chars outside `\\t\\n\\r`) are JSON-quoted.
    - All other strings remain bare with `\\`, `\\t`, `\\n`, `\\r` escaped.
    """
    if not is_homogeneous_flat_table(items, min_rows=1):
        raise ValueError('Items must be a non-empty homogeneous flat table')
    columns = list(items[0].keys())
    lines = ['\t'.join(_encode_tsv_header_cell(c) for c in columns)]
    for row in items:
        lines.append('\t'.join(_encode_tsv_cell(row[c]) for c in columns))
    return '\n'.join(lines)


def decode_tsv(text: str) -> list[dict[str, Any]]:
    """Decode strictly type-preserving TSV back to the exact original record list."""
    if not isinstance(text, str) or not text:
        raise ValueError('Empty TSV input')
    lines = text.split('\n')
    header_tokens = lines[0].split('\t')
    columns = [_decode_tsv_header_cell(tok) for tok in header_tokens]
    if len(set(columns)) != len(columns):
        raise ValueError('Duplicate column name in TSV header')
    width = len(columns)
    result: list[dict[str, Any]] = []
    for idx, line in enumerate(lines[1:], start=1):
        cells = line.split('\t')
        if len(cells) != width:
            raise ValueError(f'TSV row {idx} column count mismatch: expected {width}, got {len(cells)}')
        result.append({col: _decode_tsv_cell(tok) for col, tok in zip(columns, cells)})
    return result


def resolve_tokenizer(
    tokenizer: Callable[[str], int] | None = None,
    *,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Resolve a target tokenizer without making unexpected network calls.

    Returns `{count, name, exact_tokenizer}`. When no exact tokenizer is supplied or locally
    cached, `count` is `None` and `exact_tokenizer` is `False` (never fabricating token counts).
    """
    if tokenizer is not None:
        if not callable(tokenizer):
            raise TypeError('tokenizer must be callable')
        name = tokenizer_name or getattr(tokenizer, '__name__', 'custom')
        return {'count': tokenizer, 'name': str(name), 'exact_tokenizer': True}

    if tiktoken_encoding:
        try:
            import tiktoken  # type: ignore[import-not-found]
        except ImportError:
            return {'count': None, 'name': f'unavailable:{tiktoken_encoding}', 'exact_tokenizer': False}
        if not allow_download:
            # Verify the specific encoding's BPE cache file exists locally so get_encoding
            # never performs a network fetch in offline/CI environments.
            cache_dir = Path(
                os.environ.get('TIKTOKEN_CACHE_DIR')
                or os.environ.get('DATA_GYM_CACHE_DIR')
                or (Path(tempfile.gettempdir()) / 'data-gym-cache')
            )
            if not _tiktoken_encoding_cached(tiktoken_encoding, cache_dir):
                return {'count': None, 'name': f'uncached_offline:{tiktoken_encoding}', 'exact_tokenizer': False}
        try:
            enc = tiktoken.get_encoding(tiktoken_encoding)
        except Exception:
            return {'count': None, 'name': f'unavailable:{tiktoken_encoding}', 'exact_tokenizer': False}
        return {
            'count': lambda text: len(enc.encode(text, disallowed_special=())),
            'name': f'tiktoken:{tiktoken_encoding}',
            'exact_tokenizer': True,
        }

    return {'count': None, 'name': 'utf8_bytes_fallback', 'exact_tokenizer': False}


def _tiktoken_encoding_cached(encoding_name: str, cache_dir: Path) -> bool:
    """Return True only if the exact BPE file for `encoding_name` is already in `cache_dir`."""
    if not cache_dir.is_dir():
        return False
    known_urls = {
        'o200k_base': 'https://openaipublic.blob.core.windows.net/encodings/o200k_base.tiktoken',
        'cl100k_base': 'https://openaipublic.blob.core.windows.net/encodings/cl100k_base.tiktoken',
        'p50k_base': 'https://openaipublic.blob.core.windows.net/encodings/p50k_base.tiktoken',
        'r50k_base': 'https://openaipublic.blob.core.windows.net/encodings/r50k_base.tiktoken',
    }
    url = known_urls.get(encoding_name)
    if not url:
        return False
    cache_key = hashlib.sha1(url.encode('utf-8')).hexdigest()
    return (cache_dir / cache_key).is_file()


def _count_text(text: str, spec: dict[str, Any]) -> dict[str, Any]:
    utf8_bytes = len(text.encode('utf-8'))
    lexeme_estimate = len(_LEXEME_RE.findall(text))
    tokens: int | None = None
    if spec['exact_tokenizer'] and spec['count'] is not None:
        raw_count = spec['count'](text)
        if type(raw_count) is not int or raw_count < 0:
            raise ValueError('Tokenizer callable must return a non-negative int')
        tokens = raw_count
    return {
        'utf8_bytes': utf8_bytes,
        'chars': len(text),
        'tokens': tokens,
        'lexeme_estimate': lexeme_estimate,
    }


def measure_formats(
    items: list[dict[str, Any]],
    *,
    tokenizer: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Compare minified JSON, `{columns, rows}`, and typed TSV on bytes and target tokenizer count.

    Verifies strict lossless round-trip equality for every candidate format.
    """
    if not is_homogeneous_flat_table(items, min_rows=1):
        raise ValueError('Items must be a non-empty homogeneous flat table')
    spec = resolve_tokenizer(
        tokenizer,
        tokenizer_name=tokenizer_name,
        tiktoken_encoding=tiktoken_encoding,
        allow_download=allow_download,
    )
    codecs = {
        'json': (encode_json, decode_json),
        'columns_rows': (encode_columns_rows, decode_columns_rows),
        'tsv': (encode_tsv, decode_tsv),
    }
    encoded: dict[str, str] = {}
    formats: dict[str, dict[str, Any]] = {}
    for fmt, (enc_fn, dec_fn) in codecs.items():
        text = enc_fn(items)
        round_trip = dec_fn(text)
        lossless = strict_equal(round_trip, items)
        metrics = _count_text(text, spec)
        encoded[fmt] = text
        formats[fmt] = {
            **metrics,
            'lossless': lossless,
            'sha256': _sha256_bytes(text.encode('utf-8')),
        }

    metric_key = 'tokens' if spec['exact_tokenizer'] else 'utf8_bytes'
    baseline = formats['json'][metric_key]
    for fmt, entry in formats.items():
        value = entry[metric_key]
        delta = baseline - value
        pct = round((delta / baseline) * 100.0, 2) if baseline > 0 else 0.0
        entry['savings_vs_json'] = delta
        entry['savings_pct_vs_json'] = pct

    # Select strictly smaller lossless format; tie-break prefers json -> columns_rows -> tsv
    order = ('json', 'columns_rows', 'tsv')
    best = 'json'
    best_cost = formats['json'][metric_key]
    for fmt in order[1:]:
        if formats[fmt]['lossless'] and formats[fmt][metric_key] < best_cost:
            best = fmt
            best_cost = formats[fmt][metric_key]

    return {
        'tokenizer_name': spec['name'],
        'exact_tokenizer': spec['exact_tokenizer'],
        'selection_basis': 'tokenizer_tokens' if spec['exact_tokenizer'] else 'utf8_bytes_fallback',
        'recommended_format': best,
        'row_count': len(items),
        'column_count': len(items[0]),
        'columns': list(items[0].keys()),
        'formats': formats,
        '_encoded': encoded,
    }


def _store_canonical_table(ref_id: str, canonical_text: str, *, store: str | Path) -> dict[str, Any]:
    safe_id = _validate_ref_id(ref_id)
    store_dir = _safe_store_dir(store, create=True)
    raw = canonical_text.encode('utf-8')
    digest = _sha256_bytes(raw)
    data_path = store_dir / f'{safe_id}.table.json'
    meta_path = store_dir / f'{safe_id}.table.meta.json'
    if meta_path.exists() or data_path.exists():
        existing_meta = json.loads(_read_regular_bytes(meta_path, limit=65536).decode('utf-8'))
        existing_raw = _read_regular_bytes(data_path, limit=MAX_SNAPSHOT_BYTES)
        if (isinstance(existing_meta, dict)
                and existing_meta.get('ref_id') == safe_id
                and existing_meta.get('sha256') == digest
                and _sha256_bytes(existing_raw) == digest):
            return {'ref_id': safe_id, 'sha256': digest, 'byte_size': len(raw), 'path': str(data_path)}
        raise ValueError(f'Conflicting ref_id already exists in store: {safe_id}')
    _atomic_write_bytes(data_path, raw)
    meta = {
        'schema': SCHEMA,
        'ref_id': safe_id,
        'sha256': digest,
        'byte_size': len(raw),
    }
    _atomic_write_bytes(meta_path, (json.dumps(meta, sort_keys=True) + '\n').encode('utf-8'))
    return {'ref_id': safe_id, 'sha256': digest, 'byte_size': len(raw), 'path': str(data_path)}


def recover_canonical(ref_id: str, *, store: str | Path) -> list[dict[str, Any]]:
    """Recover the exact original canonical record list by `ref_id`, verifying SHA-256."""
    safe_id = _validate_ref_id(ref_id)
    store_dir = _safe_store_dir(store, create=False)
    data_path = store_dir / f'{safe_id}.table.json'
    meta_path = store_dir / f'{safe_id}.table.meta.json'
    meta = json.loads(_read_regular_bytes(meta_path, limit=65536).decode('utf-8'))
    if not isinstance(meta, dict) or meta.get('ref_id') != safe_id or not isinstance(meta.get('sha256'), str):
        raise ValueError(f'Corrupt table metadata for {safe_id}')
    raw = _read_regular_bytes(data_path, limit=MAX_SNAPSHOT_BYTES)
    actual_sha = _sha256_bytes(raw)
    if actual_sha != meta['sha256']:
        raise ValueError(f'SHA-256 mismatch recovering canonical table {safe_id}')
    return decode_json(raw.decode('utf-8'))


def project_table(
    items: Any,
    *,
    ref_id: str | None = None,
    store: str | Path | None = None,
    tokenizer: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
    preferred_format: str = 'auto',
    min_rows: int = 2,
) -> dict[str, Any]:
    """Deterministically project a flat list to the most compact lossless format (or keep JSON).

    Canonical contracts are never mutated; when `store` and `ref_id` are supplied, the canonical
    JSON is persisted with SHA-256 so callers can recover the exact original by `ref_id`.
    """
    if preferred_format not in {'auto', 'json', 'columns_rows', 'tsv'}:
        raise ValueError(f'Unsupported preferred_format: {preferred_format!r}')
    if store is not None and ref_id is None:
        raise ValueError('ref_id is required when store is provided')
    if ref_id is not None:
        _validate_ref_id(ref_id)

    if not is_homogeneous_flat_table(items, min_rows=min_rows):
        canonical_text = json.dumps(items, ensure_ascii=False, separators=(',', ':'), allow_nan=False)
        recovery = None
        if store is not None and ref_id is not None and isinstance(items, list) and all(type(r) is dict for r in items):
            recovery = _store_canonical_table(ref_id, canonical_text, store=store)
        return {
            'schema': SCHEMA,
            'authority_granted': False,
            'evidence_only': True,
            'eligible': False,
            'projected': False,
            'reason': 'not_homogeneous_flat_table',
            'format': 'json',
            'content': canonical_text,
            'canonical_sha256': _sha256_bytes(canonical_text.encode('utf-8')),
            'ref_id': ref_id,
            'recovery': recovery,
        }

    measured = measure_formats(
        items,
        tokenizer=tokenizer,
        tokenizer_name=tokenizer_name,
        tiktoken_encoding=tiktoken_encoding,
        allow_download=allow_download,
    )
    encoded = measured.pop('_encoded')
    chosen = measured['recommended_format'] if preferred_format == 'auto' else preferred_format
    if not measured['formats'][chosen]['lossless']:
        chosen = 'json'
    canonical_text = encoded['json']
    recovery = _store_canonical_table(ref_id, canonical_text, store=store) if (store is not None and ref_id is not None) else None

    return {
        'schema': SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'eligible': True,
        'projected': chosen != 'json',
        'format': chosen,
        'content': encoded[chosen],
        'canonical_sha256': measured['formats']['json']['sha256'],
        'ref_id': ref_id,
        'recovery': recovery,
        'measurement': measured,
    }


def _clip_utf8_prefix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ''
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    cut = raw[:max_bytes]
    # Walk back at most 3 bytes to avoid cutting a multi-byte UTF-8 sequence.
    while cut:
        try:
            return cut.decode('utf-8')
        except UnicodeDecodeError:
            cut = cut[:-1]
    return ''


def _clip_utf8_suffix(text: str, max_bytes: int) -> str:
    if max_bytes <= 0:
        return ''
    raw = text.encode('utf-8')
    if len(raw) <= max_bytes:
        return text
    cut = raw[-max_bytes:]
    while cut:
        try:
            return cut.decode('utf-8')
        except UnicodeDecodeError:
            cut = cut[1:]
    return ''


def _store_output_snapshot(ref_id: str, text: str, *, store: str | Path) -> dict[str, Any]:
    safe_id = _validate_ref_id(ref_id)
    store_dir = _safe_store_dir(store, create=True)
    raw = text.encode('utf-8')
    digest = _sha256_bytes(raw)
    data_path = store_dir / f'{safe_id}.output.txt'
    meta_path = store_dir / f'{safe_id}.output.meta.json'
    if meta_path.exists() or data_path.exists():
        existing_meta = json.loads(_read_regular_bytes(meta_path, limit=65536).decode('utf-8'))
        existing_raw = _read_regular_bytes(data_path, limit=MAX_SNAPSHOT_BYTES)
        if (isinstance(existing_meta, dict)
                and existing_meta.get('ref_id') == safe_id
                and existing_meta.get('sha256') == digest
                and _sha256_bytes(existing_raw) == digest):
            return {'ref_id': safe_id, 'sha256': digest, 'byte_size': len(raw), 'path': str(data_path)}
        raise ValueError(f'Conflicting ref_id already exists in store: {safe_id}')
    _atomic_write_bytes(data_path, raw)
    meta = {
        'schema': PRUNED_SCHEMA,
        'ref_id': safe_id,
        'sha256': digest,
        'byte_size': len(raw),
        'total_lines': len(text.split('\n')),
    }
    _atomic_write_bytes(meta_path, (json.dumps(meta, sort_keys=True) + '\n').encode('utf-8'))
    return {'ref_id': safe_id, 'sha256': digest, 'byte_size': len(raw), 'path': str(data_path)}


def prune_output(
    text: str,
    *,
    ref_id: str,
    store: str | Path | None = None,
    max_bytes: int = 4096,
    head_lines: int = 20,
    tail_lines: int = 15,
) -> dict[str, Any]:
    """Recoverable large-output pruning (DEC-07).

    Keeps full text when <= `max_bytes`; otherwise persists the complete unmodified UTF-8 output
    in `store` (when given) and returns a strictly bounded head+tail preview with an explicit
    recovery marker referencing `ref_id` and SHA-256.
    """
    if not isinstance(text, str):
        raise TypeError('text must be str')
    safe_id = _validate_ref_id(ref_id)
    if type(max_bytes) is not int or max_bytes < MIN_PRUNE_BYTES:
        raise ValueError(f'max_bytes must be an int >= {MIN_PRUNE_BYTES}')
    if type(head_lines) is not int or head_lines < 1 or type(tail_lines) is not int or tail_lines < 1:
        raise ValueError('head_lines and tail_lines must be integers >= 1')

    raw = text.encode('utf-8')
    digest = _sha256_bytes(raw)
    lines = text.split('\n')
    total_lines = len(lines)
    total_bytes = len(raw)

    if total_bytes <= max_bytes:
        return {
            'schema': PRUNED_SCHEMA,
            'authority_granted': False,
            'evidence_only': True,
            'pruned': False,
            'ref_id': safe_id,
            'text': text,
            'total_bytes': total_bytes,
            'preview_bytes': total_bytes,
            'total_lines': total_lines,
            'omitted_bytes': 0,
            'omitted_lines': 0,
            'sha256': digest,
            'recoverable': False,
            'recovery': None,
        }

    recovery = _store_output_snapshot(safe_id, text, store=store) if store is not None else None

    if total_lines > head_lines + tail_lines:
        head_text = '\n'.join(lines[:head_lines])
        tail_text = '\n'.join(lines[-tail_lines:])
        omitted_lines = total_lines - head_lines - tail_lines
    else:
        head_text = text
        tail_text = text
        omitted_lines = 0

    def _build_marker(omitted_b: int, omitted_l: int, compact: bool = False) -> str:
        if compact:
            return f'\n... [omitted {omitted_b}B; ref={safe_id[:24]} sha={digest[:12]}] ...\n'
        line_note = f'{omitted_l} lines, ' if omitted_l > 0 else ''
        return (
            f'\n... [{line_note}{omitted_b} bytes omitted; '
            f'recover via ref_id={safe_id} sha256={digest[:12]}] ...\n'
        )

    marker = _build_marker(total_bytes, omitted_lines, compact=False)
    if len(marker.encode('utf-8')) >= max_bytes - 32:
        marker = _build_marker(total_bytes, omitted_lines, compact=True)
    marker_bytes = len(marker.encode('utf-8'))
    if marker_bytes > max_bytes:
        marker = _clip_utf8_prefix(marker, max_bytes)
        preview = marker
        actual_omitted_bytes = total_bytes
    else:
        budget = max_bytes - marker_bytes
        head_budget = (budget * 3) // 5
        tail_budget = budget - head_budget
        clipped_head = _clip_utf8_prefix(head_text, head_budget)
        clipped_tail = _clip_utf8_suffix(tail_text, tail_budget)
        kept_bytes = len(clipped_head.encode('utf-8')) + len(clipped_tail.encode('utf-8'))
        actual_omitted_bytes = max(0, total_bytes - kept_bytes)
        marker = _build_marker(actual_omitted_bytes, omitted_lines, compact=False)
        if len(marker.encode('utf-8')) + kept_bytes > max_bytes:
            marker = _build_marker(actual_omitted_bytes, omitted_lines, compact=True)
        if len(marker.encode('utf-8')) + kept_bytes > max_bytes:
            rem = max(0, max_bytes - len(marker.encode('utf-8')))
            hb = (rem * 3) // 5
            tb = rem - hb
            clipped_head = _clip_utf8_prefix(clipped_head, hb)
            clipped_tail = _clip_utf8_suffix(clipped_tail, tb)
            kept_bytes = len(clipped_head.encode('utf-8')) + len(clipped_tail.encode('utf-8'))
            actual_omitted_bytes = max(0, total_bytes - kept_bytes)
            marker = _build_marker(actual_omitted_bytes, omitted_lines, compact=True)
        preview = clipped_head + marker + clipped_tail

    preview_bytes = len(preview.encode('utf-8'))
    return {
        'schema': PRUNED_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'pruned': True,
        'ref_id': safe_id,
        'text': preview,
        'total_bytes': total_bytes,
        'preview_bytes': preview_bytes,
        'total_lines': total_lines,
        'omitted_bytes': actual_omitted_bytes,
        'omitted_lines': omitted_lines,
        'sha256': digest,
        'recoverable': recovery is not None,
        'recovery': recovery,
    }


def recover_output(
    ref_id: str,
    *,
    store: str | Path,
    start_line: int = 1,
    end_line: int | None = None,
    byte_offset: int = 0,
    max_bytes: int = MAX_RECOVER_BYTES,
) -> dict[str, Any]:
    """Recover an exact 1-based inclusive line slice from a pruned output snapshot, verifying SHA-256.

    When a single line exceeds `max_bytes`, returns a UTF-8-safe prefix starting at `byte_offset`
    and sets `line_truncated=True`, `next_start_line=start_line`, and `next_byte_offset` so callers
    can resume without losing a single byte.
    """
    safe_id = _validate_ref_id(ref_id)
    if type(start_line) is not int or start_line < 1:
        raise ValueError('start_line must be an int >= 1')
    if end_line is not None and (type(end_line) is not int or end_line < start_line):
        raise ValueError('end_line must be None or an int >= start_line')
    if type(byte_offset) is not int or byte_offset < 0:
        raise ValueError('byte_offset must be an int >= 0')
    if type(max_bytes) is not int or max_bytes < 1:
        raise ValueError('max_bytes must be an int >= 1')

    store_dir = _safe_store_dir(store, create=False)
    data_path = store_dir / f'{safe_id}.output.txt'
    meta_path = store_dir / f'{safe_id}.output.meta.json'
    meta = json.loads(_read_regular_bytes(meta_path, limit=65536).decode('utf-8'))
    if not isinstance(meta, dict) or meta.get('ref_id') != safe_id or not isinstance(meta.get('sha256'), str):
        raise ValueError(f'Corrupt output metadata for {safe_id}')
    raw = _read_regular_bytes(data_path, limit=MAX_SNAPSHOT_BYTES)
    actual_sha = _sha256_bytes(raw)
    if actual_sha != meta['sha256']:
        raise ValueError(f'SHA-256 mismatch recovering output {safe_id}')

    full_text = raw.decode('utf-8')
    lines = full_text.split('\n')
    total_lines = len(lines)
    if start_line > total_lines:
        return {
            'schema': PRUNED_SCHEMA,
            'authority_granted': False,
            'evidence_only': True,
            'ref_id': safe_id,
            'sha256': actual_sha,
            'total_lines': total_lines,
            'start_line': start_line,
            'end_line': start_line - 1,
            'byte_offset': byte_offset,
            'returned_lines': 0,
            'truncated': False,
            'line_truncated': False,
            'next_start_line': None,
            'next_byte_offset': None,
            'text': '',
        }

    stop = total_lines if end_line is None else min(end_line, total_lines)
    selected = lines[start_line - 1:stop]
    first_raw = selected[0].encode('utf-8')
    if byte_offset > len(first_raw):
        raise ValueError(f'byte_offset {byte_offset} exceeds line {start_line} length ({len(first_raw)} bytes)')
    if byte_offset > 0:
        try:
            first_slice = first_raw[byte_offset:].decode('utf-8')
        except UnicodeDecodeError as exc:
            raise ValueError(f'byte_offset {byte_offset} splits a UTF-8 sequence on line {start_line}') from exc
        selected = [first_slice, *selected[1:]]

    out_lines: list[str] = []
    used_bytes = 0
    truncated = False
    line_truncated = False
    next_byte_offset: int | None = None
    for idx, line in enumerate(selected):
        sep = 1 if idx > 0 else 0
        line_bytes = len(line.encode('utf-8'))
        if used_bytes + sep + line_bytes > max_bytes:
            if not out_lines:
                chunk = _clip_utf8_prefix(line, max_bytes)
                chunk_bytes = len(chunk.encode('utf-8'))
                if chunk_bytes == 0:
                    raise ValueError(f'max_bytes ({max_bytes}) is too small to fit a single UTF-8 character')
                out_lines.append(chunk)
                line_truncated = True
                next_byte_offset = byte_offset + chunk_bytes
            truncated = True
            break
        out_lines.append(line)
        used_bytes += sep + line_bytes

    actual_end = start_line + len(out_lines) - 1
    if line_truncated:
        next_start: int | None = start_line
    elif truncated and actual_end < stop:
        next_start = actual_end + 1
        next_byte_offset = 0
    else:
        next_start = None
        next_byte_offset = None
    return {
        'schema': PRUNED_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'ref_id': safe_id,
        'sha256': actual_sha,
        'total_lines': total_lines,
        'start_line': start_line,
        'end_line': actual_end,
        'byte_offset': byte_offset,
        'returned_lines': len(out_lines),
        'truncated': truncated,
        'line_truncated': line_truncated,
        'next_start_line': next_start,
        'next_byte_offset': next_byte_offset,
        'text': '\n'.join(out_lines),
    }


def pilot_table(
    items: list[dict[str, Any]],
    *,
    label: str,
    ref_id: str | None = None,
    store: str | Path | None = None,
    tokenizer: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Run a deterministic DEC-02 comparison pilot on one eligible flat table output."""
    projection = project_table(
        items,
        ref_id=ref_id,
        store=store,
        tokenizer=tokenizer,
        tokenizer_name=tokenizer_name,
        tiktoken_encoding=tiktoken_encoding,
        allow_download=allow_download,
        preferred_format='auto',
        min_rows=1,
    )
    return {
        'schema': PILOT_SCHEMA,
        'authority_granted': False,
        'evidence_only': True,
        'label': str(label),
        'eligible': projection['eligible'],
        'selected_format': projection['format'],
        'projected': projection['projected'],
        'canonical_sha256': projection['canonical_sha256'],
        'ref_id': projection['ref_id'],
        'recovery': projection['recovery'],
        'measurement': projection.get('measurement'),
        'content': projection['content'],
    }


def _default_pilot_ref_id(prefix: str, items: Any) -> str:
    digest = _sha256_bytes(json.dumps(items, ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8'))
    return f'{prefix}-{digest[:12]}'


def pilot_work_sources(
    packet: dict[str, Any],
    *,
    ref_id: str | None = None,
    store: str | Path | None = None,
    tokenizer: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Pilot tabular projection on `native_work_context.work_packet()['sources']` without altering the packet."""
    sources = packet.get('sources') if isinstance(packet, dict) else None
    if not isinstance(sources, list):
        raise ValueError('Work packet does not contain a sources list')
    resolved_ref_id = ref_id if ref_id is not None else _default_pilot_ref_id('work-sources', sources)
    return pilot_table(
        sources,
        label='native_work_context.sources',
        ref_id=resolved_ref_id,
        store=store,
        tokenizer=tokenizer,
        tokenizer_name=tokenizer_name,
        tiktoken_encoding=tiktoken_encoding,
        allow_download=allow_download,
    )


def pilot_check_results(
    checks: list[dict[str, Any]],
    *,
    ref_id: str | None = None,
    store: str | Path | None = None,
    tokenizer: Callable[[str], int] | None = None,
    tokenizer_name: str | None = None,
    tiktoken_encoding: str | None = None,
    allow_download: bool = False,
) -> dict[str, Any]:
    """Pilot tabular projection on flat verification check summaries without altering canonical receipts."""
    if not isinstance(checks, list):
        raise ValueError('checks must be a list of flat dicts')
    resolved_ref_id = ref_id if ref_id is not None else _default_pilot_ref_id('verification-checks', checks)
    return pilot_table(
        checks,
        label='verification_checks',
        ref_id=resolved_ref_id,
        store=store,
        tokenizer=tokenizer,
        tokenizer_name=tokenizer_name,
        tiktoken_encoding=tiktoken_encoding,
        allow_download=allow_download,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog='python -m relay.tabular_projection',
        description='Deterministic tabular projection (JSON/columns+rows/TSV) and recoverable output pruning.',
    )
    sub = parser.add_subparsers(dest='cmd', required=True)

    p_pilot = sub.add_parser('pilot', help='Compare JSON vs {columns, rows} vs TSV on a JSON array file.')
    p_pilot.add_argument('path', help='Path to a JSON file containing a flat array of objects.')
    p_pilot.add_argument('--label', default='table', help='Pilot report label.')
    p_pilot.add_argument('--ref-id', default=None, help='Recovery ref_id (required with --store).')
    p_pilot.add_argument('--store', default=None, help='Optional store directory for canonical recovery.')
    p_pilot.add_argument('--tiktoken', default=None, help='Optional cached tiktoken encoding (e.g. o200k_base).')

    p_rec_table = sub.add_parser('recover-table', help='Recover canonical JSON table by ref_id.')
    p_rec_table.add_argument('ref_id')
    p_rec_table.add_argument('--store', required=True)

    p_prune = sub.add_parser('prune', help='Prune a large UTF-8 text file with recoverable storage.')
    p_prune.add_argument('path')
    p_prune.add_argument('--ref-id', required=True)
    p_prune.add_argument('--store', default=None)
    p_prune.add_argument('--max-bytes', type=int, default=4096)
    p_prune.add_argument('--head-lines', type=int, default=20)
    p_prune.add_argument('--tail-lines', type=int, default=15)

    p_rec_out = sub.add_parser('recover-output', help='Recover lines from a pruned output snapshot.')
    p_rec_out.add_argument('ref_id')
    p_rec_out.add_argument('--store', required=True)
    p_rec_out.add_argument('--start-line', type=int, default=1)
    p_rec_out.add_argument('--end-line', type=int, default=None)
    p_rec_out.add_argument('--byte-offset', type=int, default=0)
    p_rec_out.add_argument('--max-bytes', type=int, default=MAX_RECOVER_BYTES)

    args = parser.parse_args(argv)
    if args.cmd == 'pilot':
        raw = _read_regular_bytes(Path(args.path), limit=MAX_SNAPSHOT_BYTES)
        items = json.loads(raw.decode('utf-8'))
        report = pilot_table(
            items,
            label=args.label,
            ref_id=args.ref_id,
            store=args.store,
            tiktoken_encoding=args.tiktoken,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == 'recover-table':
        rows = recover_canonical(args.ref_id, store=args.store)
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == 'prune':
        raw = _read_regular_bytes(Path(args.path), limit=MAX_SNAPSHOT_BYTES)
        report = prune_output(
            raw.decode('utf-8'),
            ref_id=args.ref_id,
            store=args.store,
            max_bytes=args.max_bytes,
            head_lines=args.head_lines,
            tail_lines=args.tail_lines,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if args.cmd == 'recover-output':
        report = recover_output(
            args.ref_id,
            store=args.store,
            start_line=args.start_line,
            end_line=args.end_line,
            byte_offset=args.byte_offset,
            max_bytes=args.max_bytes,
        )
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
