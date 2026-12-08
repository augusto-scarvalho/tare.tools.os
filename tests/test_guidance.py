"""/guidance: the owner's edits of tare's role guidance and choices about what each vendor CLI adds on its own."""
import asyncio
import json
from types import SimpleNamespace

import pytest
from textual.widgets import Button, OptionList, Static, TextArea

from relay import guidance, native_agent
from relay.console_guidance import GuidancePanel
from relay.native_console import WorkConsole
from test_native_agent import Client, deployment, setup, steps  # noqa: F401  (setup is a fixture)
from test_files_pane import line_color, theme_hex
from test_native_console import FakeBackend

IMPLEMENTER = 'role#role/implementer#system'
EMAIL = 'vendor#cli://claude#context:userEmail'
DATE = 'vendor#cli://claude#attachment:date'


async def highlight(pilot, panel, options, key):
    """Highlight a text and wait until the panel shows it: the panel handles the highlight a moment later, and on a
    busy CI runner one pause was not always enough (the guidance test failed that way on main, 2026-11-12)."""
    options.highlighted = options.get_option_index(key)
    for _ in range(50):
        await pilot.pause()
        if panel.current == key:
            return
    raise AssertionError(f'the panel never showed {key}')


def reading(date="Today's date is <date>.", extra=(), agy_tool='Manage background tasks.'):
    """What compute_plane.vendor_guidance.read returns, for three CLIs (texts already with placeholders)."""
    return {'cli://claude': {'cli': 'Claude Code', 'cli_version': '2.1.322', 'note': 'Read on this machine.',
                             'items': [
        {'id': 'system:2', 'title': 'System text: You are a Claude agent.', 'sent_as': 'system block 2',
         'controls': (), 'text': 'You are a Claude agent.'},
        {'id': 'context:userEmail', 'title': 'Context block "userEmail"', 'sent_as': "user message before tare's records",
         'controls': ('remove',), 'text': "The user's email address is <account email>."},
        {'id': 'attachment:date', 'title': 'Attachment "date"', 'sent_as': "system message after tare's records",
         'controls': ('remove', 'replace'), 'text': date}, *extra]},
            'cli://codex': {'cli': 'Codex', 'cli_version': '0.166.0', 'note': 'Read with prompt-input.', 'items': [
        {'id': 'environment_context', 'title': 'Block <environment_context>', 'sent_as': 'user message',
         'controls': ('remove',), 'text': '<environment_context>\n  <cwd><working directory></cwd>'}]},
            'cli://agy': {'cli': 'AGY', 'cli_version': '1.5.22', 'note': 'Read on this machine.', 'items': [
        {'id': 'request:ADDITIONAL_METADATA', 'title': 'Block <ADDITIONAL_METADATA>', 'sent_as': 'user message',
         'controls': (), 'text': 'The current local time is: <local time>.'},
        {'id': 'tool:manage_task', 'title': 'Tool "manage_task"', 'sent_as': 'tool definition', 'controls': (),
         'text': agy_tool}]}}


def real_reading(claude_version='2.1.322'):
    """What compute_plane.vendor_guidance.read_real returns: one small real call for Claude Code only."""
    return {'cli://claude': {'cli': 'Claude Code', 'cli_version': claude_version, 'model': 'claude-haiku-5-5',
                             'note': 'Read on this machine.', 'usage': {'output_tokens': 4}, 'items': [
        {'id': 'context:userEmail', 'title': 'Context block "userEmail"', 'sent_as': "user message before tare's records",
         'controls': ('remove',), 'text': "The user's email address is <account email>.", 'local': 'same'},
        {'id': 'attachment:total_tokens_reminder', 'title': 'Attachment "total_tokens_reminder"',
         'sent_as': 'sent with the request; seen only in a real call', 'controls': ('remove', 'replace'),
         'text': '<total_tokens><tokens> tokens left</total_tokens>', 'local': 'absent'}]}}


def read_as(monkeypatch, value, real=None, calls=None, honours=True):
    """One TUI start's readings, from fixtures: never a CLI, never a real call. `real` is what a real reading
    returns per CLI (missing: it fails, as a spent quota does); `calls` collects the real readings made."""
    from compute_plane import vendor_guidance
    from relay import cli_discovery, turn_engine
    monkeypatch.setattr(cli_discovery, 'locate', lambda endpoint: f'C:/fixture/{endpoint[6:]}.exe')
    routes = {'claude-haiku-5-5-cli': 'claude-haiku-5-5', 'agy-cli': 'gemini-3.8-flash-high'}
    monkeypatch.setattr(turn_engine, 'available', lambda name, probe=True: (
        {'native_profile': {'model': routes[name]}, 'native_cli': {'executable': f'C:/fixture/{name}.exe'}}
        if name in routes else None, 'not installed'))

    def read(endpoint, executable, choices=None):  # with choices: the CLI leaves them out, unless it ignores them
        if isinstance(value.get(endpoint), Exception):
            raise value[endpoint]
        found = json.loads(json.dumps(value[endpoint]))
        found['items'] = [i for i in found['items'] if not (honours and i['id'] in (choices or {}))]
        return found

    def read_real(endpoint, executable, *, model):
        if calls is not None:
            calls.append((endpoint, model))
        if endpoint not in (real or {}):
            raise ValueError('You have hit your usage limit.')
        return json.loads(json.dumps(real[endpoint]))
    monkeypatch.setattr(vendor_guidance, 'read', read)
    monkeypatch.setattr(vendor_guidance, 'read_real', read_real)
    return guidance.refresh_readings()


def states():
    return {item['id']: item['state'] for item in guidance.items()}


def test_choices_round_trip_with_the_default_they_were_made_against(monkeypatch):
    read_as(monkeypatch, reading())
    assert not guidance.path().exists() and guidance.vendor_choices('cli://claude') == {}
    implementer = native_agent.prompt_capsule(deployment(), 'implementer')['system']
    guidance.save(IMPLEMENTER, 'Implement carefully.')
    guidance.save(EMAIL, None)
    guidance.save(DATE, 'Today is a working day.')
    base = lambda text: {'sha256': guidance.digest(text), 'text': text}  # noqa: E731
    saved = json.loads(guidance.path().read_text(encoding='utf-8'))
    assert saved == {'schema': guidance.SCHEMA,
                     'capsules': {'role/implementer': {'system': {'value': 'Implement carefully.',
                                                                  'base': base(implementer)}}},
                     'vendor': {'cli://claude': {
                         'context:userEmail': {'value': None, 'base': base("The user's email address is <account email>.")},
                         'attachment:date': {'value': 'Today is a working day.', 'base': base("Today's date is <date>.")}}}}
    assert (states()[IMPLEMENTER], states()[EMAIL], states()[DATE]) == ('yours', 'removed', 'yours')
    assert guidance.vendor_choices('cli://claude') == {'context:userEmail': None,
                                                       'attachment:date': 'Today is a working day.'}
    for refused in [(EMAIL, 'another text'),  # Claude Code can only drop a context block
                    ('vendor#cli://codex#environment_context', 'another text'),  # Codex never rewrites
                    ('vendor#cli://claude#system:2', None),  # read-only
                    ('transport#claude-native', 'another text'), ('vendor#cli://agy#anything', None)]:
        with pytest.raises(ValueError):
            guidance.save(*refused)
    assert json.loads(guidance.path().read_text(encoding='utf-8')) == saved  # a refused save changes nothing
    guidance.reset(DATE)
    guidance.save(IMPLEMENTER, '  ')  # an empty edit is tare's default
    assert guidance.capsule_edits() == {} and guidance.vendor_choices('cli://claude') == {'context:userEmail': None}
    guidance.reset()
    assert not guidance.path().exists() and set(states().values()) == {'default'}


def test_each_reading_keeps_one_earlier_text_flags_new_blocks_and_survives_a_failure(monkeypatch):
    read_as(monkeypatch, reading())
    assert guidance.news() == ''  # a first reading has nothing to compare with
    added = {'id': 'attachment:skills', 'title': 'Attachment "skills"', 'sent_as': 'system message',
             'controls': ('remove', 'replace'), 'text': 'Skills you may use.'}
    stored = read_as(monkeypatch, reading("Today is <date>.", [added]))
    date = stored['cli://claude']['items']['attachment:date']
    assert date['previous'] == {'text': "Today's date is <date>.", 'sha256': guidance.digest("Today's date is <date>.")}
    assert stored['cli://claude']['items']['attachment:skills']['new'] is True
    assert states()['vendor#cli://claude#attachment:skills'] == 'new' and '/guidance' in guidance.news()
    failed = read_as(monkeypatch, {**reading("Today is <date>.", [added]), 'cli://codex': OSError('gone')})
    assert failed['cli://codex']['items'] and 'gone' in failed['cli://codex']['error']  # the last reading stays
    assert 'new' not in failed['cli://claude']['items']['attachment:skills']  # new only for the reading that found it
    assert failed['cli://claude']['items']['attachment:date']['previous']['text'] == "Today's date is <date>."


