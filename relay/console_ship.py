"""/ship panel: inspect tracked pull requests (`ships.json`), CI triage receipts, and alerts (SPEC-OS-SHIP-001)."""
import asyncio
import json
from pathlib import Path

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, OptionList, Static, TextArea

from .console_output import plain
from .console_panels import SupportPanel
from . import ci_watch, ship_state


STATE_ICON = {
    'MERGED': '✓',
    'OPENED': '○',
    'WAITING': '◔',
    'FIXING': '◔',
    'RED': '!',
    'GIVEN_UP': '×',
    'PREFLIGHT_REFUSED': '×',
    'GONE': '·',
}


def _read_receipt(name):
    """Read one untrusted triage receipt file from the CI store without trusting its contents."""
    leaf = Path(str(name)).name
    path = ci_watch.store() / 'receipts' / leaf
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def format_ship_detail(key, record):
    """Render bounded, read-only detail for one tracked Ship record and its latest triage receipt."""
    lines = [
        f"Key: {key}",
        f"Repository: {record.get('repo') or '(unknown)'}",
        f"Pull request: #{record['number']}" if record.get('number') is not None else 'Pull request: (not opened)',
        f"Branch: {record.get('branch') or '(unknown)'} -> {record.get('base') or 'main'}",
        f"State: {record.get('state', 'UNKNOWN')}" + (f" ({record['substate']})" if record.get('substate') else ''),
        f"Owned by Ship: {'yes' if record.get('owned', True) else 'adopted'}",
    ]
    if record.get('class'):
        lines.append(f"Triage class: {record['class']}")
    if record.get('round'):
        lines.append(f"Fix rounds: {record.get('round', 0)}/{record.get('rounds', 3)}")
    if record.get('rerun_mode'):
        decider = f" (decided by {record['decided_by']})" if record.get('decided_by') else ''
        lines.append(f"Rerun mode: {record['rerun_mode']}{decider}")
    if record.get('url'):
        lines.append(f"URL: {record['url']}")
    if record.get('reason'):
        lines.append(f"Reason: {record['reason']}")
    if record.get('invocation_id'):
        lines.append(f"Invocation: {record['invocation_id']}")
    after = record.get('after_merge')
    if isinstance(after, dict):
        lines.append('')
        lines.append(
            f"After-merge watch ({after.get('base') or 'main'} @ {(after.get('merge_commit') or '')[:8]}): "
            f"{after.get('status', 'unknown')} (deployed={'yes' if after.get('deployed') else 'no'})"
        )
        if after.get('watched_workflows'):
            lines.append('  Declared workflows: ' + ', '.join(str(w) for w in after['watched_workflows']))
        if after.get('missing_workflows'):
            lines.append('  Missing workflows: ' + ', '.join(str(w) for w in after['missing_workflows']))
        for run in (after.get('runs') or [])[:8]:
            if isinstance(run, dict):
                wname = run.get('workflowName') or run.get('path') or '(workflow)'
                lines.append(f"  - {wname}: {run.get('status')}/{run.get('conclusion') or 'pending'} {run.get('url') or ''}".rstrip())
    proposal = record.get('revert_proposal')
    if isinstance(proposal, dict):
        lines.append('')
        lines.append(f"Revert proposal ({proposal.get('status', 'NEEDS_OPERATOR_APPROVAL')}):")
        lines.append(
            f"  Approval required: {'yes' if proposal.get('approval_required', True) else 'no'} · "
            f"Executed: {'yes' if proposal.get('executed') else 'no'}"
        )
        if proposal.get('reason'):
            lines.append(f"  Reason: {proposal['reason']}")
        if proposal.get('suggested_command'):
            lines.append(f"  Suggested command: {proposal['suggested_command']}")
    fix_prop = record.get('fix_proposal')
    if isinstance(fix_prop, dict):
        lines.append('')
        lines.append(f"Local fix candidate ({fix_prop.get('status', 'NEEDS_PUSH_APPROVAL')}):")
        lines.append(
            f"  Commit: {(fix_prop.get('candidate_commit') or '')[:12]} · "
            f"Action: {fix_prop.get('target_action', '')} · "
            f"Pushed: {'yes' if fix_prop.get('pushed') else 'no'}"
        )
        if fix_prop.get('hypothesis'):
            lines.append(f"  Hypothesis: {str(fix_prop['hypothesis'])[:240]}")
        if fix_prop.get('changed_files'):
            lines.append('  Changed files: ' + ', '.join(str(p) for p in fix_prop['changed_files'][:10]))
        if fix_prop.get('suggested_command'):
            lines.append(f"  Approve command: {fix_prop['suggested_command']}")
    rev_prop = record.get('review_proposal')
    if isinstance(rev_prop, dict):
        lines.append('')
        lines.append(
            f"Pending review proposal ({rev_prop.get('status', 'NEEDS_REVIEW_APPROVAL')}, "
            f"thread {rev_prop.get('thread_id')}):"
        )
        commit_part = f"Commit: {(rev_prop.get('candidate_commit') or '')[:12]} · " if rev_prop.get('candidate_commit') else ''
        lines.append(
            f"  {commit_part}Mode: {rev_prop.get('mode', '')} · "
            f"Action: {rev_prop.get('target_action', '')} · "
            f"Pushed: {'yes' if rev_prop.get('pushed') else 'no'} · "
            f"Replied: {'yes' if rev_prop.get('replied') else 'no'}"
        )
        if rev_prop.get('comment_path'):
            loc = f"{rev_prop['comment_path']}:{rev_prop['comment_line']}" if rev_prop.get('comment_line') else rev_prop['comment_path']
            lines.append(f"  Location: {loc} (by @{rev_prop.get('comment_author') or 'reviewer'})")
        if rev_prop.get('changed_files'):
            lines.append('  Changed files: ' + ', '.join(str(p) for p in rev_prop['changed_files'][:10]))
        if rev_prop.get('reply_body'):
            first_line = str(rev_prop['reply_body']).splitlines()[0][:240]
            lines.append(f"  Draft reply: {first_line}")
        if rev_prop.get('suggested_command'):
            lines.append(f"  Approve command: {rev_prop['suggested_command']}")
    if record.get('backlog_items'):
        lines.append('')
        lines.append('Linked backlog items: ' + ', '.join(str(x) for x in record['backlog_items']))
    receipts = list(record.get('receipts') or [])
    if receipts:
        lines.append('')
        lines.append(f'Triage receipts ({len(receipts)}, untrusted CI log evidence):')
        for leaf in receipts[-3:]:
            data = _read_receipt(leaf)
            if not isinstance(data, dict):
                lines.append(f'  - {leaf} (unreadable)')
                continue
            lines.append(f"  - {leaf}: class={data.get('class')} rule={data.get('rule')} untrusted={data.get('untrusted', True)}")
            for ev in (data.get('evidence') or [])[:6]:
                lines.append(f'      {str(ev)[:200]}')
    return '\n'.join(lines)


