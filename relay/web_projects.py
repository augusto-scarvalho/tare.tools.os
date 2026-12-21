"""The web project picker. An exact project never grants access to its siblings."""
import hashlib
import os
from pathlib import Path
import re
import stat
from threading import RLock

from compute_plane.native_journal import custody_lock, regular, save_json
from .console_projects import recent_projects, remember_projects
from .folder_access import CREDENTIALS, folder
from .native_agent import read_json
from .native_installation import storage_root

HIDDEN = CREDENTIALS | {'.git', '.hg', '.svn', '.reconciliation', 'temporary-evidence',
                        '.codex', '.claude', '.local', '.cache', '.opencode', '.gemini', 'appdata',
                        '.tare.tools', 'tare.tools', '_legacy', '_archives', '$recycle.bin',
                        'system volume information', '.pki', '.password-store', '.git-credentials',
                        '.bash_history', '.zsh_history', '.authinfo', 'secrets', '.secrets',
                        '__pycache__', 'node_modules', '.venv', '.env', '.npmrc', '.netrc',
                        'credentials', 'credentials.json', 'id_rsa', 'id_ed25519'}
MARKERS = {'.git': 'Git', 'pyproject.toml': 'Python', 'requirements.txt': 'Python',
           'package.json': 'Node.js', 'Cargo.toml': 'Rust', 'go.mod': 'Go', 'index.html': 'Web'}


def validate_name(name):
    if (not isinstance(name, str) or not 1 <= len(name) <= 255 or name.endswith((' ', '.'))
            or re.search(r'[\\/:*?"<>|\x00-\x1f\x7f]', name)
            or re.match(r'(?i)^(con|prn|aux|nul|com[0-9¹²³]|lpt[0-9¹²³]) *(?:\.|$)', name)
            or name.casefold() in HIDDEN or name.casefold().startswith('.env.')
            or name.casefold().endswith(('.key', '.pfx', '.pem', '.p12'))):
        raise ValueError('Choose an ordinary name inside this folder.')


def linked(info):
    return stat.S_ISLNK(info.st_mode) or getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT


def system_path(directory, name):
    if directory != directory.parent:
        return False
    reserved = ({'windows', 'program files', 'program files (x86)', 'programdata', 'recovery',
                 'perflogs', 'boot', 'windows.old', 'config.msi'} if os.name == 'nt' else
                {'bin', 'boot', 'dev', 'etc', 'lib', 'lib64', 'proc', 'root', 'run', 'sbin', 'sys', 'var', 'usr'})
    return name.casefold() in reserved


def resolve_inside(base, parts, *, file=False):
    """Accept individual child names only. Recheck every hop, including junctions and DOS aliases."""
    if not isinstance(parts, list) or len(parts) > 64 or (file and not parts):
        raise ValueError('Invalid folder location.')
    if base.resolve(strict=True) != base or not base.is_dir():
        raise ValueError('Workspace moved. Restart the server.')
    current = base
    for i, name in enumerate(parts):
        validate_name(name)
        if system_path(current, name):
            raise ValueError('System folder.')
        current = current/name
        info = current.lstat()
        expected = stat.S_ISREG if file and i == len(parts)-1 else stat.S_ISDIR
        if linked(info) or not expected(info.st_mode) or current.resolve(strict=True) != current:
            raise ValueError('Linked or unavailable path.')
    return current


def children(directory, query, *, files=False):
    if not isinstance(query, str) or len(query) > 255:
        raise ValueError('Invalid filter.')
    found = []
    limited = False
    with os.scandir(directory) as entries:
        for index, item in enumerate(entries):
            if index >= 10000:
                limited = True
                break
            if query.casefold() not in item.name.casefold() or system_path(directory, item.name):
                continue
            try:
                validate_name(item.name)
                info = item.stat(follow_symlinks=False)
                is_dir = stat.S_ISDIR(info.st_mode)
                if linked(info) or not (is_dir or files and stat.S_ISREG(info.st_mode)):
                    continue
            except (OSError, ValueError):
                continue
            found.append({'name': item.name, 'folder': is_dir})
    found.sort(key=lambda item: (not item['folder'], item['name'].casefold(), item['name']))
    return {'entries': found[:200], 'limited': limited or len(found) > 200}


def markers(path):
    labels = []
    for name, label in MARKERS.items():
        try:
            info = (path/name).lstat()
        except OSError:
            # A drive can be readable even when a child denies access to its contents.
            continue
        if not linked(info) and label not in labels:
            labels.append(label)
    return labels


