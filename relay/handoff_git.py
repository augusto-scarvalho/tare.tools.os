"""Transfer a bounded working tree delta between two existing, explicitly chosen checkouts."""
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import unicodedata
from urllib.parse import urlsplit

from compute_plane.managed_process import host_executable
from . import web_projects

MAX_FILES, MAX_BYTES = 128, 5*1024*1024


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(',', ':')).encode()).hexdigest()


def line_endings(command, env):
    # A clean checkout can contain CRLF even though the committed blob has LF.
    # Read only these scalar settings before isolating Git from global filters and hooks.
    result = subprocess.run([*command, 'config', '--null', '--get-regexp', r'^core\.(autocrlf|eol)$'],
                            env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=10)
    if result.returncode not in (0, 1):
        raise ValueError('Git could not read checkout line endings.')
    settings = {}
    for row in result.stdout.decode('utf-8').split('\0'):
        if row:
            key, _, value = row.partition('\n')
            if key in ('core.autocrlf', 'core.eol'):
                settings[key] = value
    return [arg for key, value in settings.items() for arg in ('-c', key+'='+value)]


def git(root, *args):
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    command = [host_executable('git', required=True), '-C', str(root), '-c', 'core.hooksPath=',
               '-c', 'core.fsmonitor=false', '-c', 'protocol.allow=never', '-c', 'submodule.recurse=false']
    if args[0] in ('status', 'checkout-index'):
        command.extend(line_endings(command, env))
    env.update(GIT_ALLOW_PROTOCOL='', GIT_NO_LAZY_FETCH='1', GIT_TERMINAL_PROMPT='0',
               GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS='0',
               GIT_NO_REPLACE_OBJECTS='1', GIT_ATTR_NOSYSTEM='1')
    result = subprocess.run([*command, *args], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=45)
    if result.returncode:
        raise ValueError('Git could not read or prepare the selected checkout. Check the repository locally.')
    return result.stdout.decode('utf-8')


def repository(root):
    if not (root/'.git').exists() or web_projects.linked((root/'.git').lstat()):
        raise ValueError('Open the root of a Git checkout on both computers.')
    if Path(git(root, 'rev-parse', '--show-toplevel').strip()).resolve() != root:
        raise ValueError('Select the repository root.')
    config = git(root, 'config', '--null', '--list').split('\0')
    if any(item.startswith('filter.') for item in config):
        raise ValueError('Projects with custom Git filters need a local transfer.')
    origins = [item.partition('\n')[2] for item in config if item.startswith('remote.origin.url\n')]
    if len(origins) > 1:
        raise ValueError('Choose a repository with one origin.')
    origin = origins[0] if origins else ''
    if re.match(r'^[\w.-]+@[\w.-]+:', origin):
        origin = 'ssh://'+origin.replace(':', '/', 1)
    parsed = urlsplit(origin)
    if parsed.hostname:
        origin = parsed.hostname + parsed.path.rstrip('/').removesuffix('.git')
    return {'base': git(root, 'rev-parse', '--verify', 'HEAD^{commit}').strip(), 'origin': digest(origin)}


def changes(root):
    raw = git(root, 'status', '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all',
              '--ignore-submodules=none')
    rows = {}
    for line in raw.split('\0'):
        if not line:
            continue
        xy, path = line[:2], line[3:]
        if path in rows or xy not in {'??', ' M', 'M ', 'MM', ' D', 'D ', 'A ', 'AM'}:
            raise ValueError('Resolve conflicts, type changes and staged deletions with replacements first.')
        rows[path] = 'new' if xy in {'??', 'A ', 'AM'} else 'delete' if 'D' in xy else 'edit'
        if len(rows) > MAX_FILES:
            raise ValueError('Move up to 128 changed files at a time.')
    return rows


def portable(name):
    parts = name.split('/')
    if len(parts) > 64 or len(name.encode()) > 512:
        raise ValueError('Use a shorter project path before moving.')
    for part in parts:
        web_projects.validate_name(part)
        if (part.casefold() in {'.pypirc', '.pgpass', '_netrc', '.gitconfig', '.docker', '.kube', '.gnupg'}
                or re.fullmatch(r'.*~[0-9]+(?:\..*)?', part)):
            raise ValueError('Credential files stay on the source computer.')
    return parts


def check_private(raw):
    if re.search(rb'(?i)-----BEGIN [A-Z ]*PRIVATE KEY-----|(?:https?|ssh)://[^\s/]{1,200}:[^\s/]+@'
                 rb'|(?:gh[pousr]_|github_pat_|sk-|AKIA)[A-Za-z0-9_-]{16,}'
                 rb'|(?:password|api[_-]?key|access[_-]?token|client[_-]?secret)\s*["\x27]?\s*[:=]\s*["\x27]?[^\s"\x27]{8,}', raw):
        raise ValueError('Possible credential in the selected content. Remove it before moving.')


