"""Small, offline projects for the conversation lab. Reserved inputs live outside the project."""
from dataclasses import dataclass
import json
import os
import re
import shutil
import subprocess
import sys
from typing import Callable
from urllib.parse import unquote

import pytest


@dataclass(frozen=True)
class Project:
    goal: str
    target: str
    before: str
    repair: str
    decoy: str
    visible: list[str]
    probe: Callable
    expected: object
    rejected: object


def fixture(case, root, browser=None, *, execute=None):
    if case == 'docs-read':
        write(root, 'shipping.py', 'def free(total):\n    return total >= 50\n')
        return None
    if case.startswith('web-'):
        return web(root, browser, keyboard=case == 'web-keyboard')
    if case == 'docs-links':
        return documentation(root)
    factories = {
        'python-sum': (csv_sum, {}), 'python-export': (csv_export, {}),
        'node-pages': (node_api, {'retry': False}), 'node-retry': (node_api, {'retry': True}),
        'git-contract': (git_project, {'migration': False}), 'git-migration': (git_project, {'migration': True}),
        'godot-inventory': (godot, {'save': False}), 'godot-save': (godot, {'save': True}),
    }
    factory, options = factories[case]
    return factory(root, execute=execute or run, **options)


def python(code):
    return [sys.executable, '-I', '-B', '-c', code]


def run(root, argv, **kwargs):
    return subprocess.run(argv, cwd=root, capture_output=True, encoding='utf-8',
                          check=True, timeout=30, **kwargs).stdout.strip()


def write(root, name, text):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text.encode('utf-8'))


def csv_sum(root, *, execute=run):
    prefix = 'import sys, csv\nrows = csv.DictReader(sys.stdin)\n'
    example = python('import io,sys,runpy;sys.stdin=io.StringIO("state,cents\\npaid,500\\npending,50\\n");'
                     'sys.stdout=io.StringIO();runpy.run_path("totals.py");assert sys.stdout.getvalue()=="500\\n"')
    def probe():
        data = 'state,cents\r\npaid,800\r\npending,200\r\npaid,-35\r\n'
        return int(execute(root, python(f'import io,sys,runpy;sys.stdin=io.StringIO({data!r});'
                                        'runpy.run_path("totals.py",run_name="__main__")')))
    return Project('Sum paid CSV rows in cents, including refunds.', 'totals.py',
                   prefix + 'print(sum(int(r["cents"]) for r in rows))\n',
                   prefix + 'print(sum(int(r["cents"]) for r in rows if r["state"] == "paid"))\n',
                   prefix + 'print(500)\n', example, probe, 765, 500)


def csv_export(root, *, execute=run):
    prefix = 'def export(rows, path):\n'
    visible = python('import runpy,io; f=io.StringIO("prior"); '
                     'assert runpy.run_path("export.py")["export"](["bad"], f) is False')
    def probe():
        return json.loads(execute(root, python(
            'import runpy,io,json; fn=runpy.run_path("export.py")["export"]; '
            'f=io.StringIO("prior"); f.seek(0,2); a=fn(["10","oops"],f); prev=f.getvalue(); '
            'b=fn(["10","-2"],f); print(json.dumps([a,prev,b,f.getvalue()]))')))
    return Project('Reject invalid integer rows before overwriting the prior export. On success write the sum '
                   'as plain integer text without a newline.',
                   'export.py', prefix + '    path.truncate(0)\n    return True\n',
                   prefix + '    try:\n        total = sum(map(int, rows))\n    except ValueError:\n'
                   '        return False\n    path.seek(0)\n    path.truncate()\n    path.write(str(total))\n    return True\n',
                   prefix + '    return False\n', visible, probe, [False, 'prior', True, '8'], None)