def key(path):
    return 'p'+hashlib.sha256(os.fsencode(os.path.normcase(str(path)))).hexdigest()[:32]


class Projects:
    def __init__(self, projects, workspaces=()):
        self.directory = storage_root().resolve()/'console'
        self.lock = RLock()
        self.exact = [self.check(Path(p).resolve(strict=True)) for p in projects]
        self.bases = {key(p): p for p in (Path(w).resolve(strict=True) for w in workspaces)}
        if any(not p.is_dir() or p.is_relative_to(self.directory.parent) or p.name.casefold() in HIDDEN
               or CREDENTIALS.intersection(part.casefold() for part in p.parts) for p in self.bases.values()):
            raise ValueError('Choose a workspace outside protected storage.')
        if not self.exact:
            raise ValueError('Choose a starting project.')
        self.opened = {key(p): p for p in self.exact}
        self.index()

    def check(self, path):
        state = self.directory.parent
        if state.is_relative_to(path) or path.is_relative_to(state):
            raise ValueError('Keep projects and history in separate directories.')
        folder(str(path))
        return path

    def browse(self, base, parts):
        path = resolve_inside(base, parts)
        if path.is_relative_to(self.directory.parent):
            raise ValueError('Protected storage.')
        return path

    def allowed(self, path):
        if path in self.exact:
            return resolve_inside(path, [])
        for base in self.bases.values():
            if path != base and path.is_relative_to(base):
                return self.check(self.browse(base, list(path.relative_to(base).parts)))
        raise ValueError('This folder is outside the allowed workspaces.')

    def root(self, project):
        return self.allowed(self.opened[project])

    def favorites(self):
        file = regular(self.directory/'web-favorites.json')
        if not file.exists():
            return []
        data = read_json(file, 65536)['paths']
        if not isinstance(data, list) or not all(isinstance(p, str) for p in data):
            raise ValueError('Invalid favorite projects.')
        return data

    def index(self):
        with self.lock:
            groups = {}
            for group, paths in [('favorites', self.favorites()), ('recent', recent_projects(self.directory))]:
                items = groups[group] = []
                for value in paths:
                    try:
                        path = self.allowed(Path(value))
                    except (OSError, ValueError):
                        continue
                    self.opened[key(path)] = path
                    items.append(key(path))
            labels = {k: p.name for k, p in self.opened.items()}
            return dict(groups, projects=labels, exact=[key(p) for p in self.exact],
                        locations={k: str(p) for k, p in self.opened.items()},
                        workspaces={k: str(p) for k, p in self.bases.items()})

    def action(self, data):
        with self.lock:
            action = data['action']
            if action == 'favorite':
                path = self.root(data['target'])
                self.directory.mkdir(parents=True, exist_ok=True)
                with custody_lock(self.directory):
                    rows = [v for v in self.favorites() if Path(v) != path]
                    if data['enabled'] is True:
                        rows.insert(0, str(path))
                    if len(rows) > 40 or sum(len(s.encode()) for s in rows) > 9000:
                        raise ValueError('Remove a favorite before adding another.')
                    save_json(regular(self.directory/'web-favorites.json'), {'paths': rows})
                return self.index()
            if action == 'open-project' and 'target' in data:
                path = self.root(data['target'])
            else:
                base, parts = self.bases[data['base']], data['parts']
                path = self.browse(base, parts)
                if action == 'folders':
                    result = children(path, data.get('query', ''))
                    result['entries'] = [row for row in result['entries']
                                         if path/row['name'] != self.directory.parent]
                    for item in result['entries']:
                        item['tags'] = markers(path/item['name'])
                    try:
                        result['selectable'] = bool(parts and self.check(path))
                    except ValueError:
                        result['selectable'] = False
                    return result
                if action == 'mkdir':
                    name = data['name']
                    validate_name(name)
                    if len(parts) >= 64 or name != name.strip() or system_path(path, name):
                        raise ValueError('Choose a shorter location or name.')
                    try:
                        (path/name).mkdir()
                    except FileExistsError:
                        raise ValueError('That name is already in use.') from None
                    return {}
                if action != 'open-project' or not parts:
                    raise ValueError('Choose a project folder.')
                self.check(path)
            remember_projects(self.directory, [path])
            self.opened[key(path)] = path
            return dict(self.index(), selected=key(path))
