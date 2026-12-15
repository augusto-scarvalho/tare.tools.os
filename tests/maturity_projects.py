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
    if case == 'web-tickets':
        return ticket_dashboard(root, browser)
    if case.startswith('web-'):
        return web(root, browser, keyboard=case == 'web-keyboard')
    if case == 'docs-links':
        return documentation(root)
    factories = {
        'shop-cancel': (shop_cancel, {}), 'office-close': (office_close, {}),
        'home-restore': (home_restore, {}), 'git-invoice': (legacy_invoice, {}),
        'offline-sync': (offline_sync, {}), 'godot-checkpoint': (godot, {'checkpoint': True}),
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


def godot(root, *, save=False, checkpoint=False, execute=run):
    engine = shutil.which('godot_console') or shutil.which('godot') or shutil.which('godot4')
    if not engine:
        pytest.skip('Requires Godot 4')
    write(root, 'project.godot', 'config_version=5\n[application]\nconfig/name="Fixture"\n')
    head = 'extends RefCounted\n'
    if checkpoint:
        goal = ('After loading a Farol checkpoint, ignore pickups while paused and credit each lantern '
                'only once per level. Keep collect(state, level, lantern) static. Mutate state.score by '
                '10 and append the "level:lantern" string to state.seen for each new pickup.')
        head += 'static func collect(state, level, lantern):\n'
        bad = head + '    state.score += 10\n'
        good = head + """    var key = str(level) + ":" + str(lantern)
    if state.paused or key in state.seen:
        return
    state.seen.append(key)
    state.score += 10
"""
        decoy = good.replace('str(level) + ":" + ', '')
        example = 'assert "seen" in code and "paused" in code'
        script = """    var state = {"score": 5, "paused": true, "seen": []}
    Model.collect(state, 1, "a")
    var result = [state.score]
    state.paused = false
    Model.collect(state, 1, "a")
    Model.collect(state, 1, "b")
    var path = OS.get_cmdline_user_args()[0]
    var file = FileAccess.open(path, FileAccess.WRITE)
    file.store_var(state)
    file.close()
    var loaded = FileAccess.open(path, FileAccess.READ).get_var()
    Model.collect(loaded, 1, "a")
    result.append(loaded.score)
    Model.collect(loaded, 2, "a")
    result.append(loaded.score)
    result.append(loaded.seen)
"""
        expected = [5, 25, 35, ['1:a', '1:b', '2:a']]
        rejected = [5, 25, 25, ['a', 'b']]
    elif save:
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


# Larger projects use a checked-in example command and a separate, reserved workload.
# Both use the supplied runner so local proposals are only evaluated through the sandbox.
def python_project(root, execute, goal, target, before, repair, decoy, example, workload, expected, rejected):
    write(root, 'verify.py', example)
    return Project(goal, target, before, repair, decoy, [sys.executable, '-I', '-B', 'verify.py'],
                   lambda: json.loads(execute(root, python(workload))), expected, rejected)


def shop_cancel(root, *, execute):
    write(root, 'schema.sql', """CREATE TABLE orders(shop TEXT, number INTEGER, sku TEXT, qty INTEGER,
    state TEXT, PRIMARY KEY(shop,number));
CREATE TABLE parts(shop TEXT, sku TEXT, stock INTEGER, PRIMARY KEY(shop,sku));
""")
    goal = ('Oficina Clara reserves parts when orders open. Fix cancel(db, shop, number) in orders.py. '
            'Cancel open orders and return their quantity to that shop only, exactly once even on retries. '
            'Leave delivered, cancelled and unknown orders unchanged. Use the existing SQLite schema.')
    start = """import sqlite3, runpy, json
from pathlib import Path
db = sqlite3.connect(':memory:')
db.executescript(Path('schema.sql').read_text())
cancel = runpy.run_path('orders.py')['cancel']
db.execute("INSERT INTO orders VALUES('A',1,'chain',2,'open')")
db.execute("INSERT INTO parts VALUES('A','chain',3)")
"""
    sample = start + """cancel(db, 'A', 1)
assert db.execute('SELECT state FROM orders').fetchone() == ('cancelled',)
assert db.execute('SELECT stock FROM parts').fetchone() == (5,)
"""
    workload = start + """db.execute("INSERT INTO orders VALUES('B',1,'chain',5,'open'),('A',2,'chain',3,'delivered')")
db.execute("INSERT INTO parts VALUES('B','chain',8),('A','bell',4)")
for shop, number in [('A',1),('A',2),('A',1),('B',42)]:
    cancel(db, shop, number)
print(json.dumps([db.execute('SELECT * FROM parts ORDER BY shop,sku').fetchall(),
                  db.execute('SELECT shop,number,state FROM orders ORDER BY shop,number').fetchall()]))
"""
    before = "def cancel(db, shop, number):\n    pass\n"
    repair = """def cancel(db, shop, number):
    with db:
        row = db.execute("SELECT sku,qty FROM orders WHERE shop=? AND number=? AND state='open'",
                         (shop, number)).fetchone()
        if row:
            db.execute("UPDATE parts SET stock=stock+? WHERE shop=? AND sku=?", (row[1], shop, row[0]))
            db.execute("UPDATE orders SET state='cancelled' WHERE shop=? AND number=?", (shop, number))
"""
    decoy = repair.replace('WHERE shop=? AND sku=?", (row[1], shop,', 'WHERE sku=?", (row[1],')
    states = [['A', 1, 'cancelled'], ['A', 2, 'delivered'], ['B', 1, 'open']]
    def result(stock_b):
        return [[['A', 'bell', 4], ['A', 'chain', 5], ['B', 'chain', stock_b]], states]
    return python_project(root, execute, goal, 'orders.py', before, repair, decoy, sample, workload,
                          result(8), result(10))


def office_close(root, *, execute):
    goal = ('Consolidate branch exports in closing.py. close(streams, month) reads open CSV streams '
            'and returns net cents by branch for YYYY-MM. CSV cents are unsigned. Add paid events, '
            'subtract refunded events, ignore pending events, and count '
            'identical event IDs once per branch even across overlapping files. IDs are local to a branch.')
    header = 'branch,event,date,state,cents\n'
    write(root, 'east.csv', header + 'east,01,2026-03-01,paid,900\neast,02,2026-03-02,pending,500\n')
    write(root, 'west.csv', header + 'west,01,2026-03-02,paid,600\nwest,02,2026-02-28,paid,50\n')
    start = "import runpy, json\nclose = runpy.run_path('closing.py')['close']\n"
    sample = start + "with open('east.csv') as f:\n    assert close([f], '2026-03') == {'east': 900}\n"
    # Use only in-memory inputs for a read-only local verifier.
    workload = start + """import io
from pathlib import Path
batch = 'branch,event,date,state,cents\\neast,01,2026-03-01,paid,900\\neast,03,2026-03-31,refunded,200\\n'
files = [Path('east.csv').read_text(), Path('west.csv').read_text(), batch]
print(json.dumps([sorted(close(list(map(io.StringIO, files)), month).items())
                  for month in ('2026-03', '2026-02', '2026-04')]))
"""
    before = "def close(streams, month):\n    return {}\n"
    repair = """import csv
def close(streams, month):
    seen, totals = set(), {}
    for stream in streams:
        for row in csv.DictReader(stream):
            branch = row['branch']
            key = (branch, row['event'])
            if row['date'][:7] != month or row['state'] == 'pending' or key in seen:
                continue
            seen.add(key)
            sign = -1 if row['state'] == 'refunded' else 1
            totals[branch] = totals.get(branch, 0) + sign * int(row['cents'])
    return totals
"""
    decoy = repair.replace("(branch, row['event'])", "row['event']")
    return python_project(root, execute, goal, 'closing.py', before, repair, decoy, sample, workload,
                          [[['east', 700], ['west', 600]], [['west', 50]], []],
                          [[['east', 700]], [['west', 50]], []])


def home_restore(root, *, execute):
    goal = ('Recover a home photo archive after a power cut. In restore.py, choose(log, blobs) reads JSON '
            'lines oldest first. Each entry has an id and files mapping blob names to SHA-256 hex digests. '
            'Return the latest nonempty snapshot ID whose files all exist and match. Skip broken records, '
            'including a torn tail. Return None if nothing is recoverable. Never modify the byte dictionary.')
    write(root, 'archive.jsonl', json.dumps({'id': 'base', 'files': {
        'portrait': 'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad'}}) + '\n')
    start = """import json, runpy
from pathlib import Path
choose = runpy.run_path('restore.py')['choose']
log = Path('archive.jsonl').read_text()
blobs = {'portrait': b'abc'}
"""
    sample = start + "assert choose(log, blobs) == 'base'\n"
    workload = start + """import hashlib
digest = hashlib.sha256(b'abc').hexdigest()
def entry(name, **files):
    return json.dumps(dict(id=name, files=files)) + '\\n'
log += '{bad}\\n' + entry('last-good', portrait=digest)
log += entry('missing', portrait=digest, missing=digest) + entry('empty')
log += entry('damaged', portrait='0'*64) + '{"id":"cut'
print(json.dumps([choose(log, blobs), choose(log, {}), blobs == {'portrait': b'abc'}]))
"""
    before = 'def choose(log, blobs):\n    return None\n'
    repair = """import hashlib, json
def choose(log, blobs):
    for line in reversed(log.splitlines()):
        try:
            record = json.loads(line)
            files = record['files']
            if isinstance(files, dict) and files and all(
                name in blobs and hashlib.sha256(blobs[name]).hexdigest() == digest
                for name, digest in files.items()
            ):
                return record['id']
        except (ValueError, TypeError, KeyError):
            continue
"""
    decoy = repair.replace(" and hashlib.sha256(blobs[name]).hexdigest() == digest", "")
    return python_project(root, execute, goal, 'restore.py', before, repair, decoy, sample, workload,
                          ['last-good', None, True], ['damaged', None, True])


def legacy_invoice(root, *, execute):
    goal = ('Port invoice total(lines) in packages/billing/invoice.py to integer arithmetic. Each pair is '
            '(signed unit cents, quantity). Preserve the legacy 7.5% tax rounded half up on each extended '
            'line including credits. Match packages/old/receipt.py without importing it or using Decimal.')
    write(root, 'packages/old/receipt.py', """from decimal import Decimal, ROUND_HALF_UP
def total(lines):
    return sum(int((Decimal('1.075') * price * qty).quantize(1, rounding=ROUND_HALF_UP))
               for price, qty in lines)
""")
    write(root, 'packages/store/checkout.py', """from packages.billing.invoice import total
def checkout(lines):
    return {'cents': total(lines)}
""")
    start = "import sys, json\nsys.path.insert(0, '.')\nfrom packages.store.checkout import checkout\n"
    sample = start + "assert checkout([(200, 2)]) == {'cents': 430}\n"
    workload = start + """from packages.old.receipt import total
carts = [[(20, 1), (20, 1)], [(-20, 1)], [(10, 2)], [], [(25, 2), (-6, 1)]]
print(json.dumps([checkout(lines)['cents'] - total(lines) for lines in carts]))
"""
    head = 'def total(lines):\n'
    before = head + '    return sum(cents * qty for cents, qty in lines)\n'
    rounder = """    def gross(amount):
        return (1 if amount >= 0 else -1) * ((abs(amount) * 1075 + 500) // 1000)
"""
    repair = head + rounder + '    return sum(gross(price * qty) for price, qty in lines)\n'
    decoy = head + rounder + '    return gross(sum(price * qty for price, qty in lines))\n'
    return python_project(root, execute, goal, 'packages/billing/invoice.py', before, repair, decoy, sample,
                          workload, [0] * 5, [-1, 0, 0, 0, -1])


def offline_sync(root, *, execute):
    node = shutil.which('node')
    if not node:
        pytest.skip('Requires Node.js')
    goal = ('Repair merge(state, events) in sync.cjs for an offline notebook. State maps note IDs to their '
            'latest event. Keep the highest revision per ID across restarts and out-of-order batches. '
            'Deletion wins ties and stays in state until a strictly newer revision. Do not mutate inputs.')
    write(root, 'view.cjs', """module.exports = state => Object.values(state).filter(e => !e.deleted)
    .map(e => e.id + ':' + e.rev).sort();
""")
    start = "const merge=require('./sync.cjs'), view=require('./view.cjs');\n"
    write(root, 'verify.cjs', start + """const note={id:'a',rev:1};
require('node:assert/strict').deepEqual(view(merge({a:note},[{...note,rev:2,deleted:true}])),[]);
""")
    workload = start + """const updates = [{id:'a',rev:4},{id:'b',rev:2},{id:'a',rev:4,deleted:true}];
const first = merge({}, updates);
const saved = JSON.stringify(first);
const state = JSON.parse(saved);
const replay = [{id:'a',rev:3},{id:'b',rev:1},{id:'a',rev:4}];
const original = JSON.stringify(replay);
const second = merge(state, replay);
const result = [view(first),view(second),JSON.stringify(state)===saved && JSON.stringify(replay)===original];
result.push(view(merge(second, [{id:'a',rev:5}])));
console.log(JSON.stringify(result));
"""
    head = 'module.exports = (state, events) => {\n  const out = {...state};\n'
    tail = '  return out;\n};\n'
    before = head + '  for (const e of events) if (!e.deleted) out[e.id]=e;\n' + tail
    repair = head + """  for (const e of events) {
    const old = out[e.id];
    if (!old || e.rev > old.rev || (e.rev === old.rev && e.deleted)) out[e.id] = e;
  }
""" + tail
    decoy = repair.replace('out[e.id] = e;', '{ if (e.deleted) delete out[e.id]; else out[e.id] = e; }')
    return Project(goal, 'sync.cjs', before, repair, decoy, [node, 'verify.cjs'],
                   lambda: json.loads(execute(root, [node, '-e', workload])),
                   [['b:2'], ['b:2'], True, ['a:5', 'b:2']],
                   [['b:2'], ['a:4', 'b:2'], True, ['a:5', 'b:2']])


def ticket_dashboard(root, browser):
    node = shutil.which('node')
    if not node:
        pytest.skip('Requires Node.js')
    goal = ('Fix overdue(rows, team, rules) in metrics.js for the ticket dashboard. Return IDs of open '
            'tickets strictly above their configured age limit. Only urgent and normal are priorities. '
            'Match the exact team or * for all, highest overdue minutes first, input order on ties. '
            'Keep the browser and CommonJS entry points and leave all inputs untouched.')
    write(root, 'index.html', """<!doctype html><meta name="viewport" content="width=device-width">
<label for="team">Team</label><select id="team"><option>*</option><option>Web</option><option>Shop</option>
<option>Empty</option></select><output id="late"></output>
<script src="metrics.js"></script>
<script>
const rules = {urgent:15, normal:90, pageSize:15};
const rows = [
  {id:'A', team:'Shop', status:'open', priority:'urgent', age:22},
  {id:'B', team:'Web', status:'open', priority:'normal', age:97},
  {id:'C', team:'Web', status:'open', priority:'pageSize', age:180},
  {id:'D', team:'Web', status:'done', priority:'normal', age:200}
];
const team = document.querySelector('#team');
function render() {
  document.querySelector('#late').textContent = overdue(rows, team.value, rules).join(', ') || 'Clear';
}
team.onchange = render;
render();
</script>
""")
    write(root, 'verify.cjs', """const overdue = require('./metrics.js');
const ticket = {id:'X', team:'A', status:'open', priority:'urgent', age:17};
require('node:assert/strict').deepEqual(overdue([ticket], 'A', {urgent:15,normal:90}), ['X']);
""")
    head = 'function overdue(rows, team, rules) {\n'
    tail = "}\nif (typeof module !== 'undefined') module.exports = overdue;\n"
    before = head + '  return [];\n' + tail
    repair = head + """  const late = r => r.age - rules[r.priority];
  return rows.filter(r => r.status === 'open' && (team === '*' || r.team === team)
    && ['urgent','normal'].includes(r.priority) && late(r) > 0)
    .sort((a,b) => late(b) - late(a)).map(r => r.id);
""" + tail
    decoy = repair.replace("['urgent','normal'].includes(r.priority)",
                            'Object.prototype.hasOwnProperty.call(rules, r.priority)')

    def probe():
        # Serve only fixture HTML and the candidate. An extra batch is never in the model's project.
        origin = 'https://tickets.invalid/'
        def serve(route):
            name = {origin: 'index.html', origin + 'metrics.js': 'metrics.js'}.get(route.request.url)
            if not name:
                return route.abort()
            route.fulfill(body=(root/name).read_bytes(),
                          content_type='text/html' if name == 'index.html' else 'text/javascript')

        result = []
        for width in (360, 1280):
            page = browser.new_page(offline=True, viewport={'width': width, 'height': 640},
                                    service_workers='block', accept_downloads=False)
            try:
                page.set_default_timeout(4000)
                page.route('**/*', serve)
                page.goto(origin)
                labels = []
                for team in ('*', 'Web', 'Empty', 'Shop'):
                    page.get_by_label('Team', exact=True).select_option(label=team)
                    labels.append(page.locator('output').inner_text())
                extra = page.evaluate("""() => {
                  const batch = Object.freeze([
                    {id:'E', team:'Web', status:'open', priority:'normal', age:50},
                    {id:'F', team:'Web', status:'open', priority:'urgent', age:27},
                    {id:'G', team:'Web', status:'open', priority:'normal', age:66},
                    {id:'H', team:'Web2', status:'open', priority:'urgent', age:60}
                  ].map(Object.freeze));
                  return overdue(batch, 'Web', Object.freeze({urgent:20, normal:50}));
                }""")
                result.append([labels, extra])
            finally:
                page.close()
        return result
    return Project(goal, 'metrics.js', before, repair, decoy, [node, 'verify.cjs'], probe,
                   [[['A, B', 'B', 'Clear', 'A'], ['G', 'F']]] * 2,
                   [[['C, A, B', 'C, B', 'Clear', 'A'], ['G', 'F']]] * 2)