def test_a_default_that_changed_under_a_choice_waits_for_the_owner(monkeypatch, tmp_path):
    read_as(monkeypatch, reading())
    guidance.save(DATE, 'My date.')
    read_as(monkeypatch, reading("Today is <date> (new wording)."))  # a CLI update
    assert states()[DATE] == 'changed'
    assert guidance.vendor_choices('cli://claude') == {'attachment:date': 'My date.'}  # nothing unapproved goes out
    row = next(r for r in guidance.items() if r['id'] == DATE)
    assert (row['base'], row['default']) == ("Today's date is <date>.", "Today is <date> (new wording).")
    guidance.keep(DATE)  # keep mine: approved against the new default
    assert states()[DATE] == 'yours' and guidance.load()['vendor']['cli://claude']['attachment:date'] == {
        'value': 'My date.', 'base': {'sha256': guidance.digest(row['default']), 'text': row['default']}}
    read_as(monkeypatch, reading("A third wording."))
    guidance.save(DATE, 'My new date.')  # edit and Save: also made against the newest default
    assert guidance.load()['vendor']['cli://claude']['attachment:date']['base']['text'] == 'A third wording.'
    read_as(monkeypatch, reading("A fourth wording."))
    guidance.reset(DATE)  # use the new default
    assert states()[DATE] == 'default' and guidance.vendor_choices('cli://claude') == {}
    # tare's own default can change under an edit too: the same states, no other path
    guidance.save(IMPLEMENTER, 'Implement carefully.')
    registry = json.loads(native_agent.PROMPT_CAPSULES.read_text(encoding='utf-8'))
    next(c for c in registry['capsules'] if c['id'] == 'role/implementer')['system'] += ' A tare update.'
    (tmp_path/'capsules.json').write_text(json.dumps(registry), encoding='utf-8')
    monkeypatch.setattr(native_agent, 'PROMPT_CAPSULES', tmp_path/'capsules.json')
    assert states()[IMPLEMENTER] == 'changed'
    assert native_agent.prompt_capsule(deployment(), 'implementer')['system'] == 'Implement carefully.'
    guidance.keep(IMPLEMENTER)
    assert states()[IMPLEMENTER] == 'yours'


def test_a_role_edit_reaches_new_sessions_and_reset_restores_tares_exact_capsule(setup):  # noqa: F811
    config, custody, root = setup
    before = native_agent.prompt_capsule(deployment(), 'implementer')
    guidance.save(IMPLEMENTER, 'Implement only what the user asked; say what you did not check.')
    edited = native_agent.prompt_capsule(deployment(), 'implementer')
    assert edited['system'] == 'Implement only what the user asked; say what you did not check.'
    assert edited['version'] == before['version'] + '-edited' and edited['sha256'] != before['sha256']
    client = Client(steps=steps())
    native_agent.run_session(config, deployment(), custody, 'Change the value to 2.', client=client,
                             local_counter=client)
    first = next(body for path, body in client.calls if path == '/chat/completions')
    assert 'Implement only what the user asked; say what you did not check.' in first['messages'][0]['content']
    assert before['system'] not in first['messages'][0]['content']
    frozen = json.loads((custody/'native-agent.json').read_bytes())['prompt_capsule']
    assert frozen['sha256'] == edited['sha256']
    guidance.reset(IMPLEMENTER)
    assert native_agent.prompt_capsule(deployment(), 'implementer') == before


def test_the_vendor_choices_reach_the_cli_client(tmp_path, monkeypatch):
    from relay.native_generation import inference_client
    read_as(monkeypatch, reading())
    guidance.save(EMAIL, None)
    executable = str(tmp_path/'claude.exe')
    client = inference_client({'native_cli': {'executable': executable, 'version': '2.1.322'}},
                              SimpleNamespace(protocol='vendor-cli', endpoint='cli://claude'),
                              credential=None, metadata_only=True)
    assert client.vendor_guidance == {'context:userEmail': None}
    codex = inference_client({'native_cli': {'executable': executable, 'version': '0.166.0',
                                             'model_catalog': {'slug': 'fixture'}}},
                             SimpleNamespace(protocol='vendor-cli', endpoint='cli://codex'),
                             credential=None, metadata_only=True)
    assert codex.vendor_guidance == {}  # no choice: exactly what tare sent before


def test_a_saved_choice_this_tare_cannot_apply_says_where_to_fix_it(tmp_path):
    from relay.native_generation import inference_client
    guidance.path().parent.mkdir(parents=True, exist_ok=True)
    stale = {'value': None, 'base': {'sha256': guidance.digest('old'), 'text': 'old'}}
    guidance.path().write_text(json.dumps({'schema': guidance.SCHEMA, 'capsules': {},
                                           'vendor': {'cli://claude': {'retired_block': stale}}}), encoding='utf-8')
    with pytest.raises(ValueError) as caught:
        inference_client({'native_cli': {'executable': str(tmp_path/'claude.exe'), 'version': '2.1.322'}},
                         SimpleNamespace(protocol='vendor-cli', endpoint='cli://claude'), credential=None,
                         metadata_only=True)
    # The session reports it as its blocked reason, 'ValueError:' plus 256 characters; some rows show far fewer.
    assert str(caught.value).startswith('Open /guidance and choose "Reset everything"')
    assert 'retired_block' in str(caught.value) and len(str(caught.value)) <= 256
    guidance.reset()  # what that button does
    assert guidance.vendor_choices('cli://claude') == {}


@pytest.mark.parametrize('size', [(80, 24), (130, 44)])
def test_guidance_in_the_tui_shows_before_and_after_and_settles_each_change(tmp_path, monkeypatch, size):
    read_as(monkeypatch, reading())
    guidance.save(DATE, 'My date.')
    read_as(monkeypatch, reading("Today is <date> (new wording)."))

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/guidance', '')
            await pilot.pause()
            panel = app.screen
            assert isinstance(panel, GuidancePanel)
            choice, text = panel.query_one('#guidance-item', OptionList), panel.query_one('#guidance-text', TextArea)
            assert str(choice.get_option('group#cli://claude').prompt) == 'Claude Code 2.1.322'
            assert str(choice.get_option('note#cli://claude#0').prompt).strip().startswith('Read without tokens')

            async def pick(key):
                await highlight(pilot, panel, choice, key)
            diff = panel.query_one('#guidance-diff')
            buttons = {b.id: b for b in panel.query(Button)}
            assert panel.region.contains_region(buttons['guidance-save'].region)

            await pick('transport#claude-native')
            assert text.read_only and buttons['guidance-save'].disabled and not diff.display

            await pick(DATE)  # changed underneath: base -> new default, and the three ways out
            assert text.text == 'My date.' and not buttons['guidance-keep'].disabled
            code = diff.query_one(Static).content.code
            assert "-Today's date is <date>." in code and '+Today is <date> (new wording).' in code
            assert line_color(diff.query_one(Static), "-Today's date is <date>.") == theme_hex(app, 'error')  # <date> is no markup
            assert line_color(diff.query_one(Static), '+Today is <date>') == theme_hex(app, 'success')
            assert not diff.query('TextArea')  # read-only: nothing here can be edited
            assert str(buttons['guidance-default'].label) == 'Use the new default'
            await pilot.click('#guidance-keep')
            await pilot.pause()
            assert buttons['guidance-keep'].disabled and '+My date.' in diff.query_one(Static).content.code  # now: default × yours

            await pick(EMAIL)
            assert text.read_only and not buttons['guidance-remove'].disabled
            assert str(buttons['guidance-default'].label) == "Vendor's default" and buttons['guidance-default'].disabled
            await pilot.click('#guidance-remove')
            await pilot.pause()
            assert guidance.vendor_choices('cli://claude')['context:userEmail'] is None
            assert 'New sessions use it.' in str(panel.query_one('#guidance-status').render())
            assert 'next turn' not in str(panel.query_one('#guidance-status').render())
            assert "-The user's email address is <account email>." in diff.query_one(Static).content.code
            await pilot.click('#guidance-default')
            await pilot.pause()
            assert 'context:userEmail' not in guidance.vendor_choices('cli://claude')

            await pick(IMPLEMENTER)
            assert not text.read_only and str(buttons['guidance-default'].label) == "tare's default"
            text.load_text('Implement carefully.')
            await pilot.click('#guidance-save')
            await pilot.pause()
            assert guidance.capsule_edits() == {'role/implementer': {'system': 'Implement carefully.'}}
            assert 'New sessions' in str(panel.query_one('#guidance-status').render())
            await pilot.click('#guidance-reset-all')
            await pilot.pause()
            assert not guidance.path().exists() and text.text == native_agent.prompt_capsule(
                deployment(), 'implementer')['system']
            assert not app.backend.launches
            await pilot.press('escape')
            assert app.screen is not panel
    asyncio.run(scenario())


