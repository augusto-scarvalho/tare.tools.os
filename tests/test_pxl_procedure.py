"""Offline deterministic tests for SKL-04 declarative PXL scene-edit procedure."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys

import pytest

from relay import managed_skills as managed
from relay import pxl_procedure as proc
from relay import skill_bundles as bundles
from relay import workflow_compiler
from relay import workflow_ir


FAKE_PXL_STUB = r'''
import json, os, sys
from pathlib import Path

PNG_MAGIC = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
MODE = os.environ.get("FAKE_PXL_MODE", "ok")
args = sys.argv[1:]
if not args:
    sys.exit(2)
cmd = args[0]

if cmd == "inspect":
    if MODE == "break_inspect":
        sys.stderr.write("unknown command inspect\n")
        sys.exit(2)
    art = Path(args[1]).read_text(encoding="utf-8")
    scene = args[2]
    print(f"{scene}, frame 0: 1 things an edit can name")
    if 'stamp("dot", 6, 4)' in art:
        print("  dot: a stamp of dot @main, x 6-7, y 4-5; ops move flip recolor")
    elif 'stamp("dot", 8, 4)' in art:
        print("  dot: a stamp of dot @main, x 8-9, y 4-5; ops move flip recolor")
    else:
        print("  dot: a stamp of dot @main, x 4-5, y 4-5; ops move flip recolor")
    sys.exit(0)

if cmd == "edit":
    art_p = Path(args[1])
    ops_p = Path(args[3])
    is_dry = "--dry" in args
    ops = json.loads(ops_p.read_text(encoding="utf-8"))
    if MODE == "refuse_dry" and is_dry:
        sys.stderr.write("edit refused: target placed by computed code\n")
        sys.exit(1)
    if MODE == "dry_mutates" and is_dry:
        art_p.write_text(art_p.read_text(encoding="utf-8") + "\n// mutated during dry\n", encoding="utf-8")
        sys.exit(0)
    if MODE == "partial_fail_apply" and not is_dry:
        art_p.write_text(art_p.read_text(encoding="utf-8") + "\n// partial corrupt\n", encoding="utf-8")
        sys.stderr.write("edit failed after partial write\n")
        sys.exit(1)
    if MODE == "noop_apply" and not is_dry:
        sys.exit(0)
    text = art_p.read_text(encoding="utf-8")
    if ops and ops[0].get("op") == "reject_me":
        sys.stderr.write("edit refused: unknown op reject_me\n")
        sys.exit(1)
    new_text = text
    for op in ops:
        if op.get("op") in ("move", "future_custom_op"):
            dx = (op.get("by") or [2, 0])[0]
            if 'stamp("dot", 4, 4)' in new_text:
                new_text = new_text.replace('stamp("dot", 4, 4)', f'stamp("dot", {4 + dx}, 4)')
            elif 'stamp("dot", 6, 4)' in new_text:
                new_text = new_text.replace('stamp("dot", 6, 4)', f'stamp("dot", {6 + dx}, 4)')
    if is_dry:
        if MODE == "cross_file_dry":
            print("edit: stone: moved 1,0 (../shared/yard.px.js:3)")
            print("source (- now, + after):")
            print("  ../shared/yard.px.js:3")
            print('  -   layer("main", stamp("stone", 1, 1)),')
            print('  +   layer("main", stamp("stone", 2, 1)),')
            print("dry: nothing written")
            sys.exit(0)
        old_lines = text.splitlines()
        new_lines = new_text.splitlines()
        print(f"edit: dot: applied {len(ops)} ops ({art_p.name}:4)")
        print("source (- now, + after):")
        print(f"  {art_p.name}:4")
        for ol, nl in zip(old_lines, new_lines):
            if ol != nl:
                print(f"  - {ol}")
                print(f"  + {nl}")
        print(f"CHANGES (dry): {len(ops)} ops validated")
        print("dry: nothing written")
        sys.exit(0)
    art_p.write_text(new_text, encoding="utf-8")
    print(f"CHANGES (applied): {len(ops)} ops written")
    sys.exit(0)

if cmd == "shot":
    if MODE == "break_shot":
        sys.stderr.write("unknown flag --quiet\n")
        sys.exit(2)
    out_idx = args.index("--out") + 1
    out_p = Path(args[out_idx])
    out_p.parent.mkdir(parents=True, exist_ok=True)
    if MODE == "bad_png":
        out_p.write_bytes(b"NOT_A_PNG")
    else:
        out_p.write_bytes(PNG_MAGIC)
    print(f"-> {out_p}")
    sys.exit(0)

if cmd == "check":
    if MODE == "check_warn":
        print("WARNING: dot overlaps edge")
        sys.exit(1)
    print("no warnings (checked 1 scene)")
    sys.exit(0)

sys.stderr.write(f"unknown cmd {cmd}\n")
sys.exit(2)
'''


def _make_fake_skill(root: Path, *, skill_md: str = '---\nname: PXL\ndescription: Pixel art DSL\n---\nUse pxl.\n') -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / 'SKILL.md').write_text(skill_md, encoding='utf-8', newline='\n')
    bin_dir = root / 'bin'
    bin_dir.mkdir(exist_ok=True)
    (bin_dir / 'pxl.js').write_text(FAKE_PXL_STUB, encoding='utf-8', newline='\n')
    return root


def _make_workspace(tmp_path: Path) -> tuple[Path, Path]:
    ws = tmp_path / 'workspace'
    ws.mkdir(parents=True, exist_ok=True)
    art = ws / 'scene.px.js'
    art.write_text(
        'pal({ g: "#44aa66", b: "#223344" })\n'
        'sprite("dot", "gg\\ngg")\n'
        'scene("demo", { w: 16, h: 16, bg: "b" },\n'
        '  layer("main", stamp("dot", 4, 4)),\n'
        ')\n',
        encoding='utf-8',
        newline='\n',
    )
    return ws, art


def test_procedure_compiler_is_pure_preserves_workflow_ir_v1_and_validates_contracts(capsys):
    # workflow_ir v1 remains strictly closed and unchanged.
    assert workflow_ir.SCHEMA == 'tare.tools/workflow-ir/1'
    assert workflow_ir.OPERATOR_REF == 'work.execute/v1'

    raw = proc.procedure_recipe()
    compiled = proc.compile_procedure(
        raw,
        capabilities=proc.procedure_capabilities(),
        allowed_effects=proc.procedure_effects(),
    )
    assert compiled['schema'] == proc.COMPILED_SCHEMA
    assert compiled['procedure_id'] == 'pxl.scene_edit/v1'
    assert compiled['deterministic_nodes'] == ['inspect', 'dry_run', 'apply_edit', 'render_and_check']
    assert compiled['model_nodes'] == ['plan_ops', 'review_shot']
    assert compiled['authority_required'] == ['workspace-edit-approved']
    assert all(n['model_calls'] == 0 for n in compiled['nodes'] if n['kind'] == 'deterministic')
    assert all(n['model_calls'] == 1 for n in compiled['nodes'] if n['kind'] == 'model')
    assert compiled['workflow_plan']['schema'] == 'tare.tools/workflow-ir/1'
    assert json.loads(json.dumps(compiled)) == compiled

    rendered = proc.render_compiled_procedure(compiled)
    assert 'pxl.scene_edit/v1' in rendered
    assert '0 model calls' in rendered

    # CLI wiring through `tare workflow analyze --procedure pxl.scene_edit/v1`.
    assert workflow_compiler.main(['analyze', '--procedure', 'pxl.scene_edit/v1', '--format', 'json']) == 0
    cli_json = json.loads(capsys.readouterr().out)
    assert cli_json == compiled

    # Reject contract violations cleanly.
    bad_missing_cap = deepcopy(raw)
    with pytest.raises(ValueError, match='PROCEDURE_CAPABILITY_MISSING'):
        proc.compile_procedure(bad_missing_cap, capabilities=['workspace.read'], allowed_effects=proc.procedure_effects())

    bad_effect = deepcopy(raw)
    with pytest.raises(ValueError, match='PROCEDURE_EFFECT_NOT_ALLOWED'):
        proc.compile_procedure(bad_effect, capabilities=proc.procedure_capabilities(), allowed_effects=['workspace.read'])

    bad_det_model = deepcopy(raw)
    bad_det_model['nodes'][0]['model_calls'] = 1
    with pytest.raises(ValueError, match='PROCEDURE_MODEL_CALLS_CONTRACT_MISMATCH'):
        proc.compile_procedure(bad_det_model, capabilities=proc.procedure_capabilities(), allowed_effects=proc.procedure_effects())

    bad_order = deepcopy(raw)
    bad_order['nodes'][3]['depends_on'] = ['inspect']
    with pytest.raises(ValueError, match='PROCEDURE_PHASE_ORDER_INVALID'):
        proc.compile_procedure(bad_order, capabilities=proc.procedure_capabilities(), allowed_effects=proc.procedure_effects())

    bad_budget = deepcopy(raw)
    bad_budget['budgets']['max_model_calls'] = 2
    bad_budget['budgets']['max_revisions'] = 3
    with pytest.raises(ValueError, match='PROCEDURE_BUDGET_UNDERPROVISIONED'):
        proc.compile_procedure(bad_budget, capabilities=proc.procedure_capabilities(), allowed_effects=proc.procedure_effects())


def test_contract_probe_detects_compatible_and_breaking_cli_changes(tmp_path, monkeypatch):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')

    ok_probe = proc.probe_pxl_contract(skill_root, origin_git_head='a' * 40, snapshot_id='s1', runner_cmd=[sys.executable])
    assert ok_probe['schema'] == proc.PROBE_SCHEMA
    assert ok_probe['status'] == 'COMPATIBLE'
    assert ok_probe['steps_passed'] == 5
    assert ok_probe['failed_step'] is None

    for mode, expected_step in [
        ('break_inspect', 'inspect'),
        ('dry_mutates', 'edit_dry'),
        ('noop_apply', 'edit_apply'),
        ('break_shot', 'shot_quiet'),
        ('bad_png', 'shot_quiet'),
        ('check_warn', 'check'),
    ]:
        monkeypatch.setenv('FAKE_PXL_MODE', mode)
        bad_probe = proc.probe_pxl_contract(skill_root, origin_git_head='a' * 40, snapshot_id='s1', runner_cmd=[sys.executable])
        assert bad_probe['status'] == 'INCOMPATIBLE', mode
        assert bad_probe['failed_step'] == expected_step, (mode, bad_probe)


def test_managed_skill_procedure_binding_and_inert_update_invalidation(tmp_path, monkeypatch, capsys):
    storage = tmp_path / 'storage'
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')

    v1 = bundles.capture_bundle(skill_root, name='pxl-pixel-art', storage_root=storage)
    managed.adopt_snapshot('pxl-pixel-art', v1['snapshot_id'], storage_root=storage)

    # Binding is inert (UNVERIFIED until explicitly probed).
    bound = managed.bind_procedure('pxl-pixel-art', 'pxl.scene_edit/v1', storage_root=storage)
    assert bound['procedure']['procedure_id'] == 'pxl.scene_edit/v1'
    assert bound['procedure']['contract_status'] == 'UNVERIFIED'

    # Explicit verification probes CLI and records VERIFIED at snapshot v1.
    ver = managed.verify_skill_procedure('pxl-pixel-art', storage_root=storage, runner_cmd=[sys.executable])
    assert ver['probe']['status'] == 'COMPATIBLE'
    assert ver['procedure']['contract_status'] == 'VERIFIED'

    # Updating the skill to a newer snapshot stays 100% inert and flips contract_status -> UNVERIFIED_AFTER_UPDATE.
    _make_fake_skill(skill_root, skill_md='---\nname: PXL\ndescription: Pixel art DSL v2\n---\nUse pxl v2.\n')
    v2 = bundles.capture_bundle(skill_root, name='pxl-pixel-art', storage_root=storage)
    updated = managed.apply_upstream_update('pxl-pixel-art', v2['snapshot_id'], storage_root=storage)
    assert updated['origin']['snapshot_id'] == v2['snapshot_id']
    assert updated['procedure']['contract_status'] == 'UNVERIFIED_AFTER_UPDATE'
    assert 'UNVERIFIED_AFTER_UPDATE' in managed.format_effective(updated)

    chk = managed.check_skill_updates('pxl-pixel-art', storage_root=storage)
    assert chk['items'][0]['procedure_id'] == 'pxl.scene_edit/v1'
    assert chk['items'][0]['procedure_contract_status'] == 'UNVERIFIED_AFTER_UPDATE'
    assert 'tare skills procedure pxl-pixel-art --verify' in managed.format_update_check(chk)

    # Breaking CLI change detected cleanly on explicit verify.
    monkeypatch.setenv('FAKE_PXL_MODE', 'break_shot')
    broken = managed.verify_skill_procedure('pxl-pixel-art', storage_root=storage, runner_cmd=[sys.executable])
    assert broken['probe']['status'] == 'INCOMPATIBLE'
    assert broken['probe']['failed_step'] == 'shot_quiet'
    assert broken['procedure']['contract_status'] == 'INCOMPATIBLE'

    # CLI `tare skills procedure` honors exit code 2 when incompatible and 0 when compatible.
    monkeypatch.setattr(managed, 'verify_skill_procedure', lambda sid, **kw: proc.probe_pxl_contract(skill_root, runner_cmd=[sys.executable]) and {
        'skill_id': sid,
        'procedure': {'procedure_id': 'pxl.scene_edit/v1', 'contract_status': 'INCOMPATIBLE'},
        'probe': {'procedure_id': 'pxl.scene_edit/v1', 'status': 'INCOMPATIBLE', 'steps_passed': 3, 'steps_total': 5, 'failed_step': 'shot_quiet', 'detail': 'broken', 'steps': []},
    })
    assert bundles.main(['procedure', 'pxl-pixel-art', '--verify']) == 2
    assert 'INCOMPATIBLE' in capsys.readouterr().out


def test_scene_edit_procedure_creative_refine_loop_and_passthrough_ops(tmp_path):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    ws, art = _make_workspace(tmp_path)
    run_dir = tmp_path / 'run-happy'
    orig_bytes = art.read_bytes()

    plan_calls = []
    review_calls = []

    def plan_ops(req):
        plan_calls.append(req)
        assert req['baseline_png'] and Path(req['baseline_png']).is_file()
        if req['revision'] == 1:
            return {
                'action': 'edit',
                'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}],
                'crops': [[2, 2, 10, 10]],
                'rationale': 'Initial nudge +2 px right',
            }
        # Revision 2: pass an unknown future EditIR op proving zero EditIR schema coupling in tare.
        assert 'move 2 px further' in (req['prior_feedback'] or '')
        return {
            'action': 'edit',
            'ops': [{'op': 'future_custom_op', 'target': 'dot', 'by': [2, 0], 'extra_field': True}],
            'rationale': 'Creative visual adjustment after inspecting rev 1 PNG',
        }

    def review_shot(req):
        review_calls.append(req)
        assert req['after_png'] and Path(req['after_png']).is_file()
        assert req['check_rc'] == 0
        if req['revision'] == 1:
            assert len(req['crop_pngs']) == 1 and Path(req['crop_pngs'][0]).is_file()
            return {'action': 'refine', 'feedback': 'Visual check: dot still slightly left, move 2 px further right.'}
        return {'action': 'accept', 'summary': 'Verified visually at x=8 with 0 warnings.'}

    receipt = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Shift the dot right until balanced.',
        skill_root=skill_root,
        run_dir=run_dir,
        plan_ops_fn=plan_ops,
        review_shot_fn=review_shot,
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert receipt['schema'] == proc.RECEIPT_SCHEMA
    assert receipt['status'] == 'ACCEPTED'
    assert receipt['revisions_used'] == 2
    assert receipt['model_calls_plan'] == 2
    assert receipt['model_calls_review'] == 2
    assert receipt['model_calls_used'] == 4
    assert receipt['deterministic_steps_run'] == 8  # rev1: inspect+dry+apply+render (4) + rev2: inspect+dry+apply+render (4)
    assert 'stamp("dot", 8, 4)' in art.read_text(encoding='utf-8')
    assert Path(receipt['baseline_snapshot']['path']).read_bytes() == orig_bytes

    # Resuming a completed run is idempotent (0 extra model or tool calls).
    resumed = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Shift the dot right until balanced.',
        skill_root=skill_root,
        run_dir=run_dir,
        plan_ops_fn=lambda _: (_ for _ in ()).throw(AssertionError('plan_ops must not rerun on completed resume')),
        review_shot_fn=lambda _: (_ for _ in ()).throw(AssertionError('review_shot must not rerun on completed resume')),
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert resumed['status'] == 'ACCEPTED'
    assert resumed['model_calls_used'] == 4


def test_escalation_exits_preserve_creativity_and_support_rollback(tmp_path):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    ws, art = _make_workspace(tmp_path)
    orig_text = art.read_text(encoding='utf-8')

    # 1. Escalate immediately at plan_ops (e.g. open creative redraw outside EditIR).
    r1 = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Redraw the sprite silhouette by hand.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-esc-plan',
        plan_ops_fn=lambda _: {'action': 'escalate', 'reason': 'Requires hand-drawn pixel grid edits outside EditIR'},
        review_shot_fn=lambda _: (_ for _ in ()).throw(AssertionError('review_shot should not run')),
        runner_cmd=[sys.executable],
    )
    assert r1['status'] == 'ESCALATED_TO_FREE_AGENT'
    assert 'outside EditIR' in r1['escalate_reason']
    assert r1['revisions_used'] == 0
    assert art.read_text(encoding='utf-8') == orig_text

    # 2. Escalate at review_shot with keep_edits=False restores baseline snapshot byte-for-byte.
    r2 = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot and fix shading.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-esc-review',
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'escalate', 'reason': 'Visual seam requires manual .px.js pixel edit', 'keep_edits': False},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r2['status'] == 'ESCALATED_TO_FREE_AGENT'
    assert r2['rolled_back'] == 1
    assert art.read_text(encoding='utf-8') == orig_text


def test_unknown_apply_edit_vetoes_blind_retry_until_reconciled(tmp_path, monkeypatch):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    ws, art = _make_workspace(tmp_path)
    orig_bytes = art.read_bytes()
    run_dir = tmp_path / 'run-unknown'

    real_run = proc._run_pxl_cmd
    call_log = []

    def flaky_run(prefix, args, *, cwd, timeout_s=proc.DEFAULT_CMD_TIMEOUT_S):
        call_log.append(args[0])
        if args[0] == 'edit' and '--dry' not in args:
            # Simulate crash/timeout right after partially mutating disk during apply_edit.
            art.write_text(art.read_text(encoding='utf-8').replace('4, 4', '6, 4'), encoding='utf-8')
            raise subprocess.TimeoutExpired(cmd=args, timeout=timeout_s)
        return real_run(prefix, args, cwd=cwd, timeout_s=timeout_s)

    monkeypatch.setattr(proc, '_run_pxl_cmd', flaky_run)
    r1 = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot right.',
        skill_root=skill_root,
        run_dir=run_dir,
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r1['status'] == 'NEEDS_RECONCILIATION'

    # Blind resume MUST be vetoed by workflow_reducer (zero extra subprocess or model calls).
    before_calls = len(call_log)
    r2 = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot right.',
        skill_root=skill_root,
        run_dir=run_dir,
        plan_ops_fn=lambda _: (_ for _ in ()).throw(AssertionError('must not call model while UNKNOWN')),
        review_shot_fn=lambda _: (_ for _ in ()).throw(AssertionError('must not call model while UNKNOWN')),
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert r2['status'] == 'NEEDS_RECONCILIATION'
    assert len(call_log) == before_calls

    # Reconciling with accept_disk lets resume proceed straight to render_and_check -> review_shot -> ACCEPTED.
    monkeypatch.setattr(proc, '_run_pxl_cmd', real_run)
    proc.reconcile_unknown(run_dir, resolution='accept_disk')
    r3 = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot right.',
        skill_root=skill_root,
        run_dir=run_dir,
        plan_ops_fn=lambda _: (_ for _ in ()).throw(AssertionError('must not rerun plan_ops after accept_disk')),
        review_shot_fn=lambda req: {'action': 'accept', 'summary': f"reconciled check_rc={req['check_rc']}"},
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert r3['status'] == 'ACCEPTED'
    assert 'stamp("dot", 6, 4)' in art.read_text(encoding='utf-8')

    # Also verify rollback reconciliation restores exact pre-edit snapshot bytes.
    run_dir2 = tmp_path / 'run-unknown-rb'
    art.write_bytes(orig_bytes)
    monkeypatch.setattr(proc, '_run_pxl_cmd', flaky_run)
    r_rb = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot right.',
        skill_root=skill_root,
        run_dir=run_dir2,
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_rb['status'] == 'NEEDS_RECONCILIATION'
    assert art.read_bytes() != orig_bytes
    with pytest.raises(ValueError, match='PROCEDURE_WRITE_APPROVAL_REQUIRED'):
        proc.reconcile_unknown(run_dir2, resolution='rollback')
    proc.reconcile_unknown(run_dir2, resolution='rollback', allow_write=True)
    assert art.read_bytes() == orig_bytes


def test_authorization_confinement_dry_refusal_check_gate_and_contract_block(tmp_path, monkeypatch):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    ws, art = _make_workspace(tmp_path)
    orig_text = art.read_text(encoding='utf-8')

    # 1. Incompatible CLI contract fails closed before any execution.
    with pytest.raises(ValueError, match='PROCEDURE_CONTRACT_BROKEN'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=tmp_path / 'run-broken',
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {},
            contract_status='INCOMPATIBLE',
            runner_cmd=[sys.executable],
        )

    # 2. Path escape refused before any subprocess runs.
    with pytest.raises(ValueError, match='PROCEDURE_TARGET_ESCAPES_WORKSPACE'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='../outside.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=tmp_path / 'run-escape',
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {},
            runner_cmd=[sys.executable],
        )

    # 3. allow_write=False runs read-only inspect -> plan_ops -> dry_run, then blocks before apply_edit.
    run_auth = tmp_path / 'run-auth'
    blocked = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_auth,
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=False,
        runner_cmd=[sys.executable],
    )
    assert blocked['status'] == 'BLOCKED'
    assert 'workspace-edit-approved' in (blocked['blocked_reason'] or '')
    assert art.read_text(encoding='utf-8') == orig_text

    # Granting allow_write=True on resume proceeds straight from apply_edit without re-calling plan_ops!
    resumed_ok = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_auth,
        plan_ops_fn=lambda _: (_ for _ in ()).throw(AssertionError('plan_ops must not rerun on authorized resume')),
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'applied after approval'},
        allow_write=True,
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert resumed_ok['status'] == 'ACCEPTED'
    assert 'stamp("dot", 6, 4)' in art.read_text(encoding='utf-8')

    # 4. dry_run refusal feeds back to plan_ops and succeeds on revision 2 without mutating on rev 1.
    art.write_text(orig_text, encoding='utf-8')
    seen_fb = []

    def plan_after_refusal(req):
        seen_fb.append(req['prior_feedback'])
        if req['revision'] == 1:
            return {'action': 'edit', 'ops': [{'op': 'reject_me', 'target': 'dot'}]}
        return {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]}

    r_ref = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-dry-refusal',
        plan_ops_fn=plan_after_refusal,
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'fixed ops'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_ref['status'] == 'ACCEPTED'
    assert r_ref['dry_run_refusals'] == 1
    assert 'reject_me' in (seen_fb[1] or '')

    # 5. review_shot cannot accept while pxl check returns warnings unless accept_with_warnings=True.
    art.write_text(orig_text, encoding='utf-8')
    monkeypatch.setenv('FAKE_PXL_MODE', 'check_warn')
    r_warn = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-check-warn',
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'trying to ignore warnings'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_warn['status'] == 'BLOCKED'
    assert 'PROCEDURE_ACCEPT_REFUSED_CHECK_WARNINGS' in (r_warn['blocked_reason'] or '')

    # 6. Partial mutation on failed apply_edit rolls back automatically.
    art.write_text(orig_text, encoding='utf-8')
    monkeypatch.setenv('FAKE_PXL_MODE', 'partial_fail_apply')
    r_part = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-partial-fail',
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_part['status'] == 'BLOCKED'
    assert r_part['rolled_back'] == 1
    assert art.read_text(encoding='utf-8') == orig_text


def test_codex_review_regressions_confinement_approval_unknown_and_verify_races(tmp_path, monkeypatch):
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    ws, art = _make_workspace(tmp_path)
    orig_text = art.read_text(encoding='utf-8')

    # Finding 1: cross-file edit targeting an included file outside target_path is refused at dry_run.
    monkeypatch.setenv('FAKE_PXL_MODE', 'cross_file_dry')
    r_cross = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move included stone.',
        skill_root=skill_root,
        run_dir=tmp_path / 'run-cross',
        plan_ops_fn=lambda req: (
            {'action': 'edit', 'ops': [{'op': 'move', 'target': 'stone', 'by': [1, 0]}]}
            if req['revision'] == 1
            else {'action': 'escalate', 'reason': 'Cross-file include edit requires free agent'}
        ),
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_cross['status'] == 'ESCALATED_TO_FREE_AGENT'
    assert r_cross['dry_run_refusals'] == 1
    assert 'PROCEDURE_CROSS_FILE_EDIT_FORBIDDEN' in r_cross['history'][0]['dry_output']
    monkeypatch.delenv('FAKE_PXL_MODE', raising=False)

    # Finding 2a: omitting allow_write defaults to False (fail-closed, zero mutations).
    run_def = tmp_path / 'run-default-ro'
    r_def = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_def,
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        runner_cmd=[sys.executable],
    )
    assert r_def['status'] == 'BLOCKED'
    assert art.read_text(encoding='utf-8') == orig_text

    # Finding 6: tampering rev_1_ops.json between dry_run approval block and allow_write=True resume fails closed.
    ops_file = run_def / 'rev_1_ops.json'
    ops_file.write_text(json.dumps([{'op': 'move', 'target': 'dot', 'by': [4, 0]}]), encoding='utf-8')
    r_tamper = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_def,
        plan_ops_fn=lambda _: (_ for _ in ()).throw(AssertionError('plan_ops must not rerun')),
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert r_tamper['status'] == 'BLOCKED'
    assert 'PROCEDURE_APPROVAL_STALE' in (r_tamper['blocked_reason'] or '')
    assert art.read_text(encoding='utf-8') == orig_text

    # Finding 2b & 3: resume from different workspace refused; escalate keep_edits=False blocked when allow_write=False.
    run_rev = tmp_path / 'run-review-int'
    with pytest.raises(RuntimeError, match='stop_in_review'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=run_rev,
            plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
            review_shot_fn=lambda _: (_ for _ in ()).throw(RuntimeError('stop_in_review')),
            allow_write=True,
            runner_cmd=[sys.executable],
        )
    edited_text = art.read_text(encoding='utf-8')
    assert 'stamp("dot", 6, 4)' in edited_text

    ws_b = tmp_path / 'workspace-b'
    ws_b.mkdir()
    (ws_b / 'scene.px.js').write_text(orig_text, encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_RESUME_TARGET_MISMATCH'):
        proc.run_scene_edit_procedure(
            workspace_root=ws_b,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=run_rev,
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {'action': 'escalate', 'reason': 'x', 'keep_edits': False},
            allow_write=True,
            runner_cmd=[sys.executable],
            resume=True,
        )
    assert (ws_b / 'scene.px.js').read_text(encoding='utf-8') == orig_text

    # Resuming same workspace with allow_write=False blocks rollback write on escalate(keep_edits=False).
    r_no_rb = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_rev,
        plan_ops_fn=lambda _: {},
        review_shot_fn=lambda _: {'action': 'escalate', 'reason': 'manual edit', 'keep_edits': False},
        allow_write=False,
        runner_cmd=[sys.executable],
        resume=True,
    )
    assert r_no_rb['status'] == 'BLOCKED'
    assert art.read_text(encoding='utf-8') == edited_text

    # Finding 4 & 5: mutating dry-run captures snapshot + reconciles cleanly; resume=False refuses to overwrite existing run_dir.
    art.write_text(orig_text, encoding='utf-8')
    run_dry_mut = tmp_path / 'run-dry-mut'
    monkeypatch.setenv('FAKE_PXL_MODE', 'dry_mutates')
    r_dm = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='scene.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir=run_dry_mut,
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=False,
        runner_cmd=[sys.executable],
    )
    assert r_dm['status'] == 'NEEDS_RECONCILIATION'
    monkeypatch.delenv('FAKE_PXL_MODE', raising=False)
    with pytest.raises(ValueError, match='PROCEDURE_RUN_DIR_ALREADY_EXISTS'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=run_dry_mut,
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {},
            allow_write=True,
            runner_cmd=[sys.executable],
            resume=False,
        )
    with pytest.raises(ValueError, match='PROCEDURE_ACCEPT_DISK_ONLY_FOR_APPLY_EDIT'):
        proc.reconcile_unknown(run_dry_mut, resolution='accept_disk')
    proc.reconcile_unknown(run_dry_mut, resolution='rollback', allow_write=True)
    assert art.read_text(encoding='utf-8') == orig_text

    # run_dir inside workspace_root is refused before creating any artifacts.
    with pytest.raises(ValueError, match='PROCEDURE_RUN_DIR_INSIDE_WORKSPACE'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot.',
            skill_root=skill_root,
            run_dir=ws / 'inside-run',
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {},
            runner_cmd=[sys.executable],
        )

    # Finding 9: relative run_dir works cleanly even when art_file is inside a nested subdir.
    sub_art = ws / 'art' / 'nested.px.js'
    sub_art.parent.mkdir(parents=True, exist_ok=True)
    sub_art.write_text(orig_text, encoding='utf-8')
    monkeypatch.chdir(tmp_path)
    r_rel = proc.run_scene_edit_procedure(
        workspace_root=ws,
        art_file='art/nested.px.js',
        scene='demo',
        prompt='Move dot.',
        skill_root=skill_root,
        run_dir='relative-evidence/run-1',
        plan_ops_fn=lambda _: {'action': 'edit', 'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}]},
        review_shot_fn=lambda _: {'action': 'accept', 'summary': 'ok'},
        allow_write=True,
        runner_cmd=[sys.executable],
    )
    assert r_rel['status'] == 'ACCEPTED'
    assert 'stamp("dot", 6, 4)' in sub_art.read_text(encoding='utf-8')

    # Finding 7 & 8: verify_skill_procedure refuses drifted live origin AND never undoes a concurrent unbind.
    storage = tmp_path / 'storage-race'
    sdir = _make_fake_skill(tmp_path / 'skill-race')
    snap_a = bundles.capture_bundle(sdir, name='pxl-race', storage_root=storage)
    managed.adopt_snapshot('pxl-race', snap_a['snapshot_id'], storage_root=storage)
    managed.bind_procedure('pxl-race', 'pxl.scene_edit/v1', storage_root=storage)

    # Mutate live bin/pxl.js without updating snapshot -> verify must refuse to certify snapshot A!
    (sdir / 'bin' / 'pxl.js').write_text(FAKE_PXL_STUB + '\n# drifted\n', encoding='utf-8')
    with pytest.raises(ValueError, match='does not match adopted snapshot'):
        managed.verify_skill_procedure('pxl-race', storage_root=storage, runner_cmd=[sys.executable])

    # Capture & update to matching snapshot, then simulate concurrent --unbind while probe runs.
    snap_b = bundles.capture_bundle(sdir, name='pxl-race', storage_root=storage)
    managed.apply_upstream_update('pxl-race', snap_b['snapshot_id'], storage_root=storage)
    real_probe = proc.probe_pxl_contract

    def probe_with_concurrent_unbind(*args, **kwargs):
        res = real_probe(*args, **kwargs)
        managed.bind_procedure('pxl-race', None, storage_root=storage)
        return res

    monkeypatch.setattr(proc, 'probe_pxl_contract', probe_with_concurrent_unbind)
    with pytest.raises(ValueError, match='unbound while probe ran'):
        managed.verify_skill_procedure('pxl-race', storage_root=storage, runner_cmd=[sys.executable])
    assert managed.effective_view('pxl-race', storage_root=storage)['procedure'] is None


def test_slice2a_model_hooks_managed_skill_preflight_and_workflow_cli(tmp_path, monkeypatch, capsys):
    # 1. JSON extraction handles fenced JSON, prose-wrapped JSON, and fails closed on garbage.
    assert proc._extract_json_object('```json\n{"action":"escalate","reason":"hand edit"}\n```')['action'] == 'escalate'
    assert proc._extract_json_object('Here is the verdict: {"action":"accept","summary":"ok"} thanks')['action'] == 'accept'
    with pytest.raises(ValueError, match='PROCEDURE_MODEL_JSON_INVALID'):
        proc._extract_json_object('not json at all')

    # 2. Managed-skill preflight enforces binding + VERIFIED contract status (fail-closed on UNVERIFIED/INCOMPATIBLE).
    storage = tmp_path / 'storage-s2a'
    skill_root = _make_fake_skill(tmp_path / 'claude-pxl')
    snap = bundles.capture_bundle(skill_root, name='pxl-pixel-art', storage_root=storage)
    managed.adopt_snapshot('pxl-pixel-art', snap['snapshot_id'], storage_root=storage)

    with pytest.raises(ValueError, match='PROCEDURE_SKILL_NOT_BOUND'):
        proc.resolve_managed_skill_for_procedure('pxl-pixel-art', storage_root=storage)

    managed.bind_procedure('pxl-pixel-art', 'pxl.scene_edit/v1', storage_root=storage)
    with pytest.raises(ValueError, match='PROCEDURE_CONTRACT_UNVERIFIED'):
        proc.resolve_managed_skill_for_procedure('pxl-pixel-art', storage_root=storage)

    resolved_skill = proc.resolve_managed_skill_for_procedure(
        'pxl-pixel-art',
        verify_contract=True,
        storage_root=storage,
        runner_cmd=[sys.executable],
    )
    assert resolved_skill['contract_status'] == 'VERIFIED'
    assert Path(resolved_skill['skill_root']) == skill_root.resolve()

    # Live bin/pxl.js, src/node/cli.ts, or missing SKILL.md drift after verification must fail closed.
    orig_pxl_js = (skill_root / 'bin' / 'pxl.js').read_text(encoding='utf-8')
    (skill_root / 'bin' / 'pxl.js').write_text(orig_pxl_js + '\n# post-verify drift\n', encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_SKILL_ORIGIN_DRIFT'):
        proc.resolve_managed_skill_for_procedure('pxl-pixel-art', storage_root=storage)
    (skill_root / 'bin' / 'pxl.js').write_text(orig_pxl_js, encoding='utf-8')

    src_cli = skill_root / 'src' / 'node' / 'cli.ts'
    src_cli.parent.mkdir(parents=True, exist_ok=True)
    src_cli.write_text('export const v = 1;\n', encoding='utf-8')
    with pytest.raises(ValueError, match='PROCEDURE_SKILL_ORIGIN_DRIFT'):
        proc.resolve_managed_skill_for_procedure('pxl-pixel-art', storage_root=storage)
    src_cli.unlink()

    skill_md = skill_root / 'SKILL.md'
    orig_skill_md = skill_md.read_text(encoding='utf-8')
    skill_md.unlink()
    with pytest.raises(ValueError, match='PROCEDURE_SKILL_ORIGIN_DRIFT'):
        proc.resolve_managed_skill_for_procedure('pxl-pixel-art', storage_root=storage)
    skill_md.write_text(orig_skill_md, encoding='utf-8')

    # 3. End-to-end `tare workflow run-procedure` (dry-run default -> --resume --approve-write -> ACCEPTED)
    #    plus `tare workflow reconcile-procedure` CLI, using mocked turn_engine.see() + fake pxl.js.
    ws, art = _make_workspace(tmp_path)
    orig_text = art.read_text(encoding='utf-8')
    run_dir = tmp_path / 'cli-run'

    fake_dep = {
        'id': 'codex-sol-test',
        'native_profile': {'endpoint': 'cli://codex', 'model': 'gpt-6.2-sol'},
        'native_cli': {'executable': 'codex'},
    }
    monkeypatch.setattr(proc, 'resolve_procedure_deployment', lambda **kw: ('codex-sol', fake_dep))
    orig_resolve_prefix = proc._resolve_runner_prefix
    monkeypatch.setattr(proc, '_resolve_runner_prefix', lambda sr, **kw: orig_resolve_prefix(sr, runner_cmd=[sys.executable]))

    see_calls = []

    def fake_see(deployment, prompt_text, paths, timeout=240, *, system='', role='implementer'):
        see_calls.append({'role': role, 'images': [p.name for p in paths], 'prompt': prompt_text[:120]})
        if 'Review revision' in prompt_text:
            return '```json\n{"action":"accept","summary":"Dot shifted cleanly at x=6"}\n```'
        return json.dumps({
            'action': 'edit',
            'ops': [{'op': 'move', 'target': 'dot', 'by': [2, 0]}],
            'rationale': 'Move dot +2 px right',
        })

    import relay.turn_engine as te
    monkeypatch.setattr(te, 'see', fake_see)

    # First call omits --approve-write -> runs inspect -> plan_ops -> dry_run and blocks (exit 2), leaving art untouched.
    rc1 = workflow_compiler.main([
        'run-procedure', 'pxl.scene_edit/v1',
        '--workspace', str(ws),
        '--art', 'scene.px.js',
        '--scene', 'demo',
        '--prompt', 'Move dot 2 px right',
        '--skill-root', str(skill_root),
        '--run-dir', str(run_dir),
        '--format', 'json',
    ])
    assert rc1 == 2
    out1 = json.loads(capsys.readouterr().out)
    assert out1['status'] == 'BLOCKED'
    assert out1['awaiting_write_approval'] is True
    assert out1['route_name'] == 'codex-sol'
    assert out1['model_name'] == 'gpt-6.2-sol'
    assert out1['model_calls_plan'] == 1 and out1['model_calls_review'] == 0
    assert art.read_text(encoding='utf-8') == orig_text
    assert see_calls[0]['images'] == ['baseline.png']

    # Resuming with --approve-write skips plan_ops, applies verified ops, renders, reviews with baseline+after PNGs, accepts!
    rc2 = workflow_compiler.main([
        'run-procedure', 'pxl.scene_edit/v1',
        '--workspace', str(ws),
        '--art', 'scene.px.js',
        '--scene', 'demo',
        '--prompt', 'Move dot 2 px right',
        '--skill-root', str(skill_root),
        '--run-dir', str(run_dir),
        '--approve-write',
        '--resume',
        '--format', 'text',
    ])
    assert rc2 == 0
    txt2 = capsys.readouterr().out
    assert 'Status: ACCEPTED' in txt2
    assert 'Blocked:' not in txt2
    assert 'Dot shifted cleanly at x=6' in txt2
    assert 'stamp("dot", 6, 4)' in art.read_text(encoding='utf-8')
    assert len(see_calls) == 2
    assert see_calls[1]['images'] == ['baseline.png', 'rev_1_after.png']

    # 4. Malformed model output and ordinary vendor RuntimeError fail closed cleanly and count the model call.
    monkeypatch.setattr(te, 'see', lambda *a, **k: 'sorry, I cannot output json')
    rc_bad = workflow_compiler.main([
        'run-procedure', 'pxl.scene_edit/v1',
        '--workspace', str(ws),
        '--art', 'scene.px.js',
        '--scene', 'demo',
        '--prompt', 'Move dot',
        '--skill-root', str(skill_root),
        '--run-dir', str(tmp_path / 'cli-run-badjson'),
        '--format', 'json',
    ])
    assert rc_bad == 2
    out_bad = json.loads(capsys.readouterr().out)
    assert out_bad['status'] == 'BLOCKED'
    assert out_bad['model_calls_plan'] == 1
    assert 'PROCEDURE_MODEL_JSON_INVALID' in (out_bad['blocked_reason'] or '')

    def raise_no_desc(*a, **k):
        raise RuntimeError('no description returned')

    monkeypatch.setattr(te, 'see', raise_no_desc)
    rc_rt = workflow_compiler.main([
        'run-procedure', 'pxl.scene_edit/v1',
        '--workspace', str(ws),
        '--art', 'scene.px.js',
        '--scene', 'demo',
        '--prompt', 'Move dot',
        '--skill-root', str(skill_root),
        '--run-dir', str(tmp_path / 'cli-run-runtimeerr'),
        '--format', 'json',
    ])
    assert rc_rt == 2
    out_rt = json.loads(capsys.readouterr().out)
    assert out_rt['status'] == 'BLOCKED'
    assert out_rt['model_calls_plan'] == 1
    assert 'PROCEDURE_MODEL_CALL_FAILED' in (out_rt['blocked_reason'] or '')

    # Resume refuses applying prior approved ops under a different skill snapshot or mutated runtime tree.
    with pytest.raises(ValueError, match='PROCEDURE_RESUME_SKILL_MISMATCH'):
        proc.run_scene_edit_procedure(
            workspace_root=ws,
            art_file='scene.px.js',
            scene='demo',
            prompt='Move dot 2 px right',
            skill_root=skill_root,
            skill_snapshot_id='different-snapshot-id',
            run_dir=run_dir,
            plan_ops_fn=lambda _: {},
            review_shot_fn=lambda _: {},
            allow_write=True,
            resume=True,
            runner_cmd=[sys.executable],
        )

    # 5. CLI `tare workflow reconcile-procedure` reconciles an UNKNOWN run cleanly.
    st_path = tmp_path / 'cli-run-rec'
    st_path.mkdir()
    snap_p = st_path / 'snap.px.js'
    snap_p.write_text(orig_text, encoding='utf-8')
    art.write_text(orig_text.replace('4, 4', '6, 4'), encoding='utf-8')
    proc._atomic_write_json(st_path / 'procedure_state.json', {
        'schema': proc.RUN_SCHEMA,
        'procedure_id': proc.PROCEDURE_ID,
        'workspace_root': str(ws.resolve()),
        'art_file': 'scene.px.js',
        'scene': 'demo',
        'status': 'NEEDS_RECONCILIATION',
        'observations': {'apply_edit': {'state': 'UNKNOWN', 'ready': False}},
        'snapshots': [{'revision': 1, 'path': str(snap_p), 'sha256': proc._sha256_file(snap_p)}],
        'metrics': {'rolled_back': 0},
    })
    assert workflow_compiler.main([
        'reconcile-procedure', '--run-dir', str(st_path), '--resolution', 'rollback', '--approve-write', '--format', 'json',
    ]) == 0
    rec_out = json.loads(capsys.readouterr().out)
    assert rec_out['status'] == 'FAILED'
    assert art.read_text(encoding='utf-8') == orig_text


def test_resolve_procedure_deployment_honors_min_model_class_and_multimodal_endpoints(monkeypatch):
    import relay.execution_scope as escope
    import relay.model_signals as msignals
    import relay.native_routes as nroutes
    import relay.turn_engine as te

    http_dep = {'id': 'http-dep', 'native_profile': {'endpoint': 'https://api.example.com', 'model': 'opus-4-7'}}
    cheap_cli = {'id': 'cheap-cli', 'native_profile': {'endpoint': 'cli://codex', 'model': 'small-fast'}}
    frontier_cli = {'id': 'front-cli', 'native_profile': {'endpoint': 'cli://claude', 'model': 'claude-opus-4-7'}}
    selection = {
        'candidates': [
            {'eligible': True, 'selected_deployment': 'http-dep', 'catalog': 'http-route'},
            {'eligible': True, 'selected_deployment': 'cheap-cli', 'catalog': 'cheap-route'},
            {'eligible': True, 'selected_deployment': 'front-cli', 'catalog': 'frontier-route'},
        ]
    }
    monkeypatch.setattr(nroutes, 'ranked', lambda role: ([http_dep, cheap_cli, frontier_cli], selection))
    monkeypatch.setattr(escope, 'admit', lambda dep, role: None)
    monkeypatch.setattr(
        msignals,
        'klass',
        lambda dep, saved=None: {'class': 'cheap'} if dep['id'] == 'cheap-cli' else {'class': 'frontier'},
    )

    name, dep = proc.resolve_procedure_deployment(min_model_class='frontier', role='implementer')
    assert name == 'frontier-route'
    assert dep['id'] == 'front-cli'

    # Explicit route must still reject non-multimodal HTTP endpoints and tiers below min_model_class.
    monkeypatch.setattr(te, 'available', lambda route: (http_dep, None))
    with pytest.raises(ValueError, match='PROCEDURE_ROUTE_UNSUPPORTED_ENDPOINT'):
        proc.resolve_procedure_deployment(route='http-route', role='implementer')

    monkeypatch.setattr(te, 'available', lambda route: (cheap_cli, None))
    with pytest.raises(ValueError, match='PROCEDURE_ROUTE_BELOW_MIN_MODEL_CLASS'):
        proc.resolve_procedure_deployment(route='cheap-route', min_model_class='frontier', role='implementer')
