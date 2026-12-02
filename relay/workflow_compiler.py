"""Pure analysis of the one static Work recipe; never a phase dispatcher.

Phase groups describe work_run's existing owners, not independent executable
steps. Effects are possible owner requirements, never permission grants. The
compiler itself has no effects. Execution owners must revalidate everything.
"""

from copy import deepcopy
from collections.abc import Collection, Mapping

from .workflow_ir import OPERATOR_REF, compile_workflow

RECIPE_SCHEMA = 'tare.tools/work-recipe/1'
_COMPILED_SCHEMA = 'tare.tools/compiled-work-recipe/1'
_CONTRACT_FIELDS = ('inputs', 'outputs', 'capabilities', 'effects',
                    'obligations', 'authority_required')
_NODE_FIELDS = {'id', 'operator_ref', 'depends_on', *_CONTRACT_FIELDS}

# Fixed tuples only: no handlers, imports, descriptors or model-selected routes.
# ground: operator grounding, execution_descriptor and accepted plan audit.
# implement: train_workspace/native_work_host; validate: candidate_change.
# audit: work_audit and existing admission evidence policy.
# settle: landing_policy/relay_mesh admission, landing and backlog reconciliation.
_CATALOG = {
    'ground/v1': (
        ('work.contract',), ('descriptor.sealed', 'plan.accepted'),
        ('operator-context.read', 'descriptor.seal', 'plan.audit'),
        ('operator-context.read', 'work-evidence.write', 'provider.invoke'),
        ('sealed-descriptor', 'accepted-plan'), ()),
    'implement/v1': (
        ('descriptor.sealed', 'plan.accepted'), ('implementation.change',),
        ('workspace.provision', 'implementation.produce'),
        ('workspace.write', 'provider.invoke', 'work-evidence.write'),
        ('isolated-workspace', 'descriptor-scope-respected'), ()),
    'validate/v1': (
        ('descriptor.sealed', 'implementation.change'),
        ('verifiers.passing', 'candidate.sealed'),
        ('verifiers.run', 'candidate.seal'),
        ('verifiers.execute', 'candidate.write', 'work-evidence.write'),
        ('passing-verifiers', 'sealed-candidate'), ()),
    'audit/v1': (
        ('descriptor.sealed', 'verifiers.passing', 'candidate.sealed'),
        ('audit.policy-satisfied',), ('audit.evaluate',),
        ('provider.invoke', 'work-evidence.write'),
        ('existing-audit-policy-satisfied',), ()),
    'settle/v1': (
        ('candidate.sealed', 'audit.policy-satisfied'),
        ('admission.receipt', 'landing.receipt', 'backlog.reconciled'),
        ('admission.evaluate', 'landing.perform', 'backlog.reconcile'),
        ('admission.record', 'repository.land', 'backlog.write', 'work-evidence.write'),
        ('admission-required', 'landing-receipt', 'backlog-reconciliation'),
        ('existing-admission',)),
}


def _revision(value):
    if type(value) is not int or value < 1:
        raise ValueError('WORKFLOW_REVISION_INVALID')


def _contract(operator):
    return dict(zip(_CONTRACT_FIELDS, _CATALOG[operator]))


def recipe(revision=1):
    """Return fresh JSON data for the fixed five logical phase groups."""
    _revision(revision)
    nodes = []
    for operator in _CATALOG:
        key = operator.split('/')[0]
        nodes.append({
            'id': key, 'operator_ref': operator,
            'depends_on': [nodes[-1]['id']] if nodes else [],
            **{field: list(values) for field, values in _contract(operator).items()},
        })
    return {'schema': RECIPE_SCHEMA, 'revision': revision, 'nodes': nodes}


def _owner_values(field):
    return sorted({value for operator in _CATALOG
                   for value in _contract(operator)[field]})


def owner_capabilities():
    """Potential static owner support, NOT observed permissions/authorization."""
    return _owner_values('capabilities')


def owner_effects():
    """Possible static owner effects, NOT authorization to perform them."""
    return _owner_values('effects')


def _bounds(values, name):
    if (not isinstance(values, Collection)
            or isinstance(values, (str, bytes, bytearray, Mapping))
            or any(not isinstance(v, str) or not v.strip() for v in values)):
        raise ValueError('WORKFLOW_' + name + '_INVALID')
    return set(values)