def format_alert_detail(key, alert):
    lines = [
        f"Alert key: {key}",
        f"Repository: {alert.get('repo', '')}",
        f"Workflow: {alert.get('workflow', '')} ({alert.get('branch', '')})",
        f"Commit: {alert.get('commit', '')}",
    ]
    if alert.get('url'):
        lines.append(f"URL: {alert['url']}")
    if alert.get('errors'):
        lines.append('')
        lines.append('Untrusted CI failure excerpt:')
        for err in alert['errors'][-10:]:
            lines.append(f'  {str(err)[:220]}')
    return '\n'.join(lines)


class ShipPanel(SupportPanel):
    """Read-only inspection and explicit actions for tracked pull requests and CI alerts (SPEC-OS-SHIP-001)."""
    BINDINGS = [Binding('escape', 'close', 'Back', priority=True)]
    DEFAULT_CSS = '''
    ShipPanel #ship-summary { height: auto; max-height: 2; }
    ShipPanel #ship-list { height: 1fr; min-height: 4; border: none; }
    ShipPanel #ship-detail { height: 1fr; min-height: 5; border: none; }
    ShipPanel #ship-status { height: auto; max-height: 3; }
    ShipPanel .panel-actions Button { min-width: 10; }
    '''

    def __init__(self, project_root, *, on_ship_branch=None):
        super().__init__()
        self.project_root = Path(project_root)
        self.on_ship_branch = on_ship_branch
        self.rows = []  # [('ship'|'alert', key, payload)]
        self.working = False

    def compose(self):
        with Vertical(classes='support-body'):
            with Horizontal(classes='panel-header'):
                yield Static('Ship · pull requests & CI', classes='panel-title')
                yield Button('Back · Esc', id='ship-close')
            yield Static('Loading tracked pull requests and CI alerts…', id='ship-summary', markup=False)
            yield OptionList(id='ship-list', markup=False)
            yield TextArea('', read_only=True, id='ship-detail')
            yield Static('Read-only status from ships.json and alerts.json; no model calls.', id='ship-status', markup=False)
            with Horizontal(classes='panel-actions'):
                yield Button('Ship branch', id='ship-start', classes='panel-primary')
                yield Button('Refresh', id='ship-refresh')
                yield Button('Prune gone', id='ship-prune')
                yield Button('Dismiss alert', id='ship-dismiss', disabled=True)

    def on_mount(self):
        self.reload_items()
        if self.rows:
            self.query_one('#ship-list', OptionList).focus()

    def action_close(self):
        self.dismiss(None)

    def reload_items(self):
        ships = ship_state.list_ships()
        alerts = ci_watch.alert_entries()
        self.rows = [('ship', k, rec) for k, rec in ships] + [('alert', k, a) for k, a in alerts]
        active = sum(1 for _, rec in ships if rec.get('state') not in ship_state.TERMINAL_STATES)
        fixes = sum(1 for _, rec in ships if ship_state.has_pending_fix_proposal(rec))
        reviews = sum(1 for _, rec in ships if ship_state.has_pending_review_proposal(rec))
        reverts = sum(1 for _, rec in ships if ship_state.has_pending_revert_proposal(rec))
        fix_part = f' · {fixes} fix proposal(s)' if fixes else ''
        review_part = f' · {reviews} review proposal(s)' if reviews else ''
        revert_part = f' · {reverts} revert proposal(s)' if reverts else ''
        summary = f'{len(ships)} tracked PR(s) ({active} active){fix_part}{review_part}{revert_part} · {len(alerts)} open CI alert(s)'
        self.query_one('#ship-summary', Static).update(plain(summary))
        options = []
        for kind, key, item in self.rows:
            if kind == 'ship':
                state = item.get('state', 'UNKNOWN')
                after = item.get('after_merge') if isinstance(item.get('after_merge'), dict) else None
                pending_fix = ship_state.has_pending_fix_proposal(item)
                pending_review = ship_state.has_pending_review_proposal(item)
                pending_revert = ship_state.has_pending_revert_proposal(item)
                icon = '!' if (pending_revert or pending_fix or pending_review) else STATE_ICON.get(state, '·')
                sub = (
                    item.get('substate')
                    or item.get('class')
                    or (f"after-merge:{after['status']}" if after and after.get('status') else '')
                )
                tag = f'{state}/{sub}' if sub else state
                num = f"#{item['number']}" if item.get('number') is not None else '(preflight)'
                repo = item.get('repo') or Path(item.get('repo_dir') or '.').name
                branch = item.get('branch') or ''
                suffix = (
                    (' · FIX?' if pending_fix else '')
                    + (' · REVIEW?' if pending_review else '')
                    + (' · REVERT?' if pending_revert else '')
                )
                options.append(Text(plain(f'{icon} [{tag}] {repo} {num}' + (f' ({branch})' if branch else '') + suffix)))
            else:
                options.append(Text(plain(f"! [ALERT] {item.get('repo', '')} · {item.get('workflow', '')} ({item.get('branch', '')})")))
        menu = self.query_one('#ship-list', OptionList)
        menu.set_options(options)
        if options:
            menu.highlighted = 0
            self._show_index(0)
        else:
            self.query_one('#ship-detail', TextArea).load_text(
                'No pull requests or CI alerts recorded yet.\n\n'
                'Use Ship branch below, or run `tare ship` in a Git branch, to open or adopt a pull request '
                'and track its CI state and triage receipts here.'
            )
            self.query_one('#ship-dismiss', Button).disabled = True

    def _show_index(self, index):
        if index is None or not 0 <= index < len(self.rows):
            self.query_one('#ship-dismiss', Button).disabled = True
            return
        kind, key, item = self.rows[index]
        text = format_ship_detail(key, item) if kind == 'ship' else format_alert_detail(key, item)
        self.query_one('#ship-detail', TextArea).load_text(text)
        self.query_one('#ship-dismiss', Button).disabled = self.working or kind != 'alert'

    def on_option_list_option_highlighted(self, event):
        if event.option_list.id == 'ship-list':
            self._show_index(event.option_index)

    def _set_working(self, busy):
        self.working = busy
        for name in ('ship-start', 'ship-refresh', 'ship-prune'):
            self.query_one('#' + name, Button).disabled = busy
        idx = self.query_one('#ship-list', OptionList).highlighted
        is_alert = idx is not None and 0 <= idx < len(self.rows) and self.rows[idx][0] == 'alert'
        self.query_one('#ship-dismiss', Button).disabled = busy or not is_alert

    async def on_button_pressed(self, event):
        event.stop()
        bid = event.button.id
        if bid == 'ship-close':
            self.action_close()
            return
        if bid == 'ship-refresh':
            self.reload_items()
            self.query_one('#ship-status', Static).update('Refreshed ships.json and alerts.json.')
            return
        if bid == 'ship-start':
            if self.on_ship_branch is not None:
                self.dismiss('ship-branch')
                self.on_ship_branch()
            else:
                self.query_one('#ship-status', Static).update('Run `tare ship` or select SHIP flow to ship this branch.')
            return
        if bid == 'ship-prune':
            self._set_working(True)
            self.query_one('#ship-status', Static).update('Checking alerts whose pull request or repository is gone…')
            try:
                removed = await asyncio.to_thread(ci_watch.prune)
                if self.is_mounted:
                    self.reload_items()
                    self.query_one('#ship-status', Static).update(f'Pruned {removed} alert(s) whose subject is gone.')
            except Exception as exc:
                if self.is_mounted:
                    self.query_one('#ship-status', Static).update('Prune unavailable: ' + str(exc))
            finally:
                if self.is_mounted:
                    self._set_working(False)
            return
        if bid == 'ship-dismiss':
            idx = self.query_one('#ship-list', OptionList).highlighted
            if idx is None or not 0 <= idx < len(self.rows) or self.rows[idx][0] != 'alert':
                return
            key = self.rows[idx][1]
            self._set_working(True)
            try:
                await asyncio.to_thread(ci_watch.update, lambda alerts: alerts.pop(key, None))
                if self.is_mounted:
                    self.reload_items()
                    self.query_one('#ship-status', Static).update(f'Dismissed alert {key}.')
            except Exception as exc:
                if self.is_mounted:
                    self.query_one('#ship-status', Static).update('Dismiss failed: ' + str(exc))
            finally:
                if self.is_mounted:
                    self._set_working(False)
