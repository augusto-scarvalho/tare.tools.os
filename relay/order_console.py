"""Small scheduling and bounded GraphPatch form for the existing console; Backlog owns graph mutation."""
import asyncio
import copy
from datetime import datetime, timezone
from time import monotonic

from graph_backlog.jsonutil import sha256_canonical
from textual import work
from textual.widgets import Input, Select, Button, Static
from . import graph_patch, work_order, work_replacement
from .console_backend import require_control_graph
from .console_output import SelectableMessage, plain


class OrderConsole:
    def order_form(self):
        selected = self.selection()
        return (selected.root, selected.work, str(self.query_one('#order-priority', Select).value),
                self.query_one('#order-prerequisites', Input).value)

    def order_snapshot(self):
        return {**copy.deepcopy(self.order_draft), 'reason': self.query_one('#order-reason', Input).value}

    def restore_order(self, value):
        self.order_draft = copy.deepcopy(value)
        self.query_one('#order-reason', Input).value = value.get('reason', '')
        self.reviewed_order = self.order_loaded = None
        self.order_review_started = None
        self.show_order_draft()

    def show_order_draft(self):
        rows = [key+': '+edit['priority']+' · after '+(', '.join(edit['prerequisites']) or 'none')
                for key, edit in self.order_draft.get('edits', {}).items()]
        rows += [key+': group '+grp.get('cluster', '')+' · '+grp.get('horizon', '')
                 for key, grp in self.order_draft.get('groups', {}).items()]
        rows += ['+ '+item['id']+': '+item['title']+' ['+item['cluster']+' · '+item['horizon']+' · '+item['priority']
                 +(' · after '+', '.join(item['depends_on']) if item.get('depends_on') else '')+']'
                 for item in self.order_draft.get('creates', [])]
        rows += [old+' → '+new for old, new in self.order_draft.get('replacements', {}).items()]
        self.query_one('#order-staged', Static).update('\n'.join(rows) or 'No scheduling changes staged.')
        self.query_one('#confirm-order', Button).disabled = self.busy or self.reviewed_order is None

    @work(exclusive=True, group='order-load')
    async def load_order(self):
        if self.busy: return
        selected = self.selection(); self.order_loaded = None
        try:
            require_control_graph(selected)
            current = await asyncio.to_thread(graph_patch.current, selected.work)
            if self.busy or selected != self.selection(): return
            self.query_one('#order-priority', Select).value = current['priority']
            self.query_one('#order-prerequisites', Input).value = ', '.join(current['prerequisites'])
            self.query_one('#order-cluster', Input).value = current['cluster']
            if current['horizon'] not in graph_patch.HORIZONS:
                raise ValueError(f"Unsupported Work horizon {current['horizon']!r}; use one of {graph_patch.HORIZONS}.")
            self.query_one('#order-horizon', Select).value = current['horizon']
            self.order_loaded = (selected.root, selected.work)
            self.set_status('Edit priority/prerequisites or cluster/horizon and stage this Work. Add other Works before previewing the set.')
        except Exception as exc: self.set_status('Scheduling unavailable: '+str(exc))

    def stage_order(self):
        if self.busy: return
        root, key, priority, raw = self.order_form()
        if self.order_loaded != (root, key):
            self.set_status('Load current scheduling for this Work first.'); return
        if self.order_draft.get('root', root) != root:
            self.set_status('Clear the scheduling draft before changing project.'); return
        if self.order_draft.get('replacements'):
            self.set_status('Apply or clear the replacement review before staging scheduling changes.'); return
        deps = [v.strip() for v in raw.split(',') if v.strip()]
        self.order_draft = {**self.order_snapshot(), 'root': root,
            'edits': {**self.order_draft.get('edits', {}), key: {'priority': priority, 'prerequisites': deps}}}
        self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
        self.checkpoint('order_draft_saved', required=False)

    def stage_group(self):
        if self.busy: return
        selected = self.selection()
        root, key = selected.root, selected.work
        if self.order_loaded != (root, key):
            self.set_status('Load current scheduling for this Work first.'); return
        if self.order_draft.get('root', root) != root:
            self.set_status('Clear the scheduling draft before changing project.'); return
        if self.order_draft.get('replacements'):
            self.set_status('Apply or clear the replacement review before staging group changes.'); return
        cluster = self.query_one('#order-cluster', Input).value.strip()
        horizon = str(self.query_one('#order-horizon', Select).value)
        if not cluster:
            self.set_status('Enter a non-empty cluster name before staging a group change.'); return
        self.order_draft = {**self.order_snapshot(), 'root': root,
            'groups': {**self.order_draft.get('groups', {}), key: {'cluster': cluster, 'horizon': horizon}}}
        self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
        self.checkpoint('order_draft_saved', required=False)

    def stage_create(self):
        if self.busy: return
        selected = self.selection(); root = selected.root
        if self.order_draft.get('root', root) != root:
            self.set_status('Clear the scheduling draft before changing project.'); return
        if self.order_draft.get('replacements'):
            self.set_status('Apply or clear the replacement review before staging a new Work.'); return
        nid = self.query_one('#create-work-id', Input).value.strip()
        title = self.query_one('#create-work-title', Input).value.strip()
        cluster = self.query_one('#create-work-cluster', Input).value.strip() or 'general'
        priority = str(self.query_one('#create-work-priority', Select).value)
        horizon = str(self.query_one('#create-work-horizon', Select).value)
        deps = [v.strip() for v in self.query_one('#create-work-deps', Input).value.split(',') if v.strip()]
        if not nid or not title:
            self.set_status('Enter a new Work ID and title before staging creation.'); return
        creates = [c for c in self.order_draft.get('creates', []) if c['id'] != nid]
        creates.append({'id': nid, 'title': title, 'cluster': cluster, 'priority': priority,
                        'horizon': horizon, 'depends_on': deps})
        self.order_draft = {**self.order_snapshot(), 'root': root, 'creates': creates}
        self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
        self.checkpoint('order_draft_saved', required=False)

    def stage_replacement(self):
        if self.busy: return
        selected = self.selection(); successor = self.query_one('#replacement-work', Input).value.strip()
        if not selected.work or not successor:
            self.set_status('Select the old Work and enter its existing successor ID.'); return
        if (self.order_draft.get('edits') or self.order_draft.get('groups') or self.order_draft.get('creates')
                or self.order_draft.get('root', selected.root) != selected.root):
            self.set_status('Apply or clear the current review before staging replacements.'); return
        self.order_draft = {**self.order_snapshot(), 'root': selected.root,
            'replacements': {**self.order_draft.get('replacements', {}), selected.work: successor}}
        self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
        self.checkpoint('order_draft_saved', required=False)

    def clear_order(self):
        if not self.busy:
            reviewed = self.reviewed_order
            observation = self.order_review_observation(reviewed[1], 'withdrawn') if reviewed else None
            self.restore_order({})
            self.checkpoint('order_draft_saved', {'review_observation': observation}, required=False)

    @work(exclusive=True, group='order-preview')
    async def preview_order(self):
        if self.busy: return
        self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
        selected = self.selection(); draft = self.order_snapshot()
        try:
            require_control_graph(selected)
            if draft.get('root') != selected.root:
                raise ValueError('Stage scheduling or GraphPatch changes for the selected project first.')
            if draft.get('replacements'):
                owner = work_replacement
                payload = draft['replacements']
                work_ids = sorted(payload)
            elif draft.get('creates') or draft.get('groups'):
                owner = graph_patch
                payload = {}
                if draft.get('creates'): payload['create'] = draft['creates']
                if draft.get('edits'): payload['reorder'] = draft['edits']
                if draft.get('groups'): payload['group'] = draft['groups']
                work_ids = sorted(
                    {c['id'] for c in draft.get('creates', [])}
                    | set(draft.get('edits', {}))
                    | set(draft.get('groups', {}))
                )
            else:
                owner = work_order
                payload = draft.get('edits', {})
                work_ids = sorted(payload)
            view = await asyncio.to_thread(owner.preview, selected.root, payload, draft.get('reason', ''))
            if self.busy or selected != self.selection() or draft != self.order_snapshot(): return
            self.reviewed_order = (draft, view)
            # An owner diff is plain text: Markdown collapses its before/after rows.
            self.query_one('#output').append(SelectableMessage(plain(owner.render(view)),
                markup=False, classes='message scheduling-review'))
            self.show_order_draft()
            self.order_review_started = (monotonic(), datetime.now(timezone.utc).isoformat())
            body = view.get('order') or view.get('replacement') or view['patch']
            self.checkpoint('order_previewed', {'proposal_sha256': view['sha256'],
                'base_revision': body['base_revision'],
                'work_ids': work_ids}, required=False)
            self.set_status('Review scheduling changes and blockers, then Confirm. No work has started.')
        except Exception as exc: self.set_status('Scheduling preview refused: '+str(exc))

    def confirm_order(self):
        if self.busy or not self.reviewed_order: return
        draft, view = self.reviewed_order
        if draft != self.order_snapshot() or draft['root'] != self.selection().root:
            self.reviewed_order = None; self.order_review_started = None; self.show_order_draft()
            self.set_status('Scheduling draft changed; preview again.'); return
        observation = self.order_review_observation(view, 'confirmed')
        self.controls(True); self.query_one('#cancel', Button).disabled = True
        self.apply_order(draft, view, observation)

    def order_review_observation(self, view, decision):
        started = getattr(self, 'order_review_started', None)
        return {'measurement': 'console_preview_ready_to_decision', 'proposal_sha256': view['sha256'],
            'preview_ready_at': started[1] if started else None,
            'decision_at': datetime.now(timezone.utc).isoformat(), 'decision': decision,
            'elapsed_ms': round(max(0, monotonic()-started[0])*1000, 3) if started else None,
            'actor': 'unattributed'}

    @work(group='execution')
    async def apply_order(self, draft, view, observation):
        try:
            require_control_graph(self.selection())
            if 'replacement' in view:
                owner, kind = work_replacement, 'work_replacement'
                done_msg = 'Works replaced. Continue demand follows confirmed successors.'
            elif 'patch' in view:
                owner, kind = graph_patch, 'graph_patch'
                done_msg = 'GraphPatch applied. Work graph updated with recoverable receipt.'
            else:
                owner, kind = work_order, 'work_order'
                done_msg = 'Scheduling updated. Continue demand uses the new priorities and prerequisites.'
            result = await self.confirmed_mutation(kind+'_requested',
                {'sha256': view['sha256'], 'draft_sha256': sha256_canonical(draft),
                 'review_observation': observation}, owner.apply, view)
            self.last_result = result
            self.restore_order({})
            self.checkpoint(kind+'_applied', result, required=False)
            self.set_status(done_msg)
        except Exception as exc:
            # A refused/uncertain apply no longer has a confirmable preview.
            # Preserve the draft; a fresh preview rechecks graph and execution.
            self.reviewed_order = self.order_review_started = None
            self.set_status('Scheduling not confirmed: '+str(exc))
        finally:
            self.controls(False); self.show_order_draft()
            if self.close_after_run: self.exit()