def compile_recipe(plan, *, capabilities, allowed_effects):
    """Analyze only; adapt the whole recipe to ONE work.execute/v1 owner call.

    Bounds must be explicit caller observations/declarations, not plan claims.
    IR owns DAG legality. Required phase order then gives a unique topological
    order; reachability is checked in that order, not by another graph sorter.
    """
    available = _bounds(capabilities, 'CAPABILITIES')
    allowed = _bounds(allowed_effects, 'ALLOWED_EFFECTS')
    if not isinstance(plan, dict) or set(plan) != {'schema', 'revision', 'nodes'}:
        raise ValueError('WORKFLOW_PLAN_FIELDS_INVALID')
    if plan['schema'] != RECIPE_SCHEMA:
        raise ValueError('WORKFLOW_SCHEMA_UNSUPPORTED')
    _revision(plan['revision'])
    nodes = plan['nodes']
    if not isinstance(nodes, list):
        raise ValueError('WORKFLOW_NODES_INVALID')
    phases = {}
    adapted = []
    for node in nodes:
        if not isinstance(node, dict) or set(node) != _NODE_FIELDS:
            raise ValueError('WORKFLOW_NODE_FIELDS_INVALID')
        operator = node['operator_ref']
        if not isinstance(operator, str) or operator not in _CATALOG:
            raise ValueError('WORKFLOW_UNSUPPORTED_OPERATOR')
        if operator in phases:
            raise ValueError('WORKFLOW_DUPLICATE_PHASE')
        for field, expected in _contract(operator).items():
            values = node[field]
            if (not isinstance(values, list)
                    or any(not isinstance(v, str) or not v.strip() for v in values)
                    or len(values) != len(set(values))):
                raise ValueError('WORKFLOW_' + field.upper() + '_INVALID')
            if set(values) != set(expected):
                raise ValueError('WORKFLOW_' + field.upper() + '_CONTRACT_MISMATCH')
        phases[operator] = node
        adapted.append({'id': node['id'], 'operator_ref': OPERATOR_REF,
                        'depends_on': node['depends_on']})
    # Reuse the frozen IR for ID, dependency, missing-reference and cycle checks.
    compile_workflow(adapted, revision=plan['revision'])
    if set(phases) != set(_CATALOG):
        raise ValueError('WORKFLOW_PHASES_REQUIRED')
    ordered = [phases[operator] for operator in _CATALOG]
    positions = {node['id']: i for i, node in enumerate(ordered)}
    ancestors = {}
    producers = {}
    previous = None
    for i, node in enumerate(ordered):
        dependencies = node['depends_on']
        if any(positions[dep] >= i for dep in dependencies):
            raise ValueError('WORKFLOW_PHASE_ORDER_INVALID')
        reachable = set(dependencies)
        for dep in dependencies:
            reachable.update(ancestors[dep])
        if previous is not None and previous not in reachable:
            raise ValueError('WORKFLOW_PHASE_ORDER_INVALID')
        for artifact in node['inputs']:
            if artifact == 'work.contract':
                continue
            if producers.get(artifact) not in reachable:
                raise ValueError('WORKFLOW_INPUT_UNAVAILABLE: ' + artifact)
        for artifact in node['outputs']:
            producers[artifact] = node['id']
        if not set(node['capabilities']) <= available:
            raise ValueError('WORKFLOW_CAPABILITY_MISSING: ' + node['id'])
        if not set(node['effects']) <= allowed:
            raise ValueError('WORKFLOW_EFFECT_NOT_ALLOWED: ' + node['id'])
        ancestors[node['id']] = reachable
        previous = node['id']
    return {
        'schema': _COMPILED_SCHEMA, 'revision': plan['revision'],
        'operator_ref': OPERATOR_REF, 'nodes': deepcopy(ordered),
        **{field: sorted({value for node in ordered for value in node[field]})
           for field in ('obligations', 'effects', 'authority_required')},
    }


