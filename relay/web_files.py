"""Read-only views of a web conversation's own project and explicit context references."""
from . import files_pane
from .web_projects import children, resolve_inside, validate_name


def references(root, selected):
    if not isinstance(selected, list) or len(selected) > 16:
        raise ValueError('Select up to 16 project files.')
    paths = []
    for parts in selected:
        target = resolve_inside(root, parts, file=True)
        value = target.relative_to(root).as_posix()
        if value not in paths:
            paths.append(value)
    if sum(len(p.encode()) for p in paths) > 8000:
        raise ValueError('Choose fewer project paths.')
    return paths


def change_list(root):
    status = files_pane.git_status(root)
    if status is None:
        return {'git': False, 'entries': []}
    rows = []
    marks = dict(status['marks'])
    for directory in status['dirs']:
        if directory:
            marks[directory] = 'U'
    for name, mark in marks.items():
        folder = name.endswith('/')
        parts = name.rstrip('/').split('/')
        try:
            for part in parts:
                validate_name(part)
            resolve_inside(root, parts, file=not folder)
        except FileNotFoundError:
            if mark != 'D':
                continue
        except (ValueError, OSError):
            continue
        rows.append({'name': name, 'mark': mark, 'folder': folder, 'parts': parts,
                     'lines': status['numstat'].get(name)})
    return {'git': True, 'entries': rows, 'limited': status['count'] >= files_pane.STATUS_LIMIT}


def view(root, data):
    action = data['action']
    if action == 'changes':
        return change_list(root)
    parts = data['parts']
    if action == 'tree':
        return children(resolve_inside(root, parts), data.get('query', ''), files=True)
    try:
        name = references(root, [parts])[0]
    except FileNotFoundError:
        # A missing parent must never hide unvalidated components in a supplied path.
        if action != 'diff' or not any(row['mark'] == 'D' and row['parts'] == parts
                                       for row in change_list(root)['entries']):
            raise ValueError('File no longer available. Refresh the file list.') from None
        name = '/'.join(parts)
    if action == 'diff':
        return {'text': files_pane.diff_text(root, name)}
    if action == 'preview':
        return {'text': files_pane.read_text(root, name)}
    raise ValueError('Unknown file view.')