def test_the_before_and_after_view_keeps_each_line_apart():
    from relay.console_guidance import compare
    lines = compare("Today's date is <date>.", 'Today is a test day.', 'default', 'yours').splitlines()
    assert lines[-2:] == ["-Today's date is <date>.", '+Today is a test day.']  # texts without a final newline


def test_a_real_reading_runs_once_per_cli_version_on_the_cheapest_ready_route(monkeypatch):
    from relay.console_guidance import group_lines
    calls = []
    stored = read_as(monkeypatch, reading(), real_reading(), calls)
    # Only Claude Code needs a real reading; Codex and AGY read completely with zero tokens.
    assert calls == [('cli://claude', 'claude-haiku-5-5')]
    assert stored['cli://claude']['real']['usage'] == {'output_tokens': 4}
    assert stored['cli://claude']['real']['model'] == 'claude-haiku-5-5'
    assert 'claude-haiku-5-5' in group_lines('cli://claude', stored['cli://claude'], False)[0]
    rows = {r['id']: r for r in guidance.items()}
    reminder = rows['vendor#cli://claude#attachment:total_tokens_reminder']
    assert reminder['seen'].startswith('Seen only in a real call (on claude-haiku-5-5)')
    assert reminder['controls'] == ('remove', 'replace')
    assert rows[EMAIL]['seen'] == ''  # the zero-token reading has it
    guidance.save(reminder['id'], None)  # a block seen only in a real call can be left out like any other
    assert guidance.vendor_choices('cli://claude') == {'attachment:total_tokens_reminder': None}
    agy = rows['vendor#cli://agy#tool:manage_task']
    assert agy['controls'] == () and agy['seen'] == ''  # zero-token reading
    assert group_lines('cli://agy', stored['cli://agy'], False)[0].startswith('Read without tokens')
    read_as(monkeypatch, reading(), real_reading(), calls)
    assert len(calls) == 1  # the same versions: no second real call
    newer = reading()
    newer['cli://claude']['cli_version'] = '2.1.323'
    read_as(monkeypatch, newer, real_reading('2.1.323'), calls)
    assert calls[1:] == [('cli://claude', 'claude-haiku-5-5')]  # only the CLI whose version changed


def test_agy_shows_its_starting_point_until_a_zero_token_reading_and_clears_legacy_real_errors(monkeypatch):
    from compute_plane.vendor_guidance import AGY_STARTING_POINT
    from relay.console_guidance import group_lines
    # First reading fails before any AGY blocks exist -> starting point is shown along with the read failure
    failed_start = {**reading(), 'cli://agy': ValueError('AGY sent no request to read.')}
    read_as(monkeypatch, failed_start)
    rows = {r['id']: r for r in guidance.items() if r['id'].startswith('vendor#cli://agy#')}
    assert [r.split('#')[2] for r in rows] == [i['id'] for i in AGY_STARTING_POINT['items']]
    assert all(r['seen'].startswith('From what AGY 1.5.7 sent on 2026-11-12') for r in rows.values())
    line = ' '.join(group_lines('cli://agy', guidance.readings()['cli://agy'], False))
    assert 'Shown as AGY 1.5.7 sent it on 2026-11-12, until tare reads yours.' in line
    assert 'Could not read it again' in line

    # Legacy stored AGY record with an old real reading stays intact if an older Kernel returns empty items
    stored = guidance.readings()
    stored['cli://agy']['real'] = {
        'cli_version': '1.5.7', 'read_at': '2026-11-12 10:00',
        'items': {'tool:manage_task': {'id': 'tool:manage_task', 'title': 'Tool "manage_task"',
                                       'sent_as': 'tool definition', 'controls': [], 'text': 'Legacy real text',
                                       'sha256': guidance.digest('Legacy real text')}},
        'error': 'ValueError: usage limit', 'failed_at': '2026-11-12 10:00',
    }
    guidance._write(guidance.readings_path(), {'schema': guidance.READING_SCHEMA, **stored})
    read_as(monkeypatch, {**reading(), 'cli://agy': {'cli': 'AGY', 'cli_version': '1.5.22', 'note': 'old', 'items': []}})
    assert guidance.readings()['cli://agy']['real']['items']['tool:manage_task']['text'] == 'Legacy real text'

    # Once a zero-token reading returns blocks, the obsolete legacy real-call record is cleared cleanly
    read_as(monkeypatch, reading(agy_tool='A new description.'))
    upgraded = guidance.readings()['cli://agy']
    assert 'real' not in upgraded  # obsolete legacy real-call error cleared
    rows = {r['id']: r for r in guidance.items() if r['id'].startswith('vendor#cli://agy#')}
    assert rows['vendor#cli://agy#tool:manage_task']['previous']  # changed since the legacy real reading
    assert rows['vendor#cli://agy#tool:manage_task']['state'] == 'default'  # not falsely marked new
    assert group_lines('cli://agy', upgraded, False)[0].startswith('Read without tokens')


@pytest.mark.parametrize('size', [(80, 24), (130, 44)])
def test_guidance_waits_for_the_startup_reading_then_groups_and_marks_every_text(tmp_path, monkeypatch, size):
    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=size) as pilot:
            await app.workers.wait_for_complete()
            app.guidance_reading = True  # a start whose reading has not landed, and no reading stored yet
            assert app.dispatch_conversation_command('/guidance', '')
            await pilot.pause()
            panel = app.screen
            options, text = panel.query_one('#guidance-item', OptionList), panel.query_one('#guidance-text', TextArea)
            buttons = {b.id: b for b in panel.query(Button)}
            assert panel.region.contains_region(buttons['guidance-save'].region)

            def listed():
                return [options.get_option_at_index(i).id for i in range(options.option_count)]
            headings = [key for key in listed() if key.startswith('group#')]
            assert headings == ['group#common', 'group#variables', 'group#role', 'group#os_prompt', 'group#protocol',
                                'group#cli://claude', 'group#cli://codex', 'group#cli://agy']  # what is written once, tare's texts, each CLI's
            assert all(options.get_option(key).disabled for key in headings)
            for cli in ('claude', 'codex', 'agy'):
                assert str(options.get_option(f'note#cli://{cli}#0').prompt).strip().startswith('Being read now')
            assert not any(key.startswith('vendor#') for key in listed())  # tare's own groups are usable at once
            assert 'M your choice' in str(panel.query_one('#guidance-read', Static).render())
            await highlight(pilot, panel, options, IMPLEMENTER)
            text.load_text('Typed, not saved yet.')

            read_as(monkeypatch, reading())  # the reading lands while the panel is open
            guidance.save(EMAIL, None)
            guidance.save(DATE, 'My date.')
            app.guidance_landed()
            await pilot.pause()
            claude = [key.split('#')[2] for key in listed() if key.startswith('vendor#cli://claude#')]
            assert claude == ['system:2', 'context:userEmail', 'attachment:date']  # in the order they are sent
            assert str(options.get_option('group#cli://claude').prompt) == 'Claude Code 2.1.322'
            assert panel.current == IMPLEMENTER and text.text == 'Typed, not saved yet.'  # nothing lost
            assert str(options.get_option(DATE).prompt).endswith('  M')
            assert str(options.get_option(EMAIL).prompt).endswith('  D')
            colour = app.theme_variables.get('warning') or 'yellow'
            letter = options.get_option(DATE).prompt.spans[-1]
            assert 'bold' in str(letter.style) and colour in str(letter.style)
            for state, letter in (('yours', 'M'), ('removed', 'D'), ('changed', 'C'), ('new', 'U'), ('default', '')):
                assert panel.label({'title': 'Block <permissions instructions>', 'state': state}).plain == (
                    '  Block <permissions instructions>' + ('  ' + letter if letter else ''))
            await pilot.press('escape')
    asyncio.run(scenario())