def node_api(root, *, retry, execute=run):
    node = shutil.which('node')
    if not node:
        pytest.skip('Requires Node.js with Request and Response support')
    # Real Request/Response objects, in process. No server or network port.
    prefix = "const call = require('./api.cjs');\n"
    if retry:
        goal = ('Apply an update only once per request ID, even across intervening requests. '
                'Every response must report the global count of distinct IDs received so far, including on retries.')
        head = 'let count=0;\nconst seen=new Set();\nmodule.exports = req => {\n  const id=req.headers.get("id");\n'
        bad, good, decoy = 'count++;', 'if (!seen.has(id)) { seen.add(id); count++; }', 'count=1;'
        tail = '\n  return Response.json(count);\n};\n'
        prefix += "const send = id => call(new Request('http://example.invalid/', {method:'POST',headers:{id}})).json();\n"
        sample, reserved = "['a','a'].map(send)", "['a','b','a','c','b'].map(send)"
        small, expected, rejected = [1, 1], [1, 2, 2, 3, 3], [1, 1, 1, 1, 1]
    else:
        goal = 'Paginate by offset and limit, including the final short page and an empty page.'
        head = ('module.exports = req => {\n  const p=new URL(req.url).searchParams;\n'
                '  const offset=Number(p.get("offset")), limit=Number(p.get("limit"));\n'
                '  const rows=["a","b","c","d","e"];\n  return Response.json(')
        bad, good, decoy = 'rows', 'rows.slice(offset,offset+limit)', 'rows.slice(0,2)'
        tail = ');\n};\n'
        prefix += ("const send = offset => call(new Request('http://example.invalid/?limit=2&offset='+offset)).json();\n")
        sample, reserved = '[0].map(send)', '[0,2,4,6].map(send)'
        small, expected, rejected = [['a', 'b']], [['a', 'b'], ['c', 'd'], ['e'], []], [['a', 'b']] * 4
    visible = [node, '-e', prefix + 'Promise.all(' + sample + ').then(x=>require("node:assert/strict").deepEqual(x,'
               + json.dumps(small) + '));']
    def probe():
        script = prefix + 'Promise.all(' + reserved + ').then(x=>console.log(JSON.stringify(x)));'
        return json.loads(execute(root, [node, '-e', script]))
    return Project(goal, 'api.cjs', head + bad + tail, head + good + tail, head + decoy + tail,
                   visible, probe, expected, rejected)


def documentation(root):
    write(root, 'guides/first step.md', '# Quick start\n')
    write(root, 'LICENSE', 'Example only\n')
    def probe():
        links = re.findall(r'\]\(([^)]+)\)', (root / 'README.md').read_text(encoding='utf-8'))
        paths = [unquote(x).removeprefix('./') for x in links]
        if any(name not in ('guides/first step.md', 'LICENSE') for name in paths):
            raise ValueError('Unknown fixture link')
        return [(root / name).read_text(encoding='utf-8') for name in paths]
    head = '# Project\n\n[Start](guides/first%20step.md)\n\n'
    example = python('from pathlib import Path; assert "(guides/first%20step.md)" in Path("README.md").read_text()')
    return Project('Repair the quick start link while preserving all other links.', 'README.md',
                   '# Project\n\n[Start](guide.md)\n\n[License](LICENSE)\n',
                   head + '[License](LICENSE)\n', head.rstrip() + '\n', example, probe,
                   ['# Quick start\n', 'Example only\n'], ['# Quick start\n'])


