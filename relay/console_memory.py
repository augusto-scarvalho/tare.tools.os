"""/memory panel: manage project_gotcha advisory notes (MEM-04) and finite consolidation (MEM-06)."""
from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.text import Text
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TabbedContent, TabPane, TextArea

from . import advisory_memory as mem
from .console_output import plain
from .console_panels import SupportPanel


def _csv_items(raw: str) -> list[str]:
    return [part.strip() for part in (raw or '').split(',') if part.strip()]


def _format_note_detail(info: dict[str, Any]) -> str:
    note = info['note']
    ev = info['evaluation']
    lines = [
        f"ID: {note['note_id']} · Chain: {note['chain_root']} · Revision: r{note['revision']}",
        f"Title: {note['title']}",
        f"Status: {ev['status'].upper()} · Review: {note['review_state']} · Origin: {note['origin']['kind']} ({note['origin']['recorded_by']})",
        f"Anchor: {note['anchor_mode']} · Scope: {', '.join(note['scope_paths']) or '(project-wide)'}",
        f"Created: {note['created_at_utc']} · Updated: {note['updated_at_utc']}",
    ]
    if note['cited_sources']:
        stale_map = {p['path']: p['reason'] for p in ev.get('stale_paths', ())}
        lines.append('Cited sources:')
        for src in note['cited_sources']:
            state = stale_map.get(src['path'], 'ok')
            lines.append(f"  - {src['path']} ({src['sha256'][:12]}) [{state}]")
    if note['anchor_mode'] == 'operational':
        lines.append(f"Operational reason: {note['unanchored_reason']}")
        lines.append(f"Expires (UTC): {note['expires_at_utc']}")
    if 'withdrawal' in note:
        w = note['withdrawal']
        lines.append(f"WITHDRAWN ({w.get('withdrawn_at_utc')} by {w.get('recorded_by')}): {w.get('reason')}")
    if note.get('archived'):
        lines.append(f"ARCHIVED: {note.get('archived_reason')}")
    if note.get('superseded_by'):
        lines.append(f"SUPERSEDED BY: {note['superseded_by']}")
    lines.extend(['', note['body']])
    if len(info.get('chain') or ()) > 1:
        chain_text = ' -> '.join(f"{c['note_id']}(r{c['revision']}:{c['status']})" for c in info['chain'])
        lines.extend(['', f'Revision chain: {chain_text}'])
    return '\n'.join(lines)


def _format_consolidation_detail(cand: dict[str, Any] | None) -> str:
    if not cand:
        return (
            'No consolidation batch planned yet.\n'
            'Press "Plan consolidation batch" to inspect finite deduplication, causal supersedes resolution, '
            'stale archiving, overlap warnings, and agent-note promotion without modifying active notes.'
        )
    p = cand['plan']
    lines = [
        f"Batch digest: {cand['batch_digest']} · Status: {cand['status']}"
        + (' (idempotent replay)' if cand.get('idempotent_replay') else ''),
        f"Created: {cand.get('created_at_utc')} · Batch notes: {len(p['batch_note_ids'])} · Next cursor: {p['next_cursor'] or '(end)'}",
        f"Excluded withdrawn: {len(p['excluded_withdrawn'])} · Superseded consumed: {len(p['superseded_consumed'])}",
        f"Promote/keep fresh: {len(p['promote_candidates'])} · Exact duplicates: {len(p['duplicates_collapsed'])} · "
        f"Stale to archive: {len(p['stale_for_archive'])}",
    ]
    to_promote = [x for x in p['promote_candidates'] if x['action'] == 'promote_to_consolidated_reviewed']
    if to_promote:
        lines.append('Agent notes to promote to operator-reviewed:')
        for item in to_promote:
            lines.append(f"  - {item['note_id']}: {item['title']}")
    if p['stale_for_archive']:
        lines.append('Stale notes to archive:')
        for item in p['stale_for_archive']:
            lines.append(f"  - {item['note_id']} ({', '.join(item['reasons'])}): {item['title']}")
    if p['overlap_warnings']:
        lines.append('Overlap warnings (review for redundancy or contradiction):')
        for w in p['overlap_warnings']:
            lines.append(f"  - {', '.join(w['note_ids'])} share {', '.join(w['shared_paths'])}")
    if cand.get('applied_receipt'):
        r = cand['applied_receipt']
        lines.append(
            f"Applied receipt: promoted={len(r['promoted'])}, imported={len(r['imported_findings'])}, "
            f"archived_duplicates={len(r['archived_duplicates'])}, archived_stale={len(r['archived_stale'])}"
        )
    if cand.get('discard_reason'):
        lines.append(f"Discarded: {cand['discard_reason']}")
    return '\n'.join(lines)