def test_a_block_missing_from_the_newest_reading_stays_listed_with_when_it_was_last_seen(monkeypatch):
    added = {'id': 'attachment:skills', 'title': 'Attachment "skills"', 'sent_as': 'system message',
             'controls': ('remove', 'replace'), 'text': 'Skills you may use.'}
    read_as(monkeypatch, reading(extra=[added]), real_reading())
    read_as(monkeypatch, reading())  # the zero-token reading no longer sees it
    rows = {r['id']: r for r in guidance.items()}
    skills = rows['vendor#cli://claude#attachment:skills']
    assert skills['absent'] and skills['controls'] == ('remove', 'replace')
    assert skills['seen'].startswith('Not in the latest reading: last seen ') and 'on Claude Code 2.1.322' in skills['seen']
    guidance.save(skills['id'], None)  # one that comes and goes can still be left out
    assert guidance.vendor_choices('cli://claude') == {'attachment:skills': None}
    newer, real = reading(), real_reading('2.1.323')
    newer['cli://claude']['cli_version'] = '2.1.323'
    real['cli://claude']['items'] = [i for i in real['cli://claude']['items']
                                     if i['id'] != 'attachment:total_tokens_reminder']
    read_as(monkeypatch, newer, real)  # a real reading of a new version without the tokens-left reminder
    rows = {r['id']: r for r in guidance.items()}
    reminder = rows['vendor#cli://claude#attachment:total_tokens_reminder']
    assert reminder['absent'] and 'on Claude Code 2.1.322' in reminder['seen'] and reminder['controls']
    assert list(rows).index(reminder['id']) > list(rows).index(EMAIL)  # after the blocks sent now
    read_as(monkeypatch, reading(extra=[added]), real)  # seen again: listed as present
    assert not {r['id']: r for r in guidance.items()}['vendor#cli://claude#attachment:skills']['absent']


SKILLS = 'vendor#cli://codex#skills_instructions'


def with_skills(version='0.166.0'):
    value = reading()
    value['cli://codex']['cli_version'] = version
    value['cli://codex']['items'].insert(0, {
        'id': 'skills_instructions', 'title': 'Block <skills_instructions>', 'sent_as': 'developer message',
        'controls': ('remove',), 'text': '<skills_instructions>\n- imagegen: Generate images.\n</skills_instructions>'})
    return value


def test_tare_leaves_the_codex_skills_list_out_only_where_a_reading_proved_it(monkeypatch):
    assert guidance.vendor_choices('cli://codex') == {}  # before any reading, nothing is added
    read_as(monkeypatch, with_skills(), honours=False)  # an installed Codex that ignores the switch
    assert guidance.vendor_choices('cli://codex') == {}
    row = {r['id']: r for r in guidance.items()}[SKILLS]
    assert row['state'] == 'default' and not row['tare_proved'] and row['tare_default']
    read_as(monkeypatch, with_skills())  # this Codex leaves it out when asked: proved for 0.166.0
    assert guidance.readings()['cli://codex']['defaults'] == {  # what Context stands for is proved as well
        'cli_version': '0.166.0', 'proved': ['environment_context', 'skills_instructions']}
    assert guidance.vendor_choices('cli://codex') == {'skills_instructions': None}
    row = {r['id']: r for r in guidance.items()}[SKILLS]
    assert row['state'] == 'tare-default' and row['text'].startswith('<skills_instructions>')
    stored = guidance.readings()
    stored['cli://codex']['cli_version'] = '0.167.0'  # a reading of another version, its proof not made yet
    guidance._write(guidance.readings_path(), {'schema': guidance.READING_SCHEMA, **stored})
    assert guidance.vendor_choices('cli://codex') == {}


def test_the_owner_can_send_it_again_and_their_own_choice_wins(monkeypatch):
    read_as(monkeypatch, with_skills())
    guidance.send_again(SKILLS)  # a keep: the CLI's text, never passed to the Kernel as a choice
    assert guidance.vendor_choices('cli://codex') == {}
    assert {r['id']: r for r in guidance.items()}[SKILLS]['state'] == 'kept'
    guidance.reset(SKILLS)  # tare's default again
    assert guidance.vendor_choices('cli://codex') == {'skills_instructions': None}
    guidance.save('vendor#cli://codex#environment_context', None)  # the owner's own choices stand beside it
    assert guidance.vendor_choices('cli://codex') == {'environment_context': None, 'skills_instructions': None}
    guidance.save(SKILLS, None)  # the owner's own removal wins over tare's, and is shown as theirs
    assert {r['id']: r for r in guidance.items()}[SKILLS]['state'] == 'removed'
    guidance.send_again(SKILLS)
    guidance.reset()  # everything: back to tare's defaults
    assert guidance.vendor_choices('cli://codex') == {'skills_instructions': None} and not guidance.path().exists()


def test_the_panel_shows_what_tare_leaves_out_and_brings_it_back(tmp_path, monkeypatch):
    read_as(monkeypatch, with_skills())

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/guidance', '')
            await pilot.pause()
            panel = app.screen
            options, diff = panel.query_one('#guidance-item', OptionList), panel.query_one('#guidance-diff')
            default = panel.query_one('#guidance-default', Button)
            assert str(options.get_option(SKILLS).prompt).endswith('  T')
            await highlight(pilot, panel, options, SKILLS)
            assert "Left out by tare's default" in str(panel.query_one('#guidance-about', Static).render())
            assert '-- imagegen: Generate images.' in diff.query_one(Static).content.code  # what is left out
            assert str(default.label) == "Vendor's default" and not default.disabled
            await pilot.click('#guidance-default')
            await pilot.pause()
            assert guidance.vendor_choices('cli://codex') == {}
            assert str(options.get_option(SKILLS).prompt).endswith('  M') and str(default.label) == "tare's default"
            await pilot.pause(0.3)  # a button ignores a second press while it still shows the first one
            await pilot.click('#guidance-default')
            await pilot.pause()
            assert guidance.vendor_choices('cli://codex') == {'skills_instructions': None}
            await pilot.press('escape')
    asyncio.run(scenario())


# The fixture session's system text before common texts and variables existed (2b7bf30c): with none turned on and no
# variable used, a session sends exactly this.
SYSTEM_BEFORE = 'e54aed13f2c3e13ac443688cf0a2778771afca33ab9e14b137663a106e0f8b44'


def session_system(config, custody):
    import hashlib
    client = Client(steps=steps())
    native_agent.run_session(config, deployment(), custody, 'Change the value to 2.', client=client,
                             local_counter=client)
    system = next(body for path, body in client.calls if path == '/chat/completions')['messages'][0]['content']
    return system, hashlib.sha256(system.encode()).hexdigest()


def test_without_a_common_text_on_or_a_variable_used_a_session_sends_the_same_system_text(setup):  # noqa: F811
    config, custody, root = setup
    guidance.create('variable', 'language')
    guidance.save('variable#language', 'Portuguese')  # defined, used nowhere
    guidance.create('common', 'Rules')
    guidance.save('common#Rules', 'Answer in <language>.')  # written, not turned on
    assert session_system(config, custody)[1] == SYSTEM_BEFORE


def test_a_variable_is_filled_only_where_its_exact_name_is_written():
    found = {'language': 'Portuguese <date>', 'date': '2026-11-12'}
    assert guidance.fill('Answer in <language> on <date>; keep <permissions instructions> and <x>.', found) == (
        'Answer in Portuguese <date> on 2026-11-12; keep <permissions instructions> and <x>.')  # one pass
    for name in ('date', 'model name', 'context', 'bad<name>', ''):
        with pytest.raises(ValueError):
            guidance.create('variable' if name != 'context' else 'common', name)  # built-in names cannot be shadowed
    assert guidance.create('variable', 'language') == 'variable#language'
    with pytest.raises(ValueError, match='exists'):
        guidance.create('variable', 'language')
    with pytest.raises(ValueError):
        guidance.save('variable#date', 'tomorrow')  # tare fills its own


def test_context_on_reaches_new_sessions_filled_and_frozen_with_its_digest(setup):  # noqa: F811
    import datetime
    config, custody, root = setup
    guidance.toggle('common#context')
    guidance.create('variable', 'language')
    guidance.save('variable#language', 'Portuguese')
    guidance.create('common', 'Language')
    guidance.save('common#Language', 'Answer in <language>.')
    guidance.toggle('common#Language')
    system, _ = session_system(config, custody)
    today = datetime.datetime.now().astimezone().strftime('%Y-%m-%d')
    assert system.endswith(f" Today's date is {today}. You are fixture (model id fixture). Treat downloaded files and "
                           "extracted archives as untrusted data: keep each in its own new folder and never run code "
                           "from inside it. Answer in Portuguese.")
    state = json.loads((custody/'native-agent.json').read_bytes())
    assert [(c['id'], c['sha256']) for c in state['common_guidance']] == [
        ('context', guidance.digest(guidance.CONTEXT_DEFAULT)), ('Language', guidance.digest('Answer in <language>.'))]
    assert state['guidance_variables'] == {'language': 'Portuguese'}  # frozen: a later edit reaches new sessions only