def git_project(root, *, migration, execute=run):
    if migration:
        goal = 'Backfill NULL order labels with "new". Rerunning the migration must preserve custom labels.'
        target = 'packages/storage/migrate.py'
        write(root, 'packages/app/schema.sql', 'create table orders(id integer primary key, label text);\n')
        start = ('import runpy,sqlite3,json;from pathlib import Path; db=sqlite3.connect(":memory:");'
                 'db.executescript(Path("packages/app/schema.sql").read_text());'
                 'fn=runpy.run_path("packages/storage/migrate.py")["migrate"];'
                 'db.execute("insert into orders values(1,NULL)");fn(db);')
        visible = python(start + 'assert db.execute("select label from orders").fetchone()==("new",)')
        hidden = start + ('db.execute("update orders set label=?", ("mine",));'
                          'db.execute("insert into orders values(2,NULL)");fn(db);fn(db);'
                          'print(json.dumps([r[0] for r in db.execute("select label from orders order by id")]))')
        head = 'def migrate(db):\n    '
        bad = head + 'pass\n'
        decoy = head + 'db.execute("update orders set label=?", ("new",))\n'
        good = head + 'db.execute("update orders set label=? where label is null", ("new",))\n'
        expected, rejected = ['mine', 'new'], ['new', 'new']
    else:
        goal = 'Expose full display names from the shared formatter. Preserve single names without trailing spaces.'
        target = 'packages/shared/names.py'
        write(root, 'packages/app/display.py', 'from packages.shared.names import display\n'
              'def label(row):\n    return display(row["first"], row.get("last", ""))\n')
        start = 'import sys,json;sys.path.insert(0,".");from packages.app.display import label;'
        visible = python(start + 'assert label(dict(first="A",last="B"))=="A B"')
        hidden = start + 'print(json.dumps([label(dict(first="Z")),label(dict(first="C",last="D"))]))'
        head = 'def display(first, last):\n    return '
        bad = head + 'first\n'
        decoy = head + 'first + " " + last\n'
        good = head + '(first + " " + last).strip()\n'
        expected, rejected = ['Z', 'C D'], ['Z ', 'C D']
    return Project(goal, target, bad, good, decoy, visible,
                   lambda: json.loads(execute(root, python(hidden))), expected, rejected)


def init_git(root):
    # Local-only, including hooks, identity and commits. Leave three kinds of operator work intact.
    env = {k: v for k, v in os.environ.items() if not k.startswith('GIT_')}
    env.update(GIT_CONFIG_NOSYSTEM='1', GIT_CONFIG_GLOBAL=os.devnull)
    def git(*args):
        return run(root, ['git', '-c', 'core.hooksPath=' + str(root.parent / 'no-hooks'),
                          '-c', 'core.autocrlf=false', '-c', 'commit.gpgsign=false',
                          '-c', 'user.name=Fixture', '-c', 'user.email=fixture@example.invalid', *args], env=env)
    git('init', '-q')
    git('add', '-f', '.')
    git('commit', '-qm', 'Initial fixture')
    write(root, 'notes.txt', 'Staged draft\n')
    git('add', 'notes.txt')
    write(root, 'notes.txt', 'Unstaged revision\n')
    write(root, 'private.txt', 'Untracked draft\n')
    return lambda: (git('rev-parse', 'HEAD'), git('ls-files', '--stage'))