def render_compiled(compiled):
    """Render validated analysis as dependency-free plain text, never execution."""
    if (not isinstance(compiled, dict) or set(compiled) != {
            'schema', 'revision', 'operator_ref', 'nodes', 'obligations',
            'effects', 'authority_required'}
            or compiled['schema'] != _COMPILED_SCHEMA
            or compiled['operator_ref'] != OPERATOR_REF):
        raise ValueError('WORKFLOW_COMPILED_INVALID')
    checked = compile_recipe(
        {'schema': RECIPE_SCHEMA, 'revision': compiled['revision'],
         'nodes': compiled['nodes']},
        capabilities=owner_capabilities(), allowed_effects=owner_effects())
    if checked != compiled:
        raise ValueError('WORKFLOW_COMPILED_INVALID')
    lines = ['Work recipe (analysis):']
    for index, node in enumerate(checked['nodes'], 1):
        lines.append(f"{index}. {node['id']} ({node['operator_ref']})")
    for field in ('obligations', 'effects', 'authority_required'):
        lines.append(field.replace('_', ' ').capitalize() + ': '
                     + (', '.join(checked[field]) or 'none'))
    lines.append('Analysis only; execution and admission remain with existing Work owners.')
    return '\n'.join(lines)


def main(argv=None):
    """Read-only public analysis. Execution is the existing explicit Work command."""
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    analyze = commands.add_parser('analyze', allow_abbrev=False,
                                  help='Check the known Work recipe or a declarative procedure without executing it.')
    src_group = analyze.add_mutually_exclusive_group()
    src_group.add_argument('--plan', type=Path, help='Explicit work-recipe/1 JSON; otherwise the static recipe.')
    src_group.add_argument('--procedure', help='Declarative host procedure id (e.g. pxl.scene_edit/v1).')
    analyze.add_argument('--format', choices=('text', 'json'), default='text')

    run_proc = commands.add_parser('run-procedure', allow_abbrev=False,
                                   help='Run or resume a declarative host procedure (e.g. pxl.scene_edit/v1).')
    run_proc.add_argument('procedure_id', help='Declarative procedure id (e.g. pxl.scene_edit/v1).')
    run_proc.add_argument('--workspace', type=Path, required=True, help='Workspace directory containing the target art file.')
    run_proc.add_argument('--art', required=True, help='Relative path of the .px.js file inside --workspace.')
    run_proc.add_argument('--scene', required=True, help='Target scene name inside --art.')
    run_proc.add_argument('--prompt', required=True, help='Edit request for the scene.')
    run_proc.add_argument('--run-dir', type=Path, required=True, help='State/evidence directory (must lie outside --workspace).')
    skill_src = run_proc.add_mutually_exclusive_group()
    skill_src.add_argument('--skill', default=None, help='Managed skill id binding this procedure (default: pxl-pixel-art).')
    skill_src.add_argument('--skill-root', type=Path, default=None, help='Explicit local skill directory containing bin/pxl.js.')
    run_proc.add_argument('--verify-contract', action='store_true',
                          help='Run deterministic CLI contract probe before executing when using --skill.')
    run_proc.add_argument('--route', default=None, help='Explicit multimodal CLI route name (default: ranked implementer route).')
    run_proc.add_argument('--max-revisions', type=int, default=3, help='Maximum edit/review rounds (1..5, default 3).')
    run_proc.add_argument('--find', default=None, help='Optional pxl inspect --find filter words.')
    run_proc.add_argument('--approve-write', action='store_true',
                          help='Explicitly authorize workspace writes (omitting runs inspect -> plan_ops -> dry_run only).')
    run_proc.add_argument('--resume', action='store_true', help='Resume an existing run in --run-dir.')
    run_proc.add_argument('--format', choices=('text', 'json'), default='text')

    rec_proc = commands.add_parser('reconcile-procedure', allow_abbrev=False,
                                   help='Explicitly reconcile an UNKNOWN procedure run (rollback or accept_disk).')
    rec_proc.add_argument('--run-dir', type=Path, required=True, help='Procedure run directory containing procedure_state.json.')
    rec_proc.add_argument('--resolution', choices=('rollback', 'accept_disk'), required=True)
    rec_proc.add_argument('--approve-write', action='store_true', help='Required for --resolution rollback.')
    rec_proc.add_argument('--format', choices=('text', 'json'), default='text')

    args = parser.parse_args(argv)
    try:
        if args.command == 'reconcile-procedure':
            from . import pxl_procedure as proc
            reconciled = proc.reconcile_unknown(
                args.run_dir,
                resolution=args.resolution,
                allow_write=bool(args.approve_write),
            )
            out = {
                'status': reconciled['status'],
                'reconciliation': reconciled.get('reconciliation'),
                'art_file': reconciled['art_file'],
                'scene': reconciled['scene'],
            }
            if args.format == 'json':
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(f"Reconciled ({args.resolution}): status={out['status']} target={out['art_file']}")
            return 0
        if args.command == 'run-procedure':
            from . import pxl_procedure as proc
            if args.procedure_id != proc.PROCEDURE_ID:
                raise ValueError(f'PROCEDURE_UNSUPPORTED: {args.procedure_id}')
            min_model_class = None
            skill_meta = {}
            if args.skill_root is not None:
                skill_root = args.skill_root
                probe = proc.probe_pxl_contract(skill_root)
                if probe['status'] != 'COMPATIBLE':
                    raise ValueError(f"PROCEDURE_CONTRACT_BROKEN: {probe.get('failed_step')}: {probe.get('detail')}")
                contract_status = 'VERIFIED'
            else:
                skill_id = args.skill or 'pxl-pixel-art'
                skill_meta = proc.resolve_managed_skill_for_procedure(
                    skill_id,
                    args.procedure_id,
                    verify_contract=bool(args.verify_contract),
                )
                skill_root = Path(skill_meta['skill_root'])
                contract_status = skill_meta['contract_status']
                min_model_class = skill_meta.get('min_model_class')
            route_name, deployment = proc.resolve_procedure_deployment(
                route=args.route,
                min_model_class=min_model_class,
                role='implementer',
            )
            model_name = (deployment.get('native_profile') or {}).get('model')
            plan_fn, review_fn = proc.make_model_hooks(deployment, role='implementer')
            receipt = proc.run_scene_edit_procedure(
                workspace_root=args.workspace,
                art_file=args.art,
                scene=args.scene,
                prompt=args.prompt,
                skill_root=skill_root,
                run_dir=args.run_dir,
                plan_ops_fn=plan_fn,
                review_shot_fn=review_fn,
                allow_write=bool(args.approve_write),
                max_revisions=args.max_revisions,
                find_query=args.find,
                contract_status=contract_status,
                skill_origin_git_head=skill_meta.get('origin_git_head'),
                skill_snapshot_id=skill_meta.get('snapshot_id'),
                resume=bool(args.resume),
                route_name=route_name,
                model_name=model_name,
            )
            print(json.dumps(receipt, ensure_ascii=False, indent=2) if args.format == 'json'
                  else proc.render_procedure_receipt(receipt))
            return 0 if receipt['status'] in ('ACCEPTED', 'ESCALATED_TO_FREE_AGENT') else 2
        if args.procedure is not None:
            from . import pxl_procedure as proc
            compiled_proc = proc.compile_procedure(
                proc.procedure_recipe(args.procedure),
                capabilities=proc.procedure_capabilities(),
                allowed_effects=proc.procedure_effects(),
            )
            print(json.dumps(compiled_proc, ensure_ascii=False, indent=2) if args.format == 'json'
                  else proc.render_compiled_procedure(compiled_proc))
            return 0
        if args.plan is None:
            plan = recipe()
        else:
            # A recipe has five nodes; never read an unbounded external document.
            with args.plan.open('rb') as stream:
                data = stream.read(65537)
            if len(data) > 65536:
                raise ValueError('WORKFLOW_PLAN_TOO_LARGE')
            try:
                plan = json.loads(data)
            except (ValueError, UnicodeError) as error:
                raise ValueError('WORKFLOW_JSON_INVALID') from error
        compiled = compile_recipe(plan, capabilities=owner_capabilities(),
                                  allowed_effects=owner_effects())
        print(json.dumps(compiled, ensure_ascii=False, indent=2) if args.format == 'json'
              else render_compiled(compiled))
        return 0
    except (OSError, ValueError) as error:
        print(json.dumps({'status': 'BLOCKED', 'error': str(error)}, ensure_ascii=False))
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