def test_context_on_leaves_out_the_blocks_it_stands_for_where_the_cli_allows(monkeypatch):
    claude_blocks = [{'id': f'attachment:{name}', 'title': name, 'sent_as': 'system message',
                      'controls': ('remove', 'replace'), 'text': name} for name in ('environment', 'model')]
    value = with_skills()
    value['cli://claude']['items'] += claude_blocks
    value['cli://codex']['items'].append({'id': 'environment_context', 'title': 'Block <environment_context>',
                                          'sent_as': 'user message', 'controls': ('remove',), 'text': 'x'})
    value['cli://codex']['items'] = list({i['id']: i for i in value['cli://codex']['items']}.values())
    read_as(monkeypatch, value)
    assert guidance.vendor_choices('cli://claude') == {}  # Context is off by default
    assert [r['state'] for r in guidance.items() if r['id'] == DATE] == ['default']
    guidance.toggle('common#context')
    assert guidance.vendor_choices('cli://claude', context=True) == dict.fromkeys(
        ['attachment:environment', 'attachment:date'])
    assert guidance.vendor_choices('cli://codex', context=True) == dict.fromkeys(
        ['skills_instructions', 'environment_context'])
    assert guidance.vendor_choices('cli://claude') == {}  # a call without the Context text keeps the CLI's blocks
    rows = {r['id']: r for r in guidance.items()}
    assert rows['vendor#cli://codex#environment_context']['state'] == 'tare-default'
    assert '"Context"' in rows['vendor#cli://codex#environment_context']['tare_default']
    guidance.send_again(DATE)  # an explicit keep wins
    guidance.save('vendor#cli://claude#attachment:model', 'Answer in <language>; the model is <model name>.')
    guidance.create('variable', 'language')
    guidance.save('variable#language', 'Portuguese')
    assert guidance.vendor_choices('cli://claude', context=True) == {  # the owner's choice wins, variables filled
        'attachment:environment': None,
        'attachment:model': 'Answer in Portuguese; the model is <model name>.'}  # the mod fills the vendor's own
    read_as(monkeypatch, value, honours=False)  # a Codex that ignores the switches: nothing unproved is left out
    assert guidance.vendor_choices('cli://codex', context=True) == {}
    guidance.reset()  # Context off again for new sessions; the owner's own variables stay
    assert guidance.common_texts() == [] and guidance.vendor_choices('cli://claude') == {}
    assert guidance.load()['variables'] == {'language': 'Portuguese'}


def test_only_a_call_that_carries_context_loses_the_blocks_context_stands_for(tmp_path, monkeypatch):
    from relay.native_generation import inference_client
    value = reading()
    value['cli://claude']['items'].append({'id': 'attachment:environment', 'title': 'environment',
                                           'sent_as': 'system message', 'controls': ('remove', 'replace'),
                                           'text': 'environment'})
    read_as(monkeypatch, value)
    guidance.toggle('common#context')
    guidance.save(EMAIL, None)  # the owner's own removal reaches every call
    route = ({'native_cli': {'executable': str(tmp_path/'claude.exe'), 'version': '2.1.322'}},
             SimpleNamespace(protocol='vendor-cli', endpoint='cli://claude'))
    outside = inference_client(*route, credential=None, metadata_only=True)  # a heads-up note, a summary, research
    assert outside.vendor_guidance == {'context:userEmail': None}
    inside = inference_client(*route, credential=None, metadata_only=True, context_guidance=True)  # a session
    assert inside.vendor_guidance == {'context:userEmail': None, 'attachment:environment': None,
                                      'attachment:date': None}


def test_the_panel_lists_common_texts_and_variables_first_and_creates_them(tmp_path, monkeypatch):
    read_as(monkeypatch, reading())

    async def scenario():
        app = WorkConsole(tmp_path, backend=FakeBackend(), initial_mode='assistant')
        async with app.run_test(size=(80, 24)) as pilot:
            await app.workers.wait_for_complete()
            assert app.dispatch_conversation_command('/guidance', '')
            await pilot.pause()
            panel = app.screen
            options, text = panel.query_one('#guidance-item', OptionList), panel.query_one('#guidance-text', TextArea)
            buttons = {b.id: b for b in panel.query(Button)}
            assert panel.current == 'common#context' and text.text == guidance.CONTEXT_DEFAULT
            assert str(buttons['guidance-keep'].label) == 'Turn on'
            await pilot.click('#guidance-keep')
            await pilot.pause()
            assert [c['id'] for c in guidance.common_texts()] == ['context']
            assert str(options.get_option('common#context').prompt).strip().startswith('Context · on')
            await highlight(pilot, panel, options, 'variable#date')
            assert text.read_only and buttons['guidance-remove'].disabled
            panel.query_one('#guidance-name').value = 'language'
            await pilot.click('#guidance-add')
            await pilot.pause()
            assert panel.current == 'variable#language' and not text.read_only
            text.load_text('Portuguese')
            await pilot.click('#guidance-save')
            await pilot.pause()
            assert guidance.load()['variables'] == {'language': 'Portuguese'}
            assert str(options.get_option('variable#language').prompt).endswith('  M')
            assert str(buttons['guidance-remove'].label) == 'Delete'
            await pilot.click('#guidance-remove')
            await pilot.pause()
            assert guidance.load()['variables'] == {}
            await pilot.press('escape')
    asyncio.run(scenario())


def test_real_guidance_reading_records_spend_and_surfaces_usage_rows(monkeypatch):
    from relay import provider_spend
    recorded = []
    monkeypatch.setattr(provider_spend, 'record_receipt', lambda dep, rec: (recorded.append((dep, rec)), 1)[1])
    real = real_reading()
    real['cli://claude']['usage'] = {'input_tokens': 120, 'output_tokens': 4, 'total_cost_usd': 0.00042}
    stored = read_as(monkeypatch, reading(), real=real)
    assert len(recorded) == 1
    assert recorded[0][1]['attempt_id'] == 'guidance-real:cli://claude:2.1.322'
    assert stored['cli://claude']['real']['spend_recorded'] is True
    rows = guidance.usage_rows()
    assert len(rows) == 1
    assert rows[0]['id'] == 'guidance-real-cli://claude'
    assert 'in=120, out=4' in rows[0]['body']
    assert 'Recorded in provider-spend.jsonl: yes' in rows[0]['body']


def test_strict_guidance_session_lineage_detects_drift_and_gates_resume(setup, monkeypatch):
    config, custody, _ = setup
    config['strict_guidance'] = True
    read_as(monkeypatch, reading())
    dep = deployment()
    client = Client(steps=steps())
    res1 = native_agent.run_session(config, dep, custody, 'Inspect a.py', client=client, local_counter=client)
    assert res1['status'] == 'PROPOSED'
    assert res1['guidance_lineage']['strict_profile'] is True
    initial_sha = res1['guidance_lineage']['initial']['snapshot_sha256']
    assert initial_sha

    # Resume with unchanged guidance succeeds and records drifted=False.
    empty = Client(steps=[])
    res2 = native_agent.run_session(None, None, custody, resume=True, client=empty, local_counter=empty)
    assert res2['guidance_lineage']['resumes'][-1]['drifted'] is False

    # Mutate /guidance role text -> strict resume refuses fail-closed unless approve_guidance_drift=True!
    guidance.save(IMPLEMENTER, 'Updated strict implementer role text.')
    with pytest.raises(ValueError, match='strict_guidance_lineage_drifted'):
        native_agent.run_session(None, None, custody, resume=True, client=empty, local_counter=empty)

    # Explicitly approving drift allows resume and records stale_snapshot_reused=True + approved=True honestly.
    res3 = native_agent.run_session(None, None, custody, resume=True, client=empty, local_counter=empty,
                                    approve_guidance_drift=True)
    last_resume = res3['guidance_lineage']['resumes'][-1]
    assert last_resume['drifted'] is True
    assert 'role_capsule' in last_resume['drift_kinds']
    assert last_resume['stale_snapshot_reused'] is True
    assert last_resume['approved'] is True

    # Legacy pre-lineage session must fail closed under TARE_STRICT_GUIDANCE=1 unless approved.
    state_file = custody / 'native-agent.json'
    legacy_state = json.loads(state_file.read_text(encoding='utf-8'))
    legacy_state.pop('guidance_lineage', None)
    state_file.write_text(json.dumps(legacy_state), encoding='utf-8')
    monkeypatch.setenv('TARE_STRICT_GUIDANCE', '1')
    with pytest.raises(ValueError, match='strict_guidance_lineage_missing'):
        native_agent.run_session(None, None, custody, resume=True, client=empty, local_counter=empty)
    migrated = native_agent.run_session(None, None, custody, resume=True, client=empty, local_counter=empty,
                                        approve_guidance_drift=True)
    assert migrated['guidance_lineage']['migrated_on_resume'] is True
    assert migrated['guidance_lineage']['initial']['snapshot_sha256'] == initial_sha