def collect(root, include):
    repo = repository(root)
    rows = changes(root)
    # Windows stat does not report the executable bit of a tracked Unix script.
    executable = set()
    if os.name == 'nt':
        executable = {row.partition('\t')[2] for row in git(root, 'ls-files', '-sz').split('\0')
                      if row.startswith('100755 ')}
    if not isinstance(include, list) or any(rows.get(name) != 'new' for name in include):
        raise ValueError('The new file selection changed. Preview the move again.')
    files, choices, skipped, size = [], [], 0, 0
    for name, kind in sorted(rows.items()):
        info = None
        try:
            parts = portable(name)
            if kind != 'delete':
                path = web_projects.resolve_inside(root, parts, file=True)
                info = path.stat()
                if info.st_nlink != 1:
                    raise ValueError('Multiple links to this file.')
        except (OSError, ValueError):
            if kind != 'new' or name in include:
                raise ValueError('A selected change is protected, linked or not a portable file.') from None
            skipped += 1
            continue
        if kind == 'new':
            choices.append({'name': name, 'bytes': info.st_size})
            if name not in include:
                continue
        raw = b''
        if kind != 'delete':
            with path.open('rb') as stream:
                raw = stream.read(MAX_BYTES-size+1)
            size += len(raw)
            if size > MAX_BYTES:
                raise ValueError('Selected file contents exceed 5 MiB.')
            check_private(raw)
        files.append(dict(name=name, kind=kind, data=base64.b64encode(raw).decode('ascii'),
                          executable=name in executable if os.name == 'nt' else bool(info and info.st_mode & 0o111)))
    return dict(repo=repo, files=files), choices, skipped


def folded(name):
    return unicodedata.normalize('NFC', name).casefold()


def validate(root, packet):
    if repository(root) != packet['repo']:
        raise ValueError('The destination must have the same Git origin and HEAD commit.')
    if changes(root):
        raise ValueError('Choose a clean destination checkout. Local changes were left untouched.')
    names, regular, size = {}, set(), 0

    def register(name):
        path = ''
        for part in name.split('/'):
            path = (path+'/' if path else '')+part
            if names.setdefault(folded(path), path) != path:
                raise ValueError('Paths collide on a case-insensitive filesystem.')

    for row in git(root, 'ls-tree', '-rz', 'HEAD').split('\0'):
        if row:
            header, name = row.split('\t', 1)
            if not header.startswith(('100644 ', '100755 ')):
                raise ValueError('Use a project without linked files or Git submodules for this move.')
            register(name)
            regular.add(name)
    files = packet['files']
    if not isinstance(files, list) or len(files) > MAX_FILES:
        raise ValueError('Too many changes.')
    checked = {}
    for item in files:
        name, kind = item['name'], item['kind']
        parts = portable(name)
        if (name in checked or kind not in ('new', 'edit', 'delete') or (kind == 'new') == (name in regular)
                or type(item['executable']) is not bool):
            raise ValueError('File list differs from the Git base.')
        if kind == 'new' and folded(name) in names:
            raise ValueError('New file collides with an existing path.')
        register(name)
        raw = base64.b64decode(item['data'], validate=True)
        size += len(raw)
        if size > MAX_BYTES or (kind == 'delete' and raw):
            raise ValueError('Invalid change size.')
        check_private(raw)
        checked[name] = (parts, None if kind == 'delete' else raw, item['executable'])
    leaves = regular | checked.keys()
    for parts, _, _ in checked.values():
        if any('/'.join(parts[:n]) in leaves for n in range(1, len(parts))):
            raise ValueError('A file cannot replace a directory or its parent.')
    return checked


def worktree(picker, root, transfer, packet):
    if not re.fullmatch('[0-9a-f]{32}', transfer):
        raise ValueError('Invalid transfer.')
    checked = validate(root, packet)
    parent = root.parent
    if parent.name != '_worktrees':
        parent = parent/'_worktrees'
    label = re.sub(r'[^\w-]+', '-', root.name).strip('-')[:36] or 'project'
    dest = parent/(label+'-move-'+transfer[:12])
    base = next((p for p in picker.bases.values() if parent.parent.is_relative_to(p)), None)
    if not base:
        raise ValueError('The destination needs a shared workspace containing the adjacent _worktrees folder.')
    picker.browse(base, list(parent.parent.relative_to(base).parts))
    parent.mkdir(exist_ok=True)
    picker.allowed(parent)
    if dest.exists() or dest.is_symlink():
        raise ValueError('The incoming worktree already exists. No files were overwritten.')
    git(root, 'worktree', 'add', '--quiet', '--detach', '--no-checkout', str(dest), packet['repo']['base'])
    picker.allowed(dest)
    git(dest, 'read-tree', 'HEAD')
    git(dest, 'checkout-index', '--all')
    for parts, raw, executable in checked.values():
        path = dest.joinpath(*parts)
        for depth in range(1, len(parts)):
            dest.joinpath(*parts[:depth]).mkdir(exist_ok=True)
            web_projects.resolve_inside(dest, parts[:depth])
        if path.exists():
            path = web_projects.resolve_inside(dest, parts, file=True)
            if path.stat().st_nlink != 1:
                raise ValueError('Refusing a linked file.')
            path.unlink()
        if raw is not None:
            with path.open('xb') as stream:
                stream.write(raw)
            if executable and os.name != 'nt':
                path.chmod(0o755)
    verify(dest, packet)
    return dest


def verify(dest, packet):
    paths = {item['name'] for item in packet['files']}
    if repository(dest) != packet['repo'] or not changes(dest).keys() <= paths:
        raise ValueError('The prepared worktree changed.')
    for item in packet['files']:
        parts = portable(item['name'])
        if item['kind'] == 'delete':
            if dest.joinpath(*parts).exists():
                raise ValueError('The prepared deletion changed.')
        else:
            path = web_projects.resolve_inside(dest, parts, file=True)
            with path.open('rb') as stream:
                if stream.read(MAX_BYTES+1) != base64.b64decode(item['data'], validate=True):
                    raise ValueError('The prepared file changed.')
