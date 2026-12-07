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


def _parse_kv_params(raw_list, *, prefix='WORKFLOW_V2_PARAM'):
    parsed = {}
    for raw_kv in (raw_list or ()):
        if '=' not in raw_kv:
            raise ValueError(f'{prefix}_SYNTAX_INVALID: expected key=value, got {raw_kv!r}')
        k, v = raw_kv.split('=', 1)
        k = k.strip()
        if not k:
            raise ValueError(f'{prefix}_SYNTAX_INVALID: empty parameter name')
        if k in parsed:
            raise ValueError(f'{prefix}_DUPLICATE: {k}')
        parsed[k] = v
    return parsed


def main(argv=None):
    """Public analysis and execution entrypoints for tare workflows and procedures."""
    import argparse
    import json
    from pathlib import Path

    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest='command', required=True)
    analyze = commands.add_parser('analyze', allow_abbrev=False,
                                  help='Check the known Work recipe, a skill procedure, or a workflow-ir/2 JSON without executing it.')
    src_group = analyze.add_mutually_exclusive_group()
    src_group.add_argument('--plan', type=Path, help='Explicit work-recipe/1 JSON; otherwise the static recipe.')
    src_group.add_argument('--spec', type=Path, help='Local skill-procedure-spec/1 JSON file to compile and inspect.')
    src_group.add_argument('--skill', dest='analyze_skill', help='Managed skill id whose local procedure spec to analyze.')
    src_group.add_argument('--workflow', type=Path, help='Standalone tare.tools/workflow-ir/2 JSON file to validate and render.')
    analyze.add_argument('--procedure', help='Procedure id stored under --skill (defaults to the bound procedure).')
    analyze.add_argument('--format', choices=('text', 'json'), default='text')

    list_cmd = commands.add_parser('list', allow_abbrev=False,
                                   help='Discover standalone workflow-ir/2 files under <workspace>/.tare/workflows/.')
    list_cmd.add_argument('--workspace', type=Path, default=Path('.'), help='Project workspace root (default: current directory).')
    list_cmd.add_argument('--format', choices=('text', 'json'), default='text')

    run_v2 = commands.add_parser('run', allow_abbrev=False,
                                 help='Create and run a standalone tare.tools/workflow-ir/2 workflow.')
    wf_src = run_v2.add_mutually_exclusive_group(required=True)
    wf_src.add_argument('--workflow', type=Path, default=None, help='Path to a tare.tools/workflow-ir/2 JSON file.')
    wf_src.add_argument('--name', default=None, help='Workflow id discovered under <workspace>/.tare/workflows/.')
    run_v2.add_argument('--workspace', type=Path, required=True, help='Project workspace directory.')
    run_v2.add_argument('--run-dir', type=Path, default=None, help='Run custody directory (must lie outside --workspace).')
    run_v2.add_argument('--param', action='append', default=None, dest='params', help='Repeatable key=value parameter.')
    run_v2.add_argument('--approve-write', action='store_true', help='Explicitly authorize workspace-mutating nodes.')
    run_v2.add_argument('--max-parallel', type=int, default=1, help='Max concurrent nodes with disjoint resources (1..8).')
    run_v2.add_argument('--format', choices=('text', 'json'), default='text')

    status_v2 = commands.add_parser('status', allow_abbrev=False,
                                    help='Read-only status of a workflow-ir/2 run.')
    status_v2.add_argument('--run-dir', type=Path, required=True)
    status_v2.add_argument('--format', choices=('text', 'json'), default='text')

    resume_v2 = commands.add_parser('resume', allow_abbrev=False,
                                    help='Resume an existing workflow-ir/2 run.')
    resume_v2.add_argument('--run-dir', type=Path, required=True)
    resume_v2.add_argument('--approve-write', action='store_true', help='Authorize workspace-mutating nodes on resume.')
    resume_v2.add_argument('--max-parallel', type=int, default=None, help='Override max concurrent disjoint-resource nodes.')
    resume_v2.add_argument('--format', choices=('text', 'json'), default='text')

    for gate_op, gate_help in (
        ('approve', 'Approve a waiting human.gate/v1 node (with optional --select choice).'),
        ('decline', 'Decline a waiting human.gate/v1 node.'),
        ('reconsider', 'Reopen a declined human.gate/v1 node with a fresh digest.'),
    ):
        gcmd = commands.add_parser(gate_op, allow_abbrev=False, help=gate_help)
        gcmd.add_argument('--run-dir', type=Path, required=True)
        gcmd.add_argument('--node', required=True, help='Node id of the human.gate/v1.')
        gcmd.add_argument('--expected', required=True, help='Current 64-hex request_sha256 CAS token.')
        if gate_op == 'approve':
            gcmd.add_argument('--select', default=None, help='Choice key when the gate declares choices.')
        gcmd.add_argument('--note', default='', help='Optional operator note (<= 8192 UTF-8 bytes).')
        gcmd.add_argument('--format', choices=('text', 'json'), default='text')

    retry_v2 = commands.add_parser('retry-node', allow_abbrev=False,
                                   help='Reset one node and its downstream dependents to PENDING with optional param overrides.')
    retry_v2.add_argument('--run-dir', type=Path, required=True)
    retry_v2.add_argument('--node', required=True)
    retry_v2.add_argument('--param', action='append', default=None, dest='params', help='Repeatable key=value override.')
    retry_v2.add_argument('--format', choices=('text', 'json'), default='text')

    rec_v2 = commands.add_parser('reconcile', allow_abbrev=False,
                                 help='Explicitly reconcile an UNKNOWN workflow-ir/2 node (reset or fail).')
    rec_v2.add_argument('--run-dir', type=Path, required=True)
    rec_v2.add_argument('--node', required=True)
    rec_v2.add_argument('--resolution', choices=('reset', 'fail'), required=True)
    rec_v2.add_argument('--format', choices=('text', 'json'), default='text')

    run_proc = commands.add_parser('run-procedure', allow_abbrev=False,
                                   help='Run or resume an agnostic local declarative skill procedure.')
    run_proc.add_argument('procedure_id', help='Declarative procedure id (e.g. tool.task/v1).')
    run_proc.add_argument('--workspace', type=Path, required=True, help='Workspace directory containing --target.')
    run_proc.add_argument('--target', required=True, help='Relative path of the target file inside --workspace.')
    run_proc.add_argument('--prompt', required=True, help='Task / edit request for the target.')
    run_proc.add_argument('--run-dir', type=Path, required=True, help='State/evidence directory (must lie outside --workspace).')
    run_proc.add_argument('--param', action='append', default=None, dest='params',
                          help='Repeatable key=value parameter declared by the procedure spec.')
    skill_src = run_proc.add_mutually_exclusive_group(required=True)
    skill_src.add_argument('--skill', default=None, help='Managed skill id storing & binding this local procedure spec.')
    skill_src.add_argument('--spec', type=Path, default=None, help='Explicit local skill-procedure-spec/1 JSON file (requires --skill-root).')
    run_proc.add_argument('--skill-root', type=Path, default=None, help='Local skill directory containing runner.entrypoint (used with --spec).')
    run_proc.add_argument('--verify-contract', action='store_true',
                          help='Run deterministic CLI contract probe before executing when using --skill.')
    run_proc.add_argument('--route', default=None, help='Explicit CLI route name (default: ranked implementer route).')
    run_proc.add_argument('--max-revisions', type=int, default=None, help='Override revision budget within spec bounds.')
    run_proc.add_argument('--approve-write', action='store_true',
                          help='Explicitly authorize workspace writes (omitting runs observe -> plan -> dry_run only).')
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
        if args.command == 'list':
            from . import workflow_engine as eng
            items = eng.discover_workflows(args.workspace)
            if args.format == 'json':
                print(json.dumps({'workspace': str(args.workspace.resolve()), 'workflows': items},
                                 ensure_ascii=False, indent=2))
            elif not items:
                print('No workflows found under .tare/workflows/.')
            else:
                for item in items:
                    if item['valid']:
                        ops = ', '.join(item['operators'])
                        print(f"- {item['id']} ({item['path']}): {item['node_count']} nodes [{ops}]")
                    else:
                        print(f"- {item['id']} ({item['path']}): INVALID ({item['error']})")
            return 0
        if args.command == 'run':
            from . import workflow_engine as eng
            if args.workflow is not None:
                plan = eng.load_workflow_file(args.workflow)
            else:
                found = [w for w in eng.discover_workflows(args.workspace)
                         if w['valid'] and w['id'] == args.name]
                if not found:
                    raise ValueError('WORKFLOW_V2_NOT_FOUND: ' + str(args.name))
                if len(found) > 1:
                    raise ValueError('WORKFLOW_V2_AMBIGUOUS_NAME: ' + str(args.name))
                plan = eng.load_workflow_file(Path(found[0]['abs_path']))
            params = _parse_kv_params(args.params)
            created = eng.create_run(
                plan,
                workspace_root=args.workspace,
                run_dir=args.run_dir,
                params=params,
                from_cli=True,
                allow_write=bool(args.approve_write),
                max_parallel=args.max_parallel,
            )
            result = eng.execute_run(Path(created['run_dir']), allow_write=bool(args.approve_write),
                                     max_parallel=args.max_parallel)
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.format == 'json'
                  else eng.render_run_status(result))
            return 0 if result['status'] in ('COMPLETED', 'WAITING') else 2
        if args.command == 'status':
            from . import workflow_engine as eng
            view = eng.inspect_run(args.run_dir)
            print(json.dumps(view, ensure_ascii=False, indent=2) if args.format == 'json'
                  else eng.render_run_status(view))
            return 0
        if args.command == 'resume':
            from . import workflow_engine as eng
            result = eng.execute_run(
                args.run_dir,
                allow_write=True if args.approve_write else None,
                max_parallel=args.max_parallel,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2) if args.format == 'json'
                  else eng.render_run_status(result))
            return 0 if result['status'] in ('COMPLETED', 'WAITING') else 2
        if args.command in ('approve', 'decline', 'reconsider'):
            from . import workflow_engine as eng
            gate = eng.answer_gate(
                args.run_dir,
                args.node,
                args.expected,
                args.command,
                select=getattr(args, 'select', None),
                note=args.note,
            )
            if args.format == 'json':
                print(json.dumps(gate, ensure_ascii=False, indent=2))
            else:
                sel = f" selected={gate['selected_choice']}" if gate.get('selected_choice') else ''
                print(f"Gate {args.node}: {gate['status']}{sel} (expected={gate['request_sha256']})")
            return 0
        if args.command == 'retry-node':
            from . import workflow_engine as eng
            overrides = _parse_kv_params(args.params)
            res = eng.retry_node(args.run_dir, args.node, param_overrides=overrides, from_cli=True)
            if args.format == 'json':
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"Reset nodes: {', '.join(res['reset_nodes'])} (status={res['status']})")
            return 0
        if args.command == 'reconcile':
            from . import workflow_engine as eng
            res = eng.reconcile_node(args.run_dir, args.node, resolution=args.resolution)
            if args.format == 'json':
                print(json.dumps(res, ensure_ascii=False, indent=2))
            else:
                print(f"Reconciled {res['node_id']} ({res['resolution']}): node={res['node_status']} workflow={res['workflow_status']}")
            return 0
        if args.command == 'reconcile-procedure':
            from . import skill_procedure as proc
            reconciled = proc.reconcile_unknown(
                args.run_dir,
                resolution=args.resolution,
                allow_write=bool(args.approve_write),
            )
            out = {
                'status': reconciled['status'],
                'reconciliation': reconciled.get('reconciliation'),
                'procedure_id': reconciled['procedure_id'],
                'target_file': reconciled['target_file'],
                'params': reconciled.get('params') or {},
            }
            if args.format == 'json':
                print(json.dumps(out, ensure_ascii=False, indent=2))
            else:
                print(f"Reconciled ({args.resolution}): status={out['status']} target={out['target_file']}")
            return 0
        if args.command == 'run-procedure':
            from . import skill_procedure as proc
            parsed_params: dict[str, str] = {}
            for raw_kv in (args.params or ()):
                if '=' not in raw_kv:
                    raise ValueError(f'PROCEDURE_PARAM_SYNTAX_INVALID: expected key=value, got {raw_kv!r}')
                k, v = raw_kv.split('=', 1)
                k = k.strip()
                if not k:
                    raise ValueError('PROCEDURE_PARAM_SYNTAX_INVALID: empty parameter name')
                if k in parsed_params:
                    raise ValueError(f'PROCEDURE_PARAM_DUPLICATE: {k}')
                parsed_params[k] = v

            min_model_class = None
            skill_meta = {}
            if args.spec is not None:
                if args.skill_root is None:
                    raise ValueError('PROCEDURE_SKILL_ROOT_REQUIRED: --skill-root is required when using --spec')
                spec = proc.load_procedure_spec_file(args.spec)
                if spec['procedure_id'] != args.procedure_id:
                    raise ValueError(
                        f"PROCEDURE_ID_MISMATCH: spec declares {spec['procedure_id']!r}, not {args.procedure_id!r}"
                    )
                skill_root = args.skill_root
                probe = proc.probe_procedure_contract(spec, skill_root)
                if probe['status'] != 'COMPATIBLE':
                    raise ValueError(f"PROCEDURE_CONTRACT_BROKEN: {probe.get('failed_step')}: {probe.get('detail')}")
                contract_status = 'VERIFIED'
            else:
                if args.skill_root is not None:
                    raise ValueError('PROCEDURE_SKILL_ROOT_CONFLICT: do not combine --skill with --skill-root')
                skill_meta = proc.resolve_managed_skill_for_procedure(
                    args.skill,
                    args.procedure_id,
                    verify_contract=bool(args.verify_contract),
                )
                spec = skill_meta['spec']
                skill_root = Path(skill_meta['skill_root'])
                contract_status = skill_meta['contract_status']
                min_model_class = skill_meta.get('min_model_class')
            route_name, deployment = proc.resolve_procedure_deployment(
                route=args.route,
                min_model_class=min_model_class,
                role='implementer',
                require_multimodal=proc.procedure_requires_multimodal(spec),
            )
            model_name = (deployment.get('native_profile') or {}).get('model')
            plan_fn, review_fn = proc.make_model_hooks(
                deployment,
                procedure_id=spec['procedure_id'],
                role='implementer',
            )
            receipt = proc.run_procedure(
                spec,
                workspace_root=args.workspace,
                target_file=args.target,
                prompt=args.prompt,
                skill_root=skill_root,
                run_dir=args.run_dir,
                plan_fn=plan_fn,
                review_fn=review_fn,
                params=parsed_params,
                allow_write=bool(args.approve_write),
                max_revisions=args.max_revisions,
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
        if args.workflow is not None:
            if args.procedure is not None:
                raise ValueError('Do not combine --workflow with --procedure')
            from . import workflow_engine as eng
            from . import workflow_ir_v2 as ir2
            compiled_v2 = eng.load_workflow_file(args.workflow)
            print(json.dumps(compiled_v2, ensure_ascii=False, indent=2) if args.format == 'json'
                  else ir2.render_compiled_v2(compiled_v2))
            return 0
        if args.spec is not None or args.analyze_skill is not None:
            from . import skill_procedure as proc
            if args.spec is not None:
                if args.procedure is not None:
                    raise ValueError('Do not combine --spec with --procedure')
                spec = proc.load_procedure_spec_file(args.spec)
            else:
                pid = args.procedure
                if not pid:
                    from . import managed_skills as managed
                    view = managed.effective_view(args.analyze_skill)
                    pid = (view.get('procedure') or {}).get('procedure_id')
                    if not pid:
                        raise ValueError(
                            f'PROCEDURE_SKILL_NOT_BOUND: {args.analyze_skill!r} has no bound procedure; pass --procedure <id>'
                        )
                spec = proc.load_procedure_spec(args.analyze_skill, pid)
            compiled_proc = proc.compile_procedure(
                spec,
                capabilities=proc.procedure_capabilities(),
                allowed_effects=proc.procedure_effects(),
            )
            print(json.dumps(compiled_proc, ensure_ascii=False, indent=2) if args.format == 'json'
                  else proc.render_compiled_procedure(compiled_proc))
            return 0
        if args.procedure is not None:
            raise ValueError('Specify --skill <skill_id> together with --procedure <id> (or use --spec <file.json>)')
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