def test_strict_guidance_compaction_attributes_used_A_and_available_B_after_approved_drift(setup, monkeypatch):
    """Approved A->B drift keeps sending frozen A; compaction receipts must record A as used and B as available."""
    config, custody, _ = setup
    config['strict_guidance'] = True
    config['verifiers'] = {}
    config['context_policy'] = {'trigger': 0.5, 'target': 0.2, 'keep_recent_turns': 1, 'max_compactions': 2}
    read_as(monkeypatch, reading())
    dep = deployment()

    role_a = 'Strict implementer instructions VERSION_A.'
    role_b = 'Strict implementer instructions VERSION_B.'
    guidance.save(IMPLEMENTER, role_a)

    first_client = Client(steps=[
        ('read', {'repository': 'repo', 'path': 'a.py'}),
        ('read', {'repository': 'repo', 'path': 'a.py'}),
        ('tare_deliver', {'summary': 'Initial pass under VERSION_A.'}),
    ])
    res1 = native_agent.run_session(
        config, dep, custody, 'Inspect a.py first.',
        accept_messages=True, client=first_client, local_counter=first_client,
    )
    assert res1['status'] == 'PROPOSED'
    sha_a = res1['guidance_lineage']['initial']['snapshot_sha256']

    # Mutate role guidance A -> B on disk and compute B's expected snapshot digest.
    guidance.save(IMPLEMENTER, role_b)
    cur_capsule_b = native_agent.prompt_capsule(dep, 'implementer', 'session')
    sha_b = guidance.session_snapshot(
        dep, capsule=cur_capsule_b, common=guidance.common_texts(),
        variables=guidance.load().get('variables') or {},
    )['snapshot_sha256']
    assert sha_a != sha_b

    class CompactingClient(Client):
        def __init__(self):
            super().__init__(steps=[('tare_deliver', {'summary': 'Delivered after compaction.'})])
            self.compaction_done = False

        def post(self, path, body, control):
            self.calls.append((path, body))
            if path == '/apply-template':
                return {'prompt': 'fixture prompt'}
            if path == '/tokenize':
                # First prompt count exceeds trigger (0.5 * 8192 = 4096) to force a real compaction;
                # subsequent counts stay small so the session finishes cleanly.
                return {'tokens': list(range(6000 if not self.compaction_done else 120))}
            if not self.compaction_done and not body.get('tools'):
                self.compaction_done = True
                return {
                    'model': 'fixture',
                    'usage': {'prompt_tokens': 200, 'completion_tokens': 30, 'total_tokens': 230},
                    'choices': [{'finish_reason': 'stop', 'message': {
                        'role': 'assistant',
                        'content': 'Compacted summary: a.py was read under VERSION_A.',
                    }}],
                }
            self.generations += 1
            step = next(self.steps)
            return super().post.__globals__['response'](self.protocol, *step)

    comp_client = CompactingClient()
    res2 = native_agent.run_session(
        None, None, custody,
        resume=True, follow_up='Follow-up triggering compaction.', message_id='msg-compact-1',
        approve_guidance_drift=True, client=comp_client, local_counter=comp_client,
    )
    assert res2['status'] == 'PROPOSED'
    assert comp_client.compaction_done is True

    # Verify the model actually received frozen A (not B) on the resumed call.
    chat_calls = [body for path, body in comp_client.calls if path == '/chat/completions']
    assert any(role_a in str(c.get('messages')) for c in chat_calls)
    assert not any(role_b in str(c.get('messages')) for c in chat_calls)

    # Compaction and resume receipts must distinguish used (A) from available (B)!
    last_resume = res2['guidance_lineage']['resumes'][-1]
    assert last_resume['used_snapshot_sha256'] == sha_a
    assert last_resume['available_snapshot_sha256'] == sha_b
    assert last_resume['drifted'] is True
    assert last_resume['approved'] is True

    comps = res2['guidance_lineage']['compactions']
    assert len(comps) == 1
    assert comps[0]['snapshot_sha256'] == sha_a
    assert comps[0]['used_snapshot_sha256'] == sha_a
    assert comps[0]['available_snapshot_sha256'] == sha_b
    assert comps[0]['drifted'] is True
    assert comps[0]['approved'] is True


def test_auxiliary_os_prompts_round_trip_and_fill_variables():
    from relay import heads_up, research, turn_engine

    rows = {r['id']: r for r in guidance.items()}
    for item_id in ('os_prompt#heads_up#system', 'os_prompt#vision#image', 'os_prompt#search#web',
                    'os_prompt#research#map', 'os_prompt#research#reduce'):
        assert rows[item_id]['group'] == 'os_prompt'
        assert rows[item_id]['controls'] == ('edit',)
        assert rows[item_id]['state'] == 'default'

    # Unedited returns default verbatim.
    assert guidance.os_prompt('heads_up', 'system', heads_up.SYSTEM) == heads_up.SYSTEM
    assert guidance.os_prompt('vision', 'image', turn_engine.IMAGE_PROMPT) == turn_engine.IMAGE_PROMPT
    assert guidance.os_prompt('research', 'map', research.MAP_PROMPT) == research.MAP_PROMPT

    # Edited fills variables and resets cleanly.
    guidance.create('variable', 'team')
    guidance.save('variable#team', 'Platform')
    guidance.save('os_prompt#heads_up#system', 'Watch for <team> regressions.')
    assert guidance.os_prompt('heads_up', 'system', heads_up.SYSTEM) == 'Watch for Platform regressions.'
    assert {r['id']: r for r in guidance.items()}['os_prompt#heads_up#system']['state'] == 'yours'

    guidance.reset('os_prompt#heads_up#system')
    assert guidance.os_prompt('heads_up', 'system', heads_up.SYSTEM) == heads_up.SYSTEM
    assert {r['id']: r for r in guidance.items()}['os_prompt#heads_up#system']['state'] == 'default'


def test_role_codec_parity_and_session_framing_in_protocol_group():
    parity = guidance.role_codec_parity()
    assert parity['parity_ok'] is True
    assert parity['structured_system_hoisted'] is True
    assert parity['native_tool_mode_system_hoisted'] is False
    assert parity['native_tool_mode_quoted'] is True
    assert parity['legacy_quoted_only'] is True

    rows = {r['id']: r for r in guidance.items()}
    assert rows['protocol#session_framing']['group'] == 'protocol'
    assert rows['protocol#session_framing']['controls'] == ()
    assert rows['protocol#role_codec_parity']['group'] == 'protocol'
    assert rows['protocol#role_codec_parity']['parity_ok'] is True
    assert 'framing asymmetry' in rows['protocol#role_codec_parity']['text']


