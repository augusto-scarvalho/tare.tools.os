# FLOW-12 Localized Replan with Progress Preservation (Subhypothesis B)

`relay/localized_replan.py` implements fail-closed localized replanning over durable `relay/workflow_ir.py` (`tare.tools/workflow-ir/1`) plans and `relay/workflow_reducer.py` observations without re-executing settled prefix nodes.

## Contract invariants

- **Reconciliation gate:** Any node observed as `UNKNOWN` vetoes replanning (`WORKFLOW_REPLAN_NEEDS_RECONCILIATION`) until external effects are reconciled.
- **Target check:** Only `FAILED` or `CANCELLED` nodes may trigger localized replanning (`WORKFLOW_REPLAN_TARGET_NOT_FAILED`).
- **Strict prefix immutability:** Every `SUCCEEDED` node outside the transitive affected subgraph of `failed_node` is carried forward unchanged into `revision + 1` with its `SUCCEEDED` observation intact; replacement nodes cannot overwrite preserved IDs (`WORKFLOW_REPLAN_MUTATES_PRESERVED_NODE`), and optional `settled_receipts` enforce 64-hex `input_sha256` and `output_sha256` provenance per preserved node.
- **Non-authoritative:** Emits a validated `tare.tools/localized-replan/1` receipt (`authority_granted: False`, `execution_performed: False`) with the next `reduce_workflow()` decision and exact step/cost savings vs full workflow restart.