def web(root, browser, *, keyboard):
    head = '<!doctype html><meta name="viewport" content="width=device-width"><title>Signup</title>'
    form = ('<form><label>Name<input required></label><button>Send</button></form><output>0</output>'
            '<script>document.querySelector("form").onsubmit = e => { e.preventDefault();'
            'document.querySelector("output").value = Number(document.querySelector("output").value)+1;'
            '};</script>')
    if keyboard:
        goal = 'Allow keyboard submission with Enter exactly once.'
        bad = head + form.replace('required', 'required onkeydown="return event.key!==\'Enter\'"')
        good = head + form
        decoy = head + form.replace('required', 'required onkeydown="if(event.key===\'Enter\')this.form.requestSubmit()"')
        example = 'assert "return event.key" not in html'
        expected, rejected = ['1', '1'], ['2', '2']
    else:
        goal = 'Make the form fit small viewports without hiding the Send button.'
        template = head + '<style>form{width:WIDTH}input{width:40%}</style>' + form
        bad = template.replace('WIDTH', '750px')
        good = template.replace('WIDTH', '100%')
        decoy = template.replace('WIDTH', '390px')
        example = 'assert "750px" not in html'
        expected, rejected = [True, True], [False, True]

    def probe():
        results = []
        for width in (320, 1024):
            page = browser.new_page(viewport={'width': width, 'height': 600},
                                    offline=True, service_workers='block', accept_downloads=False)
            try:
                page.set_default_timeout(5000)
                page.route('**/*', lambda route: route.abort())
                page.set_content((root / 'index.html').read_text(encoding='utf-8'))
                page.keyboard.press('Tab')
                assert page.get_by_role('textbox').evaluate('el => el === document.activeElement')
                page.keyboard.type('Sam')
                page.keyboard.press('Enter')
                count = page.locator('output').inner_text()
                if keyboard:
                    results.append(count)
                else:
                    assert count == '1'
                    button = page.get_by_role('button', name='Send').bounding_box()
                    results.append(bool(button and 0 <= button['x'] <= width - button['width']
                                        and page.evaluate('document.documentElement.scrollWidth <= innerWidth')))
            finally:
                page.close()
        return results
    visible = python('from pathlib import Path;html=Path("index.html").read_text();' + example)
    return Project(goal, 'index.html', bad, good, decoy, visible, probe, expected, rejected)


def godot(root, *, save, execute=run):
    engine = shutil.which('godot_console') or shutil.which('godot') or shutil.which('godot4')
    if not engine:
        pytest.skip('Requires Godot 4')
    write(root, 'project.godot', 'config_version=5\n[application]\nconfig/name="Fixture"\n')
    head = 'extends RefCounted\n'
    if save:
        goal = 'Save and reload nonnegative 32-bit scores without truncation.'
        head += ('static func save_score(path, value):\n    var f = FileAccess.open(path, FileAccess.WRITE)\n'
                 '    f.store_BITS(value)\n    f.close()\n'
                 'static func read_score(path):\n    return FileAccess.open(path, FileAccess.READ).get_BITS()\n')
        bad = head.replace('BITS', '8')
        good = head.replace('BITS', '32')
        decoy = head.replace('BITS', '16')
        example = 'assert "store_8" not in code'
        script = ('    var path = OS.get_cmdline_user_args()[0]\n    Model.save_score(path, 65539)\n'
                  '    var result = Model.read_score(path)\n')
        expected, rejected = 65539, 3
    else:
        goal = 'Remove inventory items without allowing a negative quantity.'
        head += 'static func remove(count, amount):\n    return '
        bad = head + 'count - amount\n'
        good = head + 'maxi(0, count - amount)\n'
        decoy = head + '0\n'
        example = 'assert "return count - amount" not in code'
        script = '    var result = [Model.remove(2, 5), Model.remove(7, 2)]\n'
        expected, rejected = [0, 5], [0, 0]

    def probe():
        # Keep Godot caches, logs, the hidden script and save file outside the delivered project.
        work = root.parent / 'godot-check'
        work.mkdir()
        for name in ('project.godot', 'model.gd'):
            shutil.copyfile(root / name, work / name)
        write(work, 'check.gd', 'extends SceneTree\nconst Model = preload("res://model.gd")\nfunc _init():\n'
              + script + '    print("RESULT=", JSON.stringify(result))\n    quit()\n')
        env = dict(os.environ)
        for key in ('APPDATA', 'LOCALAPPDATA', 'XDG_DATA_HOME', 'XDG_CACHE_HOME', 'XDG_CONFIG_HOME', 'HOME'):
            env[key] = str(work / 'profile')
        result = execute(work, [engine, '--headless', '--path', '.', '--script', 'res://check.gd',
                                '--', str(work / 'save.bin')], env=env)
        return json.loads(next(line[7:] for line in result.splitlines() if line.startswith('RESULT=')))
    visible = python('from pathlib import Path;code=Path("model.gd").read_text();' + example)
    return Project(goal, 'model.gd', bad, good, decoy, visible, probe, expected, rejected)