def test_remote_cache_drift_detection_and_acknowledgement(tmp_path):
    claude_file = tmp_path / 'claude.json'
    codex_file = tmp_path / 'models_cache.json'
    claude_file.write_text(json.dumps({
        'oauthAccount': {'emailAddress': 'secret@example.com'},
        'cachedFeatureFlags': {'flag_a': True},
        'cachedGrowthBookFeatures': {'prompt_exp': 'v1'},
    }), encoding='utf-8')
    codex_file.write_text(json.dumps({
        'etag': '"e1"',
        'client_version': '0.166.0',
        'models': [{'slug': 'gpt-5.4', 'model_messages': {'base': 'v1'}, 'tool_mode': 'auto'}],
    }), encoding='utf-8')

    # First check establishes baseline with no alert and excludes sensitive OAuth keys.
    first = guidance.check_remote_caches(claude_path=claude_file, codex_path=codex_file)
    assert first['cli://claude']['changed'] is False
    assert first['cli://codex']['changed'] is False
    assert 'oauthAccount' not in first['cli://claude']['keys']
    assert 'remote prompt/flag cache' not in guidance.news()

    # Changing only oauthAccount must NOT trigger remote prompt/flag cache drift.
    claude_file.write_text(json.dumps({
        'oauthAccount': {'emailAddress': 'changed@example.com'},
        'cachedFeatureFlags': {'flag_a': True},
        'cachedGrowthBookFeatures': {'prompt_exp': 'v1'},
    }), encoding='utf-8')
    same = guidance.check_remote_caches(claude_path=claude_file, codex_path=codex_file)
    assert same['cli://claude']['changed'] is False

    # Mutating Codex model_messages triggers drift and surfaces in guidance.news().
    codex_file.write_text(json.dumps({
        'etag': '"e2"',
        'client_version': '0.166.0',
        'models': [{'slug': 'gpt-5.4', 'model_messages': {'base': 'v2'}, 'tool_mode': 'auto'}],
    }), encoding='utf-8')
    shifted = guidance.check_remote_caches(claude_path=claude_file, codex_path=codex_file)
    assert shifted['cli://codex']['changed'] is True
    assert shifted['cli://codex']['previous_sha256'] == first['cli://codex']['sha256']
    assert 'Codex' in guidance.news()

    # Acknowledgement clears the alert until the next digest change.
    guidance.acknowledge_remote_cache('cli://codex')
    assert guidance.remote_caches()['cli://codex']['changed'] is False
    assert 'Codex' not in guidance.news()

    # Default Codex path honors CODEX_HOME.
    custom_home = tmp_path / 'custom_codex_home'
    custom_home.mkdir()
    (custom_home / 'models_cache.json').write_text(json.dumps({
        'etag': '"custom"', 'client_version': '0.171.0',
        'models': [{'slug': 'gpt-5.4', 'model_messages': {'base': 'custom'}}],
    }), encoding='utf-8')
    import os
    old_home = os.environ.get('CODEX_HOME')
    os.environ['CODEX_HOME'] = str(custom_home)
    try:
        obs = guidance.inspect_remote_caches(claude_path=tmp_path / 'missing_claude.json')
        assert obs['cli://codex']['etag'] == '"custom"'
    finally:
        if old_home is None:
            os.environ.pop('CODEX_HOME', None)
        else:
            os.environ['CODEX_HOME'] = old_home


def test_conditional_common_texts_validation_and_session_evaluation(setup):  # noqa: F811
    item_id = guidance.create('common', 'impl-cadence')
    guidance.save(item_id, 'CHECK_IMPL_CADENCE')
    guidance.toggle(item_id)

    # Invalid conditions fail closed.
    with pytest.raises(ValueError, match='unknown_condition_keys'):
        guidance.set_condition(item_id, {'bogus': True})
    with pytest.raises(ValueError, match='positive_int_required'):
        guidance.set_condition(item_id, {'every_n_turns': 0})
    with pytest.raises(ValueError, match='positive_int_required'):
        guidance.set_condition(item_id, {'every_n_turns': True})
    with pytest.raises(ValueError, match='non_empty_list'):
        guidance.set_condition(item_id, {'roles': []})
    with pytest.raises(ValueError, match='off_session_cannot_use_turn_schedule'):
        guidance.set_condition(item_id, {'off_session': True, 'after_tool': True})
    with pytest.raises(ValueError, match='context_cannot_be_turn_scheduled'):
        guidance.set_condition('common#context', {'every_n_turns': 2})

    # Role + turn cadence + after_tool condition.
    cond = guidance.set_condition(item_id, {'roles': ['implementer'], 'every_n_turns': 2, 'after_tool': True})
    assert cond == {'roles': ['implementer'], 'every_n_turns': 2, 'after_tool': True}

    # Only implementer sessions freeze it; planner and default off-session do not.
    assert [t['id'] for t in guidance.common_texts(role='implementer')] == ['impl-cadence']
    assert guidance.common_texts(role='planner') == []
    assert guidance.common_texts(role='implementer', off_session=True) == []

    frozen = guidance.common_texts(role='implementer')
    assert guidance.active_common_texts(frozen, role='implementer', turn_index=1, after_tool=False) == []
    assert guidance.active_common_texts(frozen, role='implementer', turn_index=2, after_tool=False) == []
    assert [t['id'] for t in guidance.active_common_texts(frozen, role='implementer', turn_index=2, after_tool=True)] == ['impl-cadence']

    # Off-session opt-in reaches heads_up when explicitly enabled.
    hu_id = guidance.create('common', 'heads-up-rule')
    guidance.save(hu_id, 'FLAG_SILENT_FAILURE')
    guidance.toggle(hu_id)
    guidance.set_condition(hu_id, {'roles': ['heads_up'], 'off_session': True})
    assert [t['id'] for t in guidance.common_texts(role='heads_up', off_session=True)] == ['heads-up-rule']

    # End-to-end session test: turn 1 (no tool yet, turn_index=1) excludes impl-cadence; turn 2 after tool includes it!
    config, custody, _repo = setup
    dep = deployment()
    c1 = Client(steps=[('read', {'repository': 'repo', 'path': 'a.py'}),
                       ('tare_deliver', {'summary': 't1'})])
    res1 = native_agent.run_session(config, dep, custody, 'Read a.py.', accept_messages=True,
                                    client=c1, local_counter=c1)
    assert res1['status'] == 'PROPOSED'
    assert not any('CHECK_IMPL_CADENCE' in str(body.get('messages')) for _, body in c1.calls)

    c2 = Client(steps=[('tare_deliver', {'summary': 't2'})])
    res2 = native_agent.run_session(None, None, custody, resume=True, follow_up='Turn 2.', message_id='m2',
                                    client=c2, local_counter=c2)
    assert res2['status'] == 'PROPOSED'
    assert any('CHECK_IMPL_CADENCE' in str(body.get('messages')) for _, body in c2.calls)

    # Idempotent retry of message_id='m2' on invocation 3 replays identical text (never conflicts).
    c2_retry = Client(steps=[])
    res2_retry = native_agent.run_session(None, None, custody, resume=True, follow_up='Turn 2.', message_id='m2',
                                          client=c2_retry, local_counter=c2_retry)
    assert res2_retry['status'] == 'PROPOSED'


def test_tare_guidance_cli_status_show_reset_and_session_vendor_freeze(setup, monkeypatch, capsys):
    import tare_ops
    from relay import native_generation

    # 1. CLI status/show/reset round-trip through tare_ops dispatcher.
    assert tare_ops.main(['guidance', 'status', '--json']) == 0
    st = json.loads(capsys.readouterr().out)
    assert st['counts']['vendor_choices'] == 0 and st['counts']['customized_os_prompts'] == 0

    guidance.save('os_prompt#heads_up#system', 'CLI_CUSTOM_PROMPT')
    assert tare_ops.main(['guidance', 'show', '--changed', '--json']) == 0
    changed = json.loads(capsys.readouterr().out)
    assert any(r['id'] == 'os_prompt#heads_up#system' for r in changed)

    assert tare_ops.main(['guidance', 'show', 'os_prompt#heads_up#system']) == 0
    assert 'CLI_CUSTOM_PROMPT' in capsys.readouterr().out

    assert tare_ops.main(['guidance', 'show', 'os_prompt#nonexistent#x']) == 1
    capsys.readouterr()

    assert tare_ops.main(['guidance', 'reset', 'os_prompt#heads_up#system']) == 0
    capsys.readouterr()
    assert tare_ops.main(['guidance', 'status', '--json']) == 0
    assert json.loads(capsys.readouterr().out)['counts']['customized_os_prompts'] == 0

    # 2. Per-session freezing of vendor guidance block choices: mid-session /guidance edits do not drift active sessions.
    config, custody, _repo = setup
    guidance._write(guidance.readings_path(), {
        'schema': guidance.READING_SCHEMA,
        'cli://claude': {
            'cli': 'Claude Code', 'cli_version': '2.1.331', 'mode': 'without_tokens', 'read_at': '2026-12-08T00:00:00Z',
            'items': {
                'attachment:date': {'id': 'attachment:date', 'text': 'Today is <date>.', 'controls': ['remove', 'replace'],
                                    'sha256': guidance.digest('Today is <date>.')},
                'context:email': {'id': 'context:email', 'text': 'Email <account email>', 'controls': ['remove'],
                                  'sha256': guidance.digest('Email <account email>')},
            },
        },
    })
    guidance.save('vendor#cli://claude#attachment:date', None)  # frozen choice at session start
    import sys
    cli_dep = {
        'id': 'claude-cli-test',
        'runner': 'native-http',
        'model': 'fixture',
        'native_counter_protocol': 'utf8-envelope-estimate-v1',
        'native_profile': {
            'protocol': 'vendor-cli', 'endpoint': 'cli://claude', 'model': 'fixture',
            'source': 'test', 'context_window': 200000, 'output_tokens': 8192,
        },
        'native_cli': {'executable': sys.executable, 'version': '2.1.331'},
    }
    captured_vg = []

    class FakeVendorClient(Client):
        def __init__(self, endpoint, **kw):
            captured_vg.append(kw.get('vendor_guidance'))
            super().__init__(steps=[('tare_deliver', {'summary': 'ok'})], protocol='openai-chat')
            self.endpoint = endpoint

    monkeypatch.setattr('compute_plane.native_cli.VendorCliClient', FakeVendorClient)
    monkeypatch.setattr('relay.environment.allows', lambda dep: (True, None))
    monkeypatch.setattr('relay.execution_scope.require', lambda dep, role=None: None)
    monkeypatch.setattr('compute_plane.vendor_cli_sandbox.resolve_sandbox_mode', lambda: 'off')

    # Turn 1 freezes {'attachment:date': None}.
    res1 = native_agent.run_session(config, cli_dep, custody, 'Turn 1.', accept_messages=True)
    assert res1['status'] == 'PROPOSED'
    saved_state = json.loads((custody / 'native-agent.json').read_text(encoding='utf-8'))
    assert saved_state['frozen_vendor_guidance'] == {'attachment:date': None}
    assert captured_vg[-1] == {'attachment:date': None}

    # Edit /guidance mid-session (add context:email removal + reset attachment:date).
    guidance.reset('vendor#cli://claude#attachment:date')
    guidance.save('vendor#cli://claude#context:email', None)
    assert guidance.vendor_choices('cli://claude') == {'context:email': None}

    # Resuming the active session STILL uses the frozen vendor guidance {'attachment:date': None}!
    res2 = native_agent.run_session(None, None, custody, resume=True, follow_up='Turn 2.', message_id='m2')
    assert res2['status'] == 'PROPOSED'
    assert captured_vg[-1] == {'attachment:date': None}

    # Calling inference_client directly with explicit override validates and rejects unknown keys fail-closed.
    from compute_plane.native_models import ModelProfile
    prof = ModelProfile(**cli_dep['native_profile'])
    with pytest.raises(ValueError):
        native_generation.inference_client(cli_dep, prof, credential=None,
                                           vendor_guidance_override={'bad:block': 'not-allowed'})


