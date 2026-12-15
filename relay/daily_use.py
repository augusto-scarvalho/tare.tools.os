"""Opt-in, local task outcomes. One explicit report per task, independent of session creation."""
from collections import Counter
from hashlib import sha256
import os
from pathlib import Path
from uuid import uuid4

from compute_plane.native_journal import custody_lock, read_json, regular, save_json

from .native_installation import storage_root


OUTCOMES = {
    'tare': 'Finished in Tare',
    'repair': 'Finished after fixing Tare',
    'codex': 'Switched to Codex',
    'agy': 'Switched to AGY',
    'other': 'Switched to another tool',
    'stopped': 'Stopped without finishing',
}
REASONS = {
    'none': 'No reason selected',
    'bug': 'Bug or crash',
    'confusing': 'Unclear next step',
    'setup': 'Setup or permissions',
    'review': 'Checks or review stalled',
    'quality': 'Wrong or incomplete result',
    'limits': 'Time, quota or cost',
    'other': 'Other',
}
SCHEMA = 'tare.tools/daily-use/1'
LIMIT = 1024 * 1024


def _read(path):
    if not path.exists():
        return []
    data = read_json(path, max_bytes=LIMIT)
    if not isinstance(data, dict) or data.get('schema') != SCHEMA or not isinstance(data.get('reports'), list):
        raise ValueError('Invalid local task history')
    for row in data['reports']:
        if (not isinstance(row, dict) or set(row) != {'id', 'project', 'outcome', 'reason'}
                or not all(isinstance(v, str) for v in row.values())
                or row['outcome'] not in OUTCOMES or row['reason'] not in REASONS):
            raise ValueError('Invalid local task report')
    return data['reports']


def _key(project):
    return sha256(os.path.normcase(str(Path(project).resolve())).encode()).hexdigest()


def _path():
    return regular(storage_root() / 'daily-use' / 'outcomes.json')


def summary(project):
    rows = _read(_path())
    key = _key(project)
    counts = Counter(r['outcome'] for r in rows)
    reasons = Counter(r['reason'] for r in rows if r['reason'] != 'none')
    switches = Counter(r['reason'] for r in rows if r['outcome'] in ('codex', 'agy', 'other'))
    last = next((r for r in reversed(rows) if r['project'] == key), None)
    return {'total': len(rows), 'projects': len({r['project'] for r in rows}),
            'counts': counts, 'reasons': reasons, 'switch_reasons': switches, 'last': last}


def record(project, outcome, reason):
    if outcome not in OUTCOMES or reason not in REASONS:
        raise ValueError('Unknown task outcome or reason')
    path = _path()
    path.parent.mkdir(parents=True, exist_ok=True)
    with custody_lock(path.parent):
        rows = _read(path)
        rows.append({'id': uuid4().hex, 'project': _key(project), 'outcome': outcome, 'reason': reason})
        save_json(path, {'schema': SCHEMA, 'reports': rows}, max_bytes=LIMIT)


def undo(project, report_id):
    """Undo only the last report shown for this project, even with another console open."""
    path = _path()
    key = _key(project)
    with custody_lock(path.parent):
        rows = _read(path)
        last = next((r for r in reversed(rows) if r['project'] == key), None)
        if not last or last['id'] != report_id:
            raise ValueError('The last task report changed')
        rows.remove(last)
        save_json(path, {'schema': SCHEMA, 'reports': rows}, max_bytes=LIMIT)