class MemoryPanel(SupportPanel):
    BINDINGS = [Binding('escape', 'close', 'Back', priority=True)]
    DEFAULT_CSS = '''
    MemoryPanel #mem-tabs, MemoryPanel #mem-tabs > ContentSwitcher, MemoryPanel TabPane { height: 1fr; }
    MemoryPanel TabPane { padding: 0; overflow-y: auto; }
    MemoryPanel #mem-toggles { height: auto; }
    MemoryPanel #mem-toggles Checkbox { height: auto; border: none; padding: 0; margin-right: 2; }
    MemoryPanel #mem-summary { height: auto; max-height: 2; }
    MemoryPanel #mem-filter-row { height: auto; }
    MemoryPanel #mem-filter { width: 22; }
    MemoryPanel #mem-list { height: 4; min-height: 2; border: none; }
    MemoryPanel #mem-detail { height: 1fr; min-height: 2; border: none; }
    MemoryPanel #mem-action-input { height: 1; border: none; }
    MemoryPanel #mem-new-title, MemoryPanel #mem-new-cited, MemoryPanel #mem-new-meta { height: 1; border: none; }
    MemoryPanel #mem-new-body { height: 1fr; min-height: 2; border: none; }
    MemoryPanel #mem-cons-detail { height: 1fr; min-height: 2; border: none; }
    MemoryPanel #mem-status { height: auto; max-height: 2; }
    MemoryPanel .panel-actions { height: auto; }
    MemoryPanel .panel-actions Button { min-width: 8; padding: 0 1; margin-left: 1; }
    '''

    def __init__(self, workspace_root: str | Path, *, storage_dir: str | Path | None = None):
        super().__init__()
        self.workspace_root = Path(workspace_root).resolve()
        self.storage_dir = Path(storage_dir).resolve() if storage_dir is not None else None
        self._rows: list[dict[str, Any]] = []
        self._selected_note_id: str | None = None
        self._current_consolidation: dict[str, Any] | None = None
        self._cfg_enabled: bool | None = None
        self._cfg_require_review: bool | None = None

    def compose(self):
        with Vertical(classes='support-body'):
            with Horizontal(classes='panel-header'):
                yield Static('Project advisory memory (project_gotcha · authority=NONE)', classes='panel-title')
                yield Button('Back · Esc', id='mem-close')
            with Horizontal(id='mem-toggles'):
                yield Checkbox('Enable project advisory notes', False, id='mem-enabled')
                yield Checkbox('Require review before projecting agent notes', False, id='mem-require-review')
            yield Static('Loading advisory memory…', id='mem-summary')
            with TabbedContent(id='mem-tabs'):
                with TabPane('Notes', id='mem-tab-notes'):
                    with Horizontal(id='mem-filter-row'):
                        yield Select(
                            [
                                ('All notes', 'all'),
                                ('Active', 'active'),
                                ('Stale', 'stale'),
                                ('Withdrawn', 'withdrawn'),
                                ('Superseded', 'superseded'),
                                ('Archived', 'archived'),
                            ],
                            value='all',
                            allow_blank=False,
                            id='mem-filter',
                        )
                        yield Button('Refresh', id='mem-refresh')
                    yield OptionList(id='mem-list')
                    yield TextArea('', read_only=True, id='mem-detail')
                    yield Input(
                        placeholder='Withdraw reason (required for Withdraw) or updated body (optional for Re-anchor/Supersede)',
                        id='mem-action-input',
                    )
                    with Horizontal(classes='panel-actions'):
                        yield Button('Approve', id='mem-approve', disabled=True)
                        yield Button('Re-anchor / Supersede', id='mem-reanchor', disabled=True)
                        yield Button('Withdraw', id='mem-withdraw', disabled=True, classes='panel-danger')
                with TabPane('New note', id='mem-tab-create'):
                    yield Input(placeholder='New operator note title (max 160 chars)', id='mem-new-title')
                    yield Input(
                        placeholder='Cited project files (comma-separated) — leave empty for operational note',
                        id='mem-new-cited',
                    )
                    yield Input(
                        placeholder='Scope path prefixes (comma-separated) or operational reason if no cited files',
                        id='mem-new-meta',
                    )
                    yield TextArea('', id='mem-new-body')
                    with Horizontal(classes='panel-actions'):
                        yield Button('Save operator note', id='mem-create-btn')
                with TabPane('Consolidate', id='mem-tab-consolidate'):
                    yield TextArea('', read_only=True, id='mem-cons-detail')
                    with Horizontal(classes='panel-actions'):
                        yield Button('Plan consolidation batch', id='mem-cons-plan')
                        yield Button('Apply batch', id='mem-cons-apply', disabled=True)
                        yield Button('Discard batch', id='mem-cons-discard', disabled=True, classes='panel-danger')
            yield Static('', id='mem-status')

    def on_mount(self) -> None:
        self.reload_all()

    def action_close(self) -> None:
        self.dismiss(None)

    def _set_status(self, message: str) -> None:
        if self.is_mounted:
            self.query_one('#mem-status', Static).update(plain(message))

    def _current_filter(self) -> str:
        val = self.query_one('#mem-filter', Select).value
        return str(val) if isinstance(val, str) and val else 'all'

    def reload_all(self, *, select_note_id: str | None = None) -> None:
        try:
            cfg = mem.get_config(self.workspace_root, storage_dir=self.storage_dir)
            all_rows = mem.list_notes(self.workspace_root, status_filter='all', storage_dir=self.storage_dir)
            proj = mem.project_advisory_notes(self.workspace_root, storage_dir=self.storage_dir)
            consolidations = mem.list_consolidations(self.workspace_root, storage_dir=self.storage_dir)
        except (OSError, ValueError) as exc:
            self._set_status(f'Could not load advisory memory: {exc}')
            return

        self._cfg_enabled = bool(cfg['enabled'])
        self._cfg_require_review = bool(cfg['require_review_before_projection'])
        cb_enabled = self.query_one('#mem-enabled', Checkbox)
        with cb_enabled.prevent(Checkbox.Changed):
            cb_enabled.value = self._cfg_enabled
        cb_review = self.query_one('#mem-require-review', Checkbox)
        with cb_review.prevent(Checkbox.Changed):
            cb_review.value = self._cfg_require_review

        counts = {'active': 0, 'stale': 0, 'withdrawn': 0}
        agent_active = 0
        for row in all_rows:
            st = row['evaluation']['status']
            if st in counts:
                counts[st] += 1
            if st == 'active' and row['note']['review_state'] == 'unreviewed':
                agent_active += 1
        self.query_one('#mem-summary', Static).update(plain(
            f"Opt-in: {'ON' if cfg['enabled'] else 'OFF'} · "
            f"{counts['active']} active ({agent_active} agent) · {counts['stale']} stale · {counts['withdrawn']} withdrawn · "
            f"Projection: {len(proj['notes'])} note(s), {proj['bytes']}/{mem.MAX_PROJECTION_BYTES} B"
        ))

        flt = self._current_filter()
        self._rows = [r for r in all_rows if flt == 'all' or r['evaluation']['status'] == flt]
        opt_list = self.query_one('#mem-list', OptionList)
        opt_list.clear_options()
        for row in self._rows:
            note = row['note']
            ev = row['evaluation']
            badge = f"[{ev['status'].upper()}/{'agent' if note['review_state'] == 'unreviewed' else 'rev'}]"
            opt_list.add_option(Text(plain(f"{badge} {note['note_id']} r{note['revision']} · {note['title']}")))

        target_id = select_note_id or self._selected_note_id
        chosen_idx: int | None = None
        if target_id:
            for idx, row in enumerate(self._rows):
                if row['note']['note_id'] == target_id:
                    chosen_idx = idx
                    break
        if chosen_idx is None and self._rows:
            chosen_idx = 0
        if chosen_idx is not None:
            opt_list.highlighted = chosen_idx
            self._show_note(self._rows[chosen_idx]['note']['note_id'])
        else:
            self._selected_note_id = None
            self.query_one('#mem-detail', TextArea).load_text('No advisory notes match the current filter.')
            self._sync_note_buttons(None, None)

        if self._current_consolidation is None and consolidations:
            pending = next((c for c in consolidations if c.get('status') in {'PENDING_REVIEW', 'APPLYING'}), None)
            self._current_consolidation = pending or consolidations[0]
        elif self._current_consolidation is not None:
            cur_bd = self._current_consolidation.get('batch_digest')
            refreshed = next((c for c in consolidations if c.get('batch_digest') == cur_bd), None)
            if refreshed is not None:
                self._current_consolidation = refreshed
        self._sync_consolidation_ui()

    def _show_note(self, note_id: str) -> None:
        self._selected_note_id = note_id
        try:
            info = mem.inspect_note(self.workspace_root, note_id, storage_dir=self.storage_dir)
        except (OSError, ValueError) as exc:
            self.query_one('#mem-detail', TextArea).load_text(plain(f'Could not inspect note: {exc}'))
            self._sync_note_buttons(None, None)
            return
        self.query_one('#mem-detail', TextArea).load_text(plain(_format_note_detail(info)))
        self._sync_note_buttons(info['note'], info['evaluation'])

    def _sync_note_buttons(self, note: dict[str, Any] | None, ev: dict[str, Any] | None) -> None:
        st = (ev or {}).get('status')
        can_approve = bool(note and st == 'active' and note.get('review_state') == 'unreviewed')
        can_reanchor = bool(note and st in {'active', 'stale'})
        can_withdraw = bool(note and st != 'withdrawn')
        self.query_one('#mem-approve', Button).disabled = not can_approve
        self.query_one('#mem-reanchor', Button).disabled = not can_reanchor
        self.query_one('#mem-withdraw', Button).disabled = not can_withdraw

    def _sync_consolidation_ui(self) -> None:
        cand = self._current_consolidation
        self.query_one('#mem-cons-detail', TextArea).load_text(plain(_format_consolidation_detail(cand)))
        status = (cand or {}).get('status')
        self.query_one('#mem-cons-apply', Button).disabled = status not in {'PENDING_REVIEW', 'APPLYING'}
        self.query_one('#mem-cons-discard', Button).disabled = status != 'PENDING_REVIEW'

    def _next_consolidation_cursor(self) -> str | None:
        if self._current_consolidation and self._current_consolidation.get('status') == 'APPLIED':
            return (self._current_consolidation.get('plan') or {}).get('next_cursor')
        consolidations = mem.list_consolidations(self.workspace_root, storage_dir=self.storage_dir)
        applied = [c for c in consolidations if c.get('status') == 'APPLIED']
        if not applied:
            return None
        applied.sort(key=lambda c: (c.get('applied_at_utc') or '', c.get('batch_digest') or ''), reverse=True)
        return (applied[0].get('plan') or {}).get('next_cursor')

    def _focus_after_action(self, *preferred_ids: str) -> None:
        for wid in (*preferred_ids, '#mem-list', '#mem-refresh', '#mem-close'):
            try:
                widget = self.query_one(wid)
            except Exception:
                continue
            if not getattr(widget, 'disabled', False):
                widget.focus()
                return

    def on_checkbox_changed(self, event: Checkbox.Changed) -> None:
        event.stop()
        cid = event.checkbox.id
        try:
            if cid == 'mem-enabled':
                if bool(event.value) == self._cfg_enabled:
                    return
                cfg = mem.configure(self.workspace_root, enabled=bool(event.value), storage_dir=self.storage_dir)
                self._set_status(
                    'Project advisory notes enabled for new conversations and Works.'
                    if cfg['enabled'] else 'Project advisory notes disabled (existing notes preserved).'
                )
                self.reload_all()
            elif cid == 'mem-require-review':
                if bool(event.value) == self._cfg_require_review:
                    return
                cfg = mem.configure(
                    self.workspace_root, require_review_before_projection=bool(event.value), storage_dir=self.storage_dir
                )
                self._set_status(
                    'Strict mode ON: agent notes wait for approval in /memory before projecting.'
                    if cfg['require_review_before_projection']
                    else 'Auto agent mode ON: fresh agent notes project directly as agent_unreviewed.'
                )
                self.reload_all()
        except (OSError, ValueError) as exc:
            self._set_status(f'Could not update settings: {exc}')

    def on_select_changed(self, event: Select.Changed) -> None:
        event.stop()
        if event.select.id == 'mem-filter':
            self.reload_all()

    def on_option_list_option_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        event.stop()
        if event.option_list.id == 'mem-list' and 0 <= event.option_index < len(self._rows):
            self._show_note(self._rows[event.option_index]['note']['note_id'])

    def on_button_pressed(self, event: Button.Pressed) -> None:
        event.stop()
        bid = event.button.id
        if bid == 'mem-close':
            self.action_close()
            return
        if bid == 'mem-refresh':
            self.reload_all()
            self._set_status('Refreshed advisory memory.')
            return
        try:
            if bid == 'mem-approve' and self._selected_note_id:
                approved = mem.approve_note(
                    self.workspace_root, self._selected_note_id, recorded_by='operator_tui', storage_dir=self.storage_dir
                )
                self.reload_all(select_note_id=approved['note_id'])
                self._set_status(f"Approved note {approved['note_id']} (operator-reviewed).")
                self._focus_after_action('#mem-reanchor', '#mem-list')
            elif bid == 'mem-reanchor' and self._selected_note_id:
                body_override = self.query_one('#mem-action-input', Input).value.strip() or None
                res = mem.supersede_note(
                    self.workspace_root,
                    self._selected_note_id,
                    body=body_override,
                    reanchor=True,
                    recorded_by='operator_tui',
                    storage_dir=self.storage_dir,
                )
                self.query_one('#mem-action-input', Input).value = ''
                self.reload_all(select_note_id=res['note']['note_id'])
                self._set_status(f"Created revision r{res['note']['revision']} ({res['note']['note_id']}).")
                self._focus_after_action('#mem-list')
            elif bid == 'mem-withdraw' and self._selected_note_id:
                reason = self.query_one('#mem-action-input', Input).value.strip()
                if not reason:
                    self._set_status('Enter a short withdrawal reason in the input box above before withdrawing.')
                    self.query_one('#mem-action-input', Input).focus()
                    return
                wd = mem.withdraw_note(
                    self.workspace_root,
                    self._selected_note_id,
                    reason=reason,
                    recorded_by='operator_tui',
                    storage_dir=self.storage_dir,
                )
                self.query_one('#mem-action-input', Input).value = ''
                self.reload_all(select_note_id=wd['note_id'])
                self._set_status(f"Withdrawn note {wd['note_id']} (v2 tombstone recorded).")
                self._focus_after_action('#mem-list')
            elif bid == 'mem-create-btn':
                title = self.query_one('#mem-new-title', Input).value.strip()
                cited = _csv_items(self.query_one('#mem-new-cited', Input).value)
                meta = self.query_one('#mem-new-meta', Input).value.strip()
                body = self.query_one('#mem-new-body', TextArea).text.strip()
                scope_paths = _csv_items(meta) if cited else []
                op_reason = None if cited else meta
                res = mem.create_note(
                    self.workspace_root,
                    title=title,
                    body=body,
                    origin_kind='operator_note',
                    cited_paths=cited,
                    scope_paths=scope_paths,
                    unanchored_reason=op_reason,
                    recorded_by='operator_tui',
                    storage_dir=self.storage_dir,
                )
                self.query_one('#mem-new-title', Input).value = ''
                self.query_one('#mem-new-cited', Input).value = ''
                self.query_one('#mem-new-meta', Input).value = ''
                self.query_one('#mem-new-body', TextArea).clear()
                self.reload_all(select_note_id=res['note']['note_id'])
                self._set_status(f"Saved operator note {res['note']['note_id']}: {res['note']['title']}")
            elif bid == 'mem-cons-plan':
                cursor = self._next_consolidation_cursor()
                cand = mem.plan_consolidation(
                    self.workspace_root, after_cursor=cursor, storage_dir=self.storage_dir
                )
                self._current_consolidation = cand
                self._sync_consolidation_ui()
                self._set_status(f"Planned consolidation batch {cand['batch_digest']}.")
                self._focus_after_action('#mem-cons-apply', '#mem-cons-plan')
            elif bid == 'mem-cons-apply' and self._current_consolidation:
                applied = mem.apply_consolidation(
                    self.workspace_root,
                    self._current_consolidation['batch_digest'],
                    recorded_by='operator_tui',
                    storage_dir=self.storage_dir,
                )
                self._current_consolidation = applied
                self.reload_all()
                self._set_status(f"Applied consolidation batch {applied['batch_digest']}.")
                self._focus_after_action('#mem-cons-plan', '#mem-close')
            elif bid == 'mem-cons-discard' and self._current_consolidation:
                disc = mem.discard_consolidation(
                    self.workspace_root,
                    self._current_consolidation['batch_digest'],
                    reason='Discarded by operator in /memory',
                    recorded_by='operator_tui',
                    storage_dir=self.storage_dir,
                )
                self._current_consolidation = disc
                self._sync_consolidation_ui()
                self._set_status(f"Discarded consolidation batch {disc['batch_digest']}.")
                self._focus_after_action('#mem-cons-plan', '#mem-close')
        except (OSError, ValueError) as exc:
            self._set_status(str(exc))