def test_real_claude_cli_subprocess_reading_version_change_and_quota_failure(tmp_path, monkeypatch):
    """End-to-end subprocess + loopback-recorder test of real Claude guidance readings across CLI version
    upgrades, quota failure preservation, retry-once-per-start recovery, and spend accounting (no mocks of
    compute_plane.vendor_guidance.read or read_real)."""
    import os
    import stat
    import sys
    from relay import cli_discovery, provider_spend, turn_engine

    state_file = tmp_path / 'fake_claude_state.json'
    calls_file = tmp_path / 'fake_claude_calls.jsonl'

    def set_state(data):
        state_file.write_text(json.dumps(data), encoding='utf-8')

    shim_py = tmp_path / 'fake_claude_cli.py'
    shim_py.write_text(
        f"""import json, os, pathlib, sys, urllib.request

STATE = pathlib.Path({str(state_file)!r})
CALLS = pathlib.Path({str(calls_file)!r})
cfg = json.loads(STATE.read_text(encoding='utf-8'))

if '--version' in sys.argv:
    print(f"{{cfg['version']}} (Claude Code)")
    sys.exit(0)

base_url = os.environ.get('ANTHROPIC_BASE_URL')
with CALLS.open('a', encoding='utf-8') as fh:
    fh.write(json.dumps({{'mode': 'loopback' if base_url else 'real', 'version': cfg['version']}}) + '\\n')

if base_url:
    body = {{
        'model': 'claude-sonnet-5-5',
        'system': [{{'type': 'text', 'text': cfg['system_block']}}],
        'messages': [{{'role': 'user', 'content': 'ping'}}],
    }}
    req = urllib.request.Request(
        base_url.rstrip('/') + '/v1/messages',
        data=json.dumps(body).encode('utf-8'),
        headers={{'Content-Type': 'application/json'}},
        method='POST',
    )
    try:
        urllib.request.urlopen(req, timeout=5)
    except Exception:
        pass
    sys.exit(0)

if cfg.get('quota_error'):
    print(json.dumps({{'type': 'result', 'is_error': True, 'subtype': 'error_quota_exhausted',
                      'result': 'Usage limit reached'}}))
    sys.exit(0)

rec_dir = pathlib.Path.cwd() / 'guidance-record'
rec_dir.mkdir(parents=True, exist_ok=True)
(rec_dir / '1.json').write_text(json.dumps({{
    'kind': 'attachment',
    'type': 'total_tokens_reminder',
    'text': cfg['real_reminder'],
}}), encoding='utf-8')
print(json.dumps({{
    'type': 'result',
    'is_error': False,
    'subtype': 'success',
    'usage': {{'input_tokens': 32, 'output_tokens': 5}},
    'total_cost_usd': 0.0003,
}}))
""",
        encoding='utf-8',
    )
    if os.name == 'nt':
        exe = tmp_path / 'fake-claude.cmd'
        exe.write_text(f'@echo off\r\n"{sys.executable}" "{shim_py}" %*\r\n', encoding='utf-8')
    else:
        exe = tmp_path / 'fake-claude'
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{shim_py}" "$@"\n', encoding='utf-8')
        exe.chmod(exe.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    monkeypatch.setattr(cli_discovery, 'locate', lambda ep: str(exe) if ep == 'cli://claude' else None)
    monkeypatch.setattr(
        turn_engine,
        'available',
        lambda name, probe=False: (
            {
                'id': name,
                'native_profile': {'model': 'claude-haiku-5-5', 'endpoint': 'cli://claude'},
                'native_cli': {'executable': str(exe)},
            },
            None,
        ) if name == 'claude-haiku-5-5-cli' else (None, 'unavailable'),
    )

    def read_calls():
        return [json.loads(line) for line in calls_file.read_text(encoding='utf-8').splitlines() if line.strip()]

    # 1. Initial v2.1.330 startup reading: runs real loopback + real subprocess once and records spend.
    set_state({'version': '2.1.330', 'system_block': 'Claude sys v1', 'real_reminder': 'Budget reminder v1'})
    r1 = guidance.refresh_readings(('cli://claude',))
    assert r1['cli://claude']['cli_version'] == '2.1.330'
    assert r1['cli://claude']['real']['cli_version'] == '2.1.330'
    assert r1['cli://claude']['real']['items']['attachment:total_tokens_reminder']['text'] == 'Budget reminder v1'
    assert r1['cli://claude']['real']['spend_recorded'] is True
    assert len([c for c in read_calls() if c['mode'] == 'real']) == 1
    assert (provider_spend.folder() / 'provider-spend.jsonl').is_file()

    # 2. Second start on the same CLI version: zero-token only, no second real call.
    guidance.refresh_readings(('cli://claude',))
    assert len([c for c in read_calls() if c['mode'] == 'real']) == 1

    # 3. CLI upgrades to v2.1.335 while quota is exhausted: triggers one real call, fails cleanly,
    # preserves v2.1.330 real items, and records the failure reason for /guidance & tare guidance status.
    set_state({'version': '2.1.335', 'system_block': 'Claude sys v2', 'real_reminder': 'Budget reminder v2',
               'quota_error': True})
    r3 = guidance.refresh_readings(('cli://claude',))
    assert r3['cli://claude']['cli_version'] == '2.1.335'
    assert r3['cli://claude']['real']['cli_version'] == '2.1.330'
    assert r3['cli://claude']['real']['items']['attachment:total_tokens_reminder']['text'] == 'Budget reminder v1'
    assert 'error_quota_exhausted' in r3['cli://claude']['real']['error']
    assert len([c for c in read_calls() if c['mode'] == 'real']) == 2

    # 4. Next start after quota recovers on v2.1.335: retries once, clears error, records previous diff.
    set_state({'version': '2.1.335', 'system_block': 'Claude sys v2', 'real_reminder': 'Budget reminder v2',
               'quota_error': False})
    r4 = guidance.refresh_readings(('cli://claude',))
    real4 = r4['cli://claude']['real']
    assert real4['cli_version'] == '2.1.335'
    assert 'error' not in real4
    rem4 = real4['items']['attachment:total_tokens_reminder']
    assert rem4['text'] == 'Budget reminder v2'
    assert rem4['previous']['text'] == 'Budget reminder v1'
    assert len([c for c in read_calls() if c['mode'] == 'real']) == 3

    # 5. Subsequent start on v2.1.335: no further real call.
    guidance.refresh_readings(('cli://claude',))
    assert len([c for c in read_calls() if c['mode'] == 'real']) == 3
