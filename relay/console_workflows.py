"""/workflows panel: inspect `.tare/workflows/*.json`, track Workflow IR v2 runs, and approve human gates."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import shlex
from typing import Any

from graph_backlog.jsonutil import sha256_canonical
from rich.text import Text
from textual import work
from textual.binding import Binding
from textual.containers import Horizontal, HorizontalScroll, Vertical
from textual.widgets import Button, Checkbox, Input, OptionList, Select, Static, TabbedContent, TabPane, TextArea

from . import workflow_engine as eng
from .console_images import SUFFIXES as IMAGE_SUFFIXES, ImagePreview
from .console_output import plain
from .console_panels import SupportPanel
from .workflow_ir_v2 import OP_HUMAN, render_compiled_v2, resolve_params

STATE_ICON = {
    'COMPLETED': '✓',
    'WAITING': '◔',
    'RUNNING': '◔',
    'READY': '○',
    'BLOCKED': '!',
    'NEEDS_RECONCILIATION': '!',
    'FAILED': '×',
    'DECLINED': '×',
    'UNKNOWN': '?',
}

MAX_GATE_PREVIEWS = 4


def parse_params_input(raw_text: str) -> tuple[dict[str, Any], bool]:
    """Parse optional workflow parameters from the TUI input box.

    Accepts either a JSON object (`{"prompt": "hero", "seed": 7}`) returning `(dict, False)`
    with native types, or shell-style `key=value` pairs (`prompt="green frog" seed=7`)
    returning `(dict, True)` for CLI-style type coercion via `resolve_params(..., from_cli=True)`.
    """
    text = (raw_text or '').strip()
    if not text:
        return {}, False
    if text.startswith('{'):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f'Invalid JSON params: {exc}') from exc
        if not isinstance(parsed, dict):
            raise ValueError('JSON params must be an object (e.g. {"prompt": "hero"}).')
        return parsed, False
    try:
        tokens = shlex.split(text)
    except ValueError as exc:
        raise ValueError(f'Could not parse params: {exc}') from exc
    out: dict[str, Any] = {}
    for tok in tokens:
        if '=' not in tok:
            raise ValueError(f'Expected key=value parameter (or JSON object), got {tok!r}.')
        key, val = tok.split('=', 1)
        key = key.strip()
        if not key:
            raise ValueError(f'Empty parameter name in {tok!r}.')
        out[key] = val
    return out, True


def _active_gate_of(state: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    """Return the first WAITING_FOR_HUMAN gate `(node_id, gate)` in plan order, else first HUMAN_DECLINED."""
    plan = state.get('plan') or {}
    nodes = state.get('nodes') or {}
    declined: tuple[str, dict[str, Any]] | None = None
    for pnode in plan.get('nodes') or []:
        if pnode.get('operator_ref') != OP_HUMAN:
            continue
        nid = pnode['id']
        gate = (nodes.get(nid) or {}).get('gate')
        if not isinstance(gate, dict):
            continue
        if gate.get('status') == 'WAITING_FOR_HUMAN':
            return nid, gate
        if gate.get('status') == 'HUMAN_DECLINED' and declined is None:
            declined = (nid, gate)
    return declined


def _confined_preview_path(raw: str, *, run_dir: Path | None, workspace_root: Path | None) -> Path | None:
    """Verify `raw` is a regular image file strictly inside `run_dir` or `workspace_root` with no symlinks."""
    try:
        raw_p = Path(raw)
        if not raw_p.is_absolute() or raw_p.is_symlink() or raw_p.suffix.lower() not in IMAGE_SUFFIXES:
            return None
        resolved = raw_p.resolve()
        if not resolved.is_file():
            return None
    except OSError:
        return None
    roots = []
    for r in (run_dir, workspace_root):
        if r is not None:
            try:
                rp = Path(r)
                if not rp.is_symlink() and rp.is_dir():
                    roots.append(rp.resolve())
            except OSError:
                continue
    for root in roots:
        try:
            # Reject any symlink on the lexical path from `root` to `raw_p`, as well as targets outside `root`.
            rel = raw_p.relative_to(root)
        except ValueError:
            try:
                rel = resolved.relative_to(root)
            except ValueError:
                continue
        candidate = root / rel
        try:
            eng._assert_no_symlink_chain(root, candidate, 'WORKFLOW_V2_PREVIEW_SYMLINK')
            if candidate.resolve() == resolved and candidate.is_file():
                return resolved
        except (ValueError, OSError):
            continue
    return None


def _gate_image_paths(gate: dict[str, Any], *, run_dir: Path | None = None,
                      workspace_root: Path | None = None,
                      limit: int = MAX_GATE_PREVIEWS) -> list[tuple[str, Path, str]]:
    """Collect up to `limit` unique confined image artifact `(label, path, sha256)` tuples from a human gate."""
    candidates: list[tuple[str, str, str]] = []
    choices = gate.get('choices') or {}
    if isinstance(choices, dict):
        for cid, info in choices.items():
            if isinstance(info, dict) and info.get('path'):
                candidates.append((str(cid), str(info['path']), str(info.get('sha256') or '')))
    for item in gate.get('review_artifacts') or []:
        if isinstance(item, dict) and item.get('path'):
            label = str(item.get('ref') or Path(str(item['path'])).name)
            candidates.append((label, str(item['path']), str(item.get('sha256') or '')))
    seen: set[str] = set()
    out: list[tuple[str, Path, str]] = []
    for label, raw, digest in candidates:
        p = _confined_preview_path(raw, run_dir=run_dir, workspace_root=workspace_root)
        if p is None:
            continue
        key = os.path.normcase(str(p))
        if key in seen:
            continue
        seen.add(key)
        out.append((label, p, digest))
        if len(out) >= limit:
            break
    return out


def format_run_detail(state: dict[str, Any]) -> str:
    """Render bounded, operator-readable per-node progress, gates, and artifacts for a Workflow IR v2 run."""
    plan = state.get('plan') or {}
    nodes = state.get('nodes') or {}
    lines = [
        f"Workflow: {state.get('workflow_id', '')}" + (f" — {plan['title']}" if plan.get('title') else ''),
        f"Run ID: {state.get('run_id', '')}",
        f"Status: {state.get('status', 'UNKNOWN')}" + (f" ({state['reason']})" if state.get('reason') else ''),
        f"Run dir: {state.get('run_dir', '')}",
        f"Plan sha256: {str(state.get('workflow_sha256') or '')[:16]} · allow_write={bool(state.get('allow_write'))} · max_parallel={state.get('max_parallel', 1)}",
    ]
    if state.get('created_at') or state.get('updated_at'):
        lines.append(f"Timestamps: created={state.get('created_at', '')} · updated={state.get('updated_at', '')}")
    params = state.get('params') or {}
    if params:
        lines.append('Params: ' + ', '.join(f'{k}={v!r}' for k, v in sorted(params.items())))

    lines.append('')
    lines.append(f"Nodes ({len(plan.get('nodes') or [])}):")
    for idx, pnode in enumerate(plan.get('nodes') or [], 1):
        nid = pnode['id']
        ns = nodes.get(nid) or {}
        st = str(ns.get('status') or 'PENDING')
        icon = STATE_ICON.get(st, '✓' if st == 'SUCCEEDED' else '·')
        rc = pnode.get('resource_class', '')
        mut_tag = ' [WRITE]' if eng._node_requires_write(pnode) else ''
        lines.append(f"  {idx}. {icon} {nid} [{pnode.get('operator_ref')}] {st} (resource={rc}{mut_tag})")
        if ns.get('reason'):
            lines.append(f"       reason: {str(ns['reason'])[:240]}")
        gate = ns.get('gate')
        if isinstance(gate, dict):
            lines.append(
                f"       gate: {gate.get('status')} (token={str(gate.get('request_sha256') or '')[:12]})"
                + (f" selected={gate['selected_choice']}" if gate.get('selected_choice') else '')
            )
            if gate.get('prompt'):
                lines.append(f"       prompt: {str(gate['prompt'])[:240]}")
            choices = gate.get('choices') or {}
            if choices:
                lines.append('       choices:')
                for cid, info in choices.items():
                    cpath = info.get('rel_path') or Path(str(info.get('path') or '')).name
                    cdig = str(info.get('sha256') or '')[:12]
                    lines.append(f"         - {cid}: {cpath} (sha256:{cdig})")
            review_items = gate.get('review_artifacts') or []
            if review_items:
                lines.append('       review_artifacts: ' + ', '.join(
                    f"{Path(str(it.get('path') or '')).name} ({str(it.get('sha256') or '')[:8]})"
                    for it in review_items[:8]
                ))
        artifacts = ns.get('artifacts') or {}
        if artifacts:
            for aname, info in sorted(artifacts.items()):
                if isinstance(info, dict):
                    apath = info.get('rel_path') or info.get('path') or ''
                    adig = str(info.get('sha256') or '')[:12]
                    lines.append(f"       artifact {aname}: {apath} (sha256:{adig})")
        attempts = ns.get('attempts') or []
        if attempts:
            last = attempts[-1]
            started = last.get('started_at') or ''
            ended = last.get('ended_at') or ''
            if started or ended:
                lines.append(f"       attempts: {len(attempts)} (last: {started} -> {ended})")

    frontier = state.get('frontier') or {}
    blocked = frontier.get('blocked') or {}
    if blocked:
        lines.append('')
        lines.append('Blocked:')
        for nid, why in sorted(blocked.items()):
            lines.append(f'  - {nid}: {why}')
    unknown = frontier.get('unknown') or []
    if unknown:
        lines.append('')
        lines.append('UNKNOWN (needs explicit reconcile): ' + ', '.join(str(x) for x in unknown))
        lines.append(f"  CLI: tare workflow reconcile --run-dir {state.get('run_dir', '')} --node <id> --resolution reset|fail")
    return '\n'.join(lines)


def format_definition_detail(entry: dict[str, Any]) -> str:
    """Render compiled Workflow IR v2 analysis (or validation error) for one discovered definition."""
    if not entry.get('valid'):
        return (
            f"Workflow file: {entry.get('path', '')}\n"
            f"Status: INVALID\n\n"
            f"Error:\n{entry.get('error') or 'Validation failed.'}"
        )
    try:
        compiled = eng.load_workflow_file(Path(entry['abs_path']))
    except (OSError, ValueError) as exc:
        return f"Workflow file: {entry.get('path', '')}\nError reading workflow: {exc}"
    mut_nodes = [n['id'] for n in compiled['nodes'] if eng._node_requires_write(n)]
    lines = [
        render_compiled_v2(compiled),
        '',
        f"File: {entry.get('path', '')}",
        'Workspace writes: ' + (', '.join(mut_nodes) if mut_nodes else 'none (isolated run dir)'),
        f"CLI: tare workflow run --name {compiled['id']}",
    ]
    return '\n'.join(lines)


class WorkflowsPanel(SupportPanel):
    """TUI modal for `/workflows`: inspect project workflows, track runs, and approve human gates."""

    BINDINGS = [Binding('escape', 'close', 'Back', priority=True)]
    DEFAULT_CSS = '''
    WorkflowsPanel #wf-tabs, WorkflowsPanel #wf-tabs > ContentSwitcher, WorkflowsPanel TabPane { height: 1fr; }
    WorkflowsPanel TabPane { padding: 0; }
    WorkflowsPanel #wf-summary, WorkflowsPanel #wf-defs-summary { height: auto; max-height: 2; }
    WorkflowsPanel #wf-runs-list, WorkflowsPanel #wf-defs-list { height: 6; min-height: 3; border: none; }
    WorkflowsPanel.narrow #wf-runs-list, WorkflowsPanel.narrow #wf-defs-list { height: 4; }
    WorkflowsPanel #wf-run-detail, WorkflowsPanel #wf-def-detail { height: 1fr; min-height: 5; border: none; }
    WorkflowsPanel #wf-gate-box { height: auto; margin-top: 1; padding: 0 1; background: $panel; }
    WorkflowsPanel #wf-gate-header { height: auto; max-height: 3; text-style: bold; }
    WorkflowsPanel #wf-gate-previews { height: auto; max-height: 16; }
    WorkflowsPanel #wf-gate-controls { height: auto; margin-top: 1; }
    WorkflowsPanel #wf-gate-choice { width: 1fr; margin-right: 1; }
    WorkflowsPanel #wf-gate-note { width: 1fr; }
    WorkflowsPanel #wf-run-params { margin-top: 1; }
    WorkflowsPanel #wf-run-allow-write { height: auto; margin-top: 1; }
    WorkflowsPanel #wf-status, WorkflowsPanel #wf-defs-status { height: auto; max-height: 2; margin-top: 1; }
    WorkflowsPanel .panel-actions Button { min-width: 8; padding: 0 1; margin-left: 1; }
    WorkflowsPanel.narrow .panel-actions Button { min-width: 6; padding: 0; margin-left: 1; }
    '''

    def __init__(self, project_root: Path | str, *, runs_root: Path | None = None):
        super().__init__()
        self.project_root = Path(project_root).resolve()
        self.runs_root = Path(runs_root).resolve() if runs_root is not None else None
        self.runs: list[dict[str, Any]] = []
        self.definitions: list[dict[str, Any]] = []
        self.selected_run_state: dict[str, Any] | None = None
        self.active_gate: tuple[str, dict[str, Any]] | None = None
        self._displayed_def: tuple[str, str, str] | None = None  # (id, rel_path, workflow_sha256)
        self._preview_key: tuple[Any, ...] = ()
        self.working = False

    def compose(self):
        with Vertical(classes='support-body'):
            with Horizontal(classes='panel-header'):
                yield Static('Workflows · IR v2 pipelines & human gates', classes='panel-title')
                yield Button('Back · Esc', id='wf-close')
            with TabbedContent(id='wf-tabs'):
                with TabPane('Runs & Gates', id='wf-tab-runs'):
                    yield Static('Loading workflow runs…', id='wf-summary', markup=False)
                    yield OptionList(id='wf-runs-list', markup=False)
                    yield TextArea('', read_only=True, id='wf-run-detail')
                    with Vertical(id='wf-gate-box'):
                        yield Static('', id='wf-gate-header', markup=False)
                        yield HorizontalScroll(id='wf-gate-previews')
                        with Horizontal(id='wf-gate-controls'):
                            yield Select([], prompt='Select variant…', allow_blank=True, id='wf-gate-choice')
                            yield Input(placeholder='Optional gate note…', max_length=240, id='wf-gate-note')
                    yield Static('Read-only inspection until you click an action; zero model calls.', id='wf-status', markup=False)
                    with Horizontal(classes='panel-actions'):
                        yield Button('Approve gate', id='wf-gate-approve', classes='panel-primary', disabled=True)
                        yield Button('Decline gate', id='wf-gate-decline', classes='panel-danger', disabled=True)
                        yield Button('Reconsider', id='wf-gate-reconsider', disabled=True)
                        yield Button('Resume', id='wf-run-resume', disabled=True)
                        yield Button('Resume + write', id='wf-run-resume-write', disabled=True)
                        yield Button('Refresh', id='wf-refresh')
                with TabPane('Project Workflows', id='wf-tab-defs'):
                    yield Static('Scanning .tare/workflows/*.json…', id='wf-defs-summary', markup=False)
                    yield OptionList(id='wf-defs-list', markup=False)
                    yield TextArea('', read_only=True, id='wf-def-detail')
                    yield Input(placeholder='Params: key=value (quote spaces) or {"key": "value"}', id='wf-run-params')
                    yield Checkbox('Allow workspace writes (--approve-write)', value=False, id='wf-run-allow-write')
                    yield Static('Select a discovered workflow from .tare/workflows/ and click Run workflow.', id='wf-defs-status', markup=False)
                    with Horizontal(classes='panel-actions'):
                        yield Button('Run workflow', id='wf-def-run', classes='panel-primary', disabled=True)
                        yield Button('Refresh', id='wf-defs-refresh')

    def on_mount(self):
        self.query_one('#wf-gate-box').display = False
        self.reload_all()
        if not self.runs and self.definitions:
            self.query_one('#wf-tabs', TabbedContent).active = 'wf-tab-defs'
            self.query_one('#wf-defs-list', OptionList).focus()
        elif self.runs:
            self.query_one('#wf-runs-list', OptionList).focus()

    def action_close(self):
        if self.working:
            self._set_status('Wait for the running workflow step to finish, or press Esc again when idle.')
            return
        self.dismiss(None)

    def _set_status(self, message: str, *, defs: bool = False):
        target = '#wf-defs-status' if defs else '#wf-status'
        self.query_one(target, Static).update(plain(message))

    def _sync_buttons(self):
        state = self.selected_run_state
        gate_pair = self.active_gate
        gate = gate_pair[1] if gate_pair else None
        gst = gate.get('status') if gate else None
        status = (state or {}).get('status')
        has_blocked = bool(((state or {}).get('frontier') or {}).get('blocked'))
        can_resume = bool(state) and status in {'READY', 'WAITING', 'BLOCKED', 'RUNNING'} and not (gst == 'WAITING_FOR_HUMAN')
        self.query_one('#wf-gate-approve', Button).disabled = self.working or gst != 'WAITING_FOR_HUMAN'
        self.query_one('#wf-gate-decline', Button).disabled = self.working or gst != 'WAITING_FOR_HUMAN'
        self.query_one('#wf-gate-reconsider', Button).disabled = self.working or gst != 'HUMAN_DECLINED'
        self.query_one('#wf-run-resume', Button).disabled = self.working or not can_resume
        self.query_one('#wf-run-resume-write', Button).disabled = self.working or not (
            bool(state) and (has_blocked or (can_resume and not state.get('allow_write')))
        )
        self.query_one('#wf-refresh', Button).disabled = self.working
        self.query_one('#wf-defs-refresh', Button).disabled = self.working

        d_menu = self.query_one('#wf-defs-list', OptionList)
        d_idx = d_menu.highlighted
        valid_def = bool(
            d_idx is not None and 0 <= d_idx < len(self.definitions) and self.definitions[d_idx].get('valid')
        )
        self.query_one('#wf-def-run', Button).disabled = self.working or not valid_def

    def reload_all(self, *, select_run_dir: str | None = None):
        try:
            self.definitions = eng.discover_workflows(self.project_root)
        except (OSError, ValueError) as exc:
            self.definitions = []
            self._set_status(f'Could not scan .tare/workflows/: {exc}', defs=True)
        try:
            self.runs = eng.list_runs(self.project_root, runs_root=self.runs_root, limit=40)
        except (OSError, ValueError) as exc:
            self.runs = []
            self._set_status(f'Could not list workflow runs: {exc}')

        waiting = sum(len(r.get('waiting_gates') or ()) for r in self.runs)
        attention = sum(1 for r in self.runs if r.get('status') in {'BLOCKED', 'NEEDS_RECONCILIATION'})
        valid_defs = sum(1 for d in self.definitions if d.get('valid'))
        summary = (
            f'{len(self.runs)} run(s) · {waiting} waiting gate(s)'
            + (f' · {attention} need attention' if attention else '')
            + f' · {valid_defs} project workflow(s)'
        )
        self.query_one('#wf-summary', Static).update(plain(summary))
        self.query_one('#wf-defs-summary', Static).update(plain(
            f'{len(self.definitions)} file(s) under .tare/workflows/ ({valid_defs} valid)'
        ))

        run_opts = []
        for item in self.runs:
            st = item.get('status', 'UNKNOWN')
            icon = STATE_ICON.get(st, '·')
            prog = f"{item.get('succeeded_count', 0)}/{item.get('node_count', 0)}"
            gate_tag = ' · GATE?' if item.get('waiting_gates') else ''
            block_tag = ' · WRITE?' if item.get('blocked_nodes') else ''
            run_opts.append(Text(plain(
                f"{icon} [{st}] {item.get('workflow_id', '')} ({prog} done){gate_tag}{block_tag}"
            )))
        r_menu = self.query_one('#wf-runs-list', OptionList)
        r_menu.set_options(run_opts)
        if run_opts:
            target_idx = 0
            if select_run_dir:
                norm_target = os.path.normcase(str(Path(select_run_dir).resolve()))
                for idx, item in enumerate(self.runs):
                    if os.path.normcase(str(Path(item['run_dir']).resolve())) == norm_target:
                        target_idx = idx
                        break
            r_menu.highlighted = target_idx
            self._show_run_index(target_idx)
        else:
            self.selected_run_state = None
            self.active_gate = None
            self._hide_gate_box()
            self.query_one('#wf-run-detail', TextArea).load_text(
                'No Workflow IR v2 runs recorded for this workspace yet.\n\n'
                'Switch to the Project Workflows tab to run a workflow from .tare/workflows/, '
                'or run `tare workflow run --name <id>` in a terminal.'
            )

        def_opts = []
        for entry in self.definitions:
            if entry.get('valid'):
                ops = ', '.join(entry.get('operators') or [])
                def_opts.append(Text(plain(
                    f"○ {entry['id']} ({entry['node_count']} nodes · {ops}) · {entry['path']}"
                )))
            else:
                def_opts.append(Text(plain(f"× {entry['id']} [INVALID] · {entry['path']}")))
        d_menu = self.query_one('#wf-defs-list', OptionList)
        d_menu.set_options(def_opts)
        if def_opts:
            d_menu.highlighted = 0
            self._show_def_index(0)
        else:
            self.query_one('#wf-def-detail', TextArea).load_text(
                'No workflows found under .tare/workflows/*.json.\n\n'
                'Add a tare.tools/workflow-ir/2 JSON file under .tare/workflows/ to discover and run it here.'
            )
        self._sync_buttons()

    def _hide_gate_box(self):
        self.query_one('#wf-gate-box').display = False
        if self._preview_key:
            self._preview_key = ()
            self.run_worker(self._mount_gate_previews([]), group='wf-previews', exclusive=True)

    def _show_run_index(self, index: int):
        if not 0 <= index < len(self.runs):
            return
        run_dir = Path(self.runs[index]['run_dir'])
        try:
            state = eng.inspect_run(run_dir)
        except (OSError, ValueError) as exc:
            self.selected_run_state = None
            self.active_gate = None
            self._hide_gate_box()
            self.query_one('#wf-run-detail', TextArea).load_text(f'Could not inspect run {run_dir}: {exc}')
            self._sync_buttons()
            return
        self.selected_run_state = state
        self.query_one('#wf-run-detail', TextArea).load_text(format_run_detail(state))
        self.active_gate = _active_gate_of(state)
        self._update_gate_box()
        self._sync_buttons()

    def _update_gate_box(self):
        box = self.query_one('#wf-gate-box')
        if not self.active_gate:
            self._hide_gate_box()
            return
        node_id, gate = self.active_gate
        gst = gate.get('status')
        box.display = True
        header = (
            f"Human gate: {node_id} [{gst}] · {str(gate.get('prompt') or '')[:160]}"
            f" (token {str(gate.get('request_sha256') or '')[:12]})"
        )
        self.query_one('#wf-gate-header', Static).update(plain(header))
        choices = gate.get('choices') or {}
        select = self.query_one('#wf-gate-choice', Select)
        if isinstance(choices, dict) and choices and gst == 'WAITING_FOR_HUMAN':
            opts = [(f'{cid} · {Path(str(info.get("path") or "")).name}', cid) for cid, info in choices.items()]
            select.set_options(opts)
            select.value = opts[0][1]
            select.display = True
        else:
            select.set_options([])
            select.display = False
        self.query_one('#wf-gate-note', Input).display = gst in {'WAITING_FOR_HUMAN', 'HUMAN_DECLINED'}
        run_dir = Path(self.selected_run_state['run_dir']) if self.selected_run_state else None
        images = _gate_image_paths(gate, run_dir=run_dir, workspace_root=self.project_root)
        new_key = (
            str(gate.get('request_sha256') or ''),
            *((str(p), digest) for _, p, digest in images),
        )
        if new_key != self._preview_key:
            self._preview_key = new_key
            self.run_worker(self._mount_gate_previews([(lbl, p) for lbl, p, _ in images]),
                            group='wf-previews', exclusive=True)

    async def _mount_gate_previews(self, images: list[tuple[str, Path]]):
        container = self.query_one('#wf-gate-previews', HorizontalScroll)
        await container.remove_children()
        if not images:
            container.display = False
            return
        container.display = True
        for label, path in images:
            short_label = path.name if label.startswith('{artifact:') else label
            preview = ImagePreview(path, width=32, height=26, label=short_label)
            preview.tooltip = f'{label}: {path} (click or Enter to open)'
            await container.mount(preview)

    def _show_def_index(self, index: int):
        if not 0 <= index < len(self.definitions):
            self._displayed_def = None
            return
        entry = self.definitions[index]
        self._displayed_def = None
        if entry.get('valid'):
            try:
                compiled = eng.load_workflow_file(Path(entry['abs_path']))
                self._displayed_def = (entry['id'], entry['path'], sha256_canonical(compiled))
            except (OSError, ValueError):
                self._displayed_def = None
        self.query_one('#wf-def-detail', TextArea).load_text(format_definition_detail(entry))
        self._sync_buttons()

    def on_option_list_option_highlighted(self, event):
        if event.option_list.id == 'wf-runs-list' and event.option_index is not None:
            self._show_run_index(event.option_index)
        elif event.option_list.id == 'wf-defs-list' and event.option_index is not None:
            self._show_def_index(event.option_index)

    def on_option_list_option_selected(self, event):
        if event.option_list.id == 'wf-runs-list' and event.option_index is not None:
            self._show_run_index(event.option_index)
        elif event.option_list.id == 'wf-defs-list' and event.option_index is not None:
            self._show_def_index(event.option_index)

    async def on_button_pressed(self, event):
        event.stop()
        bid = event.button.id
        if bid == 'wf-close':
            self.action_close()
            return
        if self.working:
            return
        if bid in {'wf-refresh', 'wf-defs-refresh'}:
            keep = (self.selected_run_state or {}).get('run_dir')
            self.reload_all(select_run_dir=keep)
            self._set_status('Refreshed from disk.', defs=(bid == 'wf-defs-refresh'))
            return
        if bid in {'wf-gate-approve', 'wf-gate-decline', 'wf-gate-reconsider'}:
            await self._handle_gate_action(bid)
            return
        if bid in {'wf-run-resume', 'wf-run-resume-write'}:
            if not self.selected_run_state:
                return
            run_dir = Path(self.selected_run_state['run_dir'])
            allow_write = bid == 'wf-run-resume-write'
            self.working = True
            self._sync_buttons()
            self._set_status('Resuming workflow' + (' (with workspace write approval)…' if allow_write else '…'))
            self._execute_existing_run(self.app, run_dir, allow_write=allow_write)
            return
        if bid == 'wf-def-run':
            self._start_selected_definition()

    async def _handle_gate_action(self, bid: str):
        if not self.selected_run_state or not self.active_gate or self.working:
            return
        node_id, gate = self.active_gate
        decision = {
            'wf-gate-approve': 'approve',
            'wf-gate-decline': 'decline',
            'wf-gate-reconsider': 'reconsider',
        }[bid]
        selected: str | None = None
        if decision == 'approve' and gate.get('choices'):
            val = self.query_one('#wf-gate-choice', Select).value
            if val is Select.BLANK or val is None:
                self._set_status('Choose a variant before approving this gate.')
                return
            selected = str(val)
        note = self.query_one('#wf-gate-note', Input).value.strip()
        run_dir = Path(self.selected_run_state['run_dir'])
        expected = str(gate.get('request_sha256') or '')
        self.working = True
        self._sync_buttons()
        try:
            updated_gate = await asyncio.to_thread(
                eng.answer_gate,
                run_dir,
                node_id,
                expected,
                decision,
                select=selected,
                note=note,
            )
        except (OSError, ValueError) as exc:
            if self.is_mounted:
                self._set_status(f'Gate action refused: {exc}')
            return
        finally:
            self.working = False
            if self.is_mounted:
                self._sync_buttons()
        if not self.is_mounted:
            return
        self.query_one('#wf-gate-note', Input).value = ''
        self.reload_all(select_run_dir=str(run_dir))
        self._focus_after_gate_action(decision)
        sel_note = f" (selected={updated_gate['selected_choice']})" if updated_gate.get('selected_choice') else ''
        next_hint = ' Click Resume (or Resume + write) to continue downstream nodes.' if decision == 'approve' else ''
        self._set_status(f"Gate {node_id}: {updated_gate['status']}{sel_note}.{next_hint}")

    def _focus_after_gate_action(self, decision: str):
        """Move keyboard focus to the next safe action when the pressed gate button becomes disabled."""
        candidates = []
        if decision == 'decline':
            candidates = ['#wf-gate-reconsider', '#wf-runs-list']
        elif decision == 'reconsider':
            candidates = ['#wf-gate-choice', '#wf-gate-approve', '#wf-runs-list']
        elif decision == 'approve':
            candidates = ['#wf-run-resume', '#wf-runs-list']
        for selector in candidates:
            widget = self.query_one(selector)
            if widget.display and not widget.disabled:
                widget.focus()
                return

    def _start_selected_definition(self):
        d_menu = self.query_one('#wf-defs-list', OptionList)
        idx = d_menu.highlighted
        if idx is None or not 0 <= idx < len(self.definitions):
            return
        entry = self.definitions[idx]
        if not entry.get('valid') or self._displayed_def is None:
            self._set_status('Cannot run an invalid workflow file.', defs=True)
            return
        disp_id, disp_path, disp_sha = self._displayed_def
        if entry['id'] != disp_id or entry['path'] != disp_path:
            self.reload_all()
            self._set_status('Workflow selection changed; inspect the refreshed definition before running.', defs=True)
            return
        raw_params = self.query_one('#wf-run-params', Input).value
        allow_write = bool(self.query_one('#wf-run-allow-write', Checkbox).value)
        try:
            params, from_cli = parse_params_input(raw_params)
            # Re-discover under symlink-confined `.tare/workflows/` and verify digest matches displayed definition.
            rediscovered = [
                e for e in eng.discover_workflows(self.project_root)
                if e.get('valid') and e['id'] == disp_id and e['path'] == disp_path
            ]
            if len(rediscovered) != 1:
                self.reload_all()
                self._set_status('Workflow file disappeared or became ambiguous on disk; refreshed list.', defs=True)
                return
            compiled = eng.load_workflow_file(Path(rediscovered[0]['abs_path']))
            if sha256_canonical(compiled) != disp_sha:
                self.reload_all()
                self._set_status(
                    'Workflow file changed on disk since it was displayed; inspect the refreshed definition before running.',
                    defs=True,
                )
                return
            resolved = resolve_params(compiled, params, from_cli=from_cli)
        except (OSError, ValueError) as exc:
            self._set_status(f'Invalid parameters or workflow: {exc}', defs=True)
            return
        self.working = True
        self._sync_buttons()
        self._set_status(f"Starting workflow {compiled['id']}…", defs=True)
        self._create_and_execute(self.app, compiled, resolved, allow_write=allow_write)

    @work(thread=True, group='workflow-exec', exclusive=True)
    def _create_and_execute(self, app, compiled: dict[str, Any], resolved_params: dict[str, Any], *, allow_write: bool):
        run_dir_str: str | None = None
        try:
            run_dir = (
                (self.runs_root / f"{compiled['id']}-{os.urandom(6).hex()}").resolve()
                if self.runs_root is not None else None
            )
            created = eng.create_run(
                compiled,
                workspace_root=self.project_root,
                run_dir=run_dir,
                params=resolved_params,
                allow_write=allow_write,
            )
            run_dir_str = created['run_dir']
            final_state = eng.execute_run(Path(run_dir_str), allow_write=allow_write)
            try:
                app.call_from_thread(self._on_exec_done, run_dir_str, final_state, None, True)
            except (RuntimeError, LookupError):
                pass
        except Exception as exc:
            try:
                app.call_from_thread(self._on_exec_done, run_dir_str, None, str(exc), True)
            except (RuntimeError, LookupError):
                pass

    @work(thread=True, group='workflow-exec', exclusive=True)
    def _execute_existing_run(self, app, run_dir: Path, *, allow_write: bool):
        try:
            final_state = eng.execute_run(run_dir, allow_write=allow_write)
            try:
                app.call_from_thread(self._on_exec_done, str(run_dir), final_state, None, False)
            except (RuntimeError, LookupError):
                pass
        except Exception as exc:
            try:
                app.call_from_thread(self._on_exec_done, str(run_dir), None, str(exc), False)
            except (RuntimeError, LookupError):
                pass

    def _on_exec_done(self, run_dir: str | None, state: dict[str, Any] | None, error: str | None, switch_to_runs: bool):
        self.working = False
        if not self.is_mounted:
            return
        if switch_to_runs and run_dir:
            self.query_one('#wf-tabs', TabbedContent).active = 'wf-tab-runs'
        self.reload_all(select_run_dir=run_dir)
        if error:
            self._set_status(f'Workflow execution failed: {error}', defs=(switch_to_runs and not run_dir))
            return
        assert state is not None
        st = state.get('status', 'UNKNOWN')
        if st == 'WAITING':
            msg = f"Workflow {state.get('workflow_id')} paused at a human gate (0 tokens). Review and approve below."
        elif st == 'BLOCKED':
            msg = f"Workflow {state.get('workflow_id')} blocked (workspace write approval required — click Resume + write)."
        elif st == 'COMPLETED':
            msg = f"Workflow {state.get('workflow_id')} completed."
        else:
            msg = f"Workflow {state.get('workflow_id')} status: {st}" + (f" ({state['reason']})" if state.get('reason') else '')
        self._set_status(msg)
