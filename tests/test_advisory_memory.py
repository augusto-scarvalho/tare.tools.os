"""Contract tests for MEM-04 (scoped advisory notes) and MEM-06 (finite consolidation)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import pytest

from compute_plane.native_journal import NativeJournal, save_json
from relay import advisory_memory as mem
from relay import advisory_memory_cli as mem_cli
from relay import context_recall, native_agent, work_context_reuse


def _make_project(tmp_path: Path) -> tuple[Path, Path]:
    project = tmp_path / 'repo'
    storage = tmp_path / 'storage'
    project.mkdir()
    storage.mkdir()
    (project / 'relay').mkdir()
    (project / 'relay' / 'engine.py').write_text('def run():\n    return 1\n', encoding='utf-8')
    (project / 'relay' / 'ui.py').write_text('def render():\n    return "ok"\n', encoding='utf-8')
    (project / 'docs').mkdir()
    (project / 'docs' / 'guide.md').write_text('# Guide\n', encoding='utf-8')
    return project, storage


# ---------------------------------------------------------------------------
# MEM-04: Lifecycle, Anchoring, Scope, Withdrawal & Rollback Safety
# ---------------------------------------------------------------------------

def test_storage_refuses_path_inside_project_repo(tmp_path: Path) -> None:
    project, _ = _make_project(tmp_path)
    inside = project / '.tare-memory'
    inside.mkdir()
    with pytest.raises(ValueError, match='outside the project repository'):
        mem.create_note(
            project,
            title='Bad storage',
            body='Should never live inside git tree.',
            cited_paths=['relay/engine.py'],
            storage_dir=inside,
        )


def test_source_anchored_freshness_drift_and_reanchor(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    created = mem.create_note(
        project,
        title='Engine returns int',
        body='relay/engine.py:run() returns integer 1; callers assume int.',
        cited_paths=['relay/engine.py'],
        scope_paths=['relay'],
        now=t0,
        storage_dir=storage,
    )
    assert created['status'] == 'CREATED'
    note = created['note']
    assert note['schema'] == mem.NOTE_SCHEMA
    assert note['authority'] == 'NONE'
    assert note['family'] == 'project_gotcha'
    assert note['origin']['kind'] == 'operator_note'
    assert note['review_state'] == 'reviewed'
    assert note['anchor_mode'] == 'source_anchored'

    # Fresh projection includes the note.
    proj = mem.project_advisory_notes(project, target_paths=['relay/engine.py'], now=t0, storage_dir=storage)
    assert proj['schema'] == mem.PROJECTION_SCHEMA
    assert proj['authority'] == 'NONE'
    assert proj['origin']['kind'] == 'advisory_note'
    assert [n['id'] for n in proj['notes']] == [note['note_id']]
    assert proj['omitted'] == []
    assert mem.snapshot_advisory_notes(proj) == proj

    # Out-of-scope target_paths omits cleanly.
    out = mem.project_advisory_notes(project, target_paths=['docs/guide.md'], now=t0, storage_dir=storage)
    assert out['notes'] == []
    assert out['omitted'] == [{'id': note['note_id'], 'title': note['title'], 'reason': 'out_of_scope'}]

    # Changing cited file invalidates note fail-closed (never auto-rehashed).
    (project / 'relay' / 'engine.py').write_text('def run():\n    return 2\n', encoding='utf-8')
    stale_proj = mem.project_advisory_notes(project, target_paths=['relay/engine.py'], now=t0, storage_dir=storage)
    assert stale_proj['notes'] == []
    assert stale_proj['omitted'] == [{
        'id': note['note_id'],
        'title': note['title'],
        'reason': 'changed',
        'paths': ['relay/engine.py'],
    }]

    # Frozen snapshot from t0 remains valid on resume without rereading modified disk file.
    assert mem.snapshot_advisory_notes(proj)['notes'][0]['id'] == note['note_id']

    # Re-anchoring via causal supersede produces revision 2 with updated hash.
    sup = mem.supersede_note(
        project,
        note['note_id'],
        body='relay/engine.py:run() now returns integer 2.',
        reanchor=True,
        now=t0 + timedelta(minutes=5),
        storage_dir=storage,
    )
    rev2 = sup['note']
    assert rev2['revision'] == 2
    assert rev2['supersedes'] == note['note_id']
    assert rev2['chain_root'] == note['note_id']
    fresh_again = mem.project_advisory_notes(project, target_paths=['relay/engine.py'], now=t0 + timedelta(minutes=6), storage_dir=storage)
    assert [n['id'] for n in fresh_again['notes']] == [rev2['note_id']]

    # Deleting cited file marks note missing.
    (project / 'relay' / 'engine.py').unlink()
    missing_proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=7), storage_dir=storage)
    assert missing_proj['notes'] == []
    assert missing_proj['omitted'][0]['reason'] == 'missing'


def test_operational_note_requires_reason_and_expires_fail_closed(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    with pytest.raises(ValueError, match='unanchored_reason'):
        mem.create_note(project, title='Env quirk', body='No reason provided', now=t0, storage_dir=storage)

    res = mem.create_note(
        project,
        title='PowerShell UTF-8 BOM',
        body='PowerShell 5.1 Set-Content -Encoding UTF8 writes BOM; use Python write_text.',
        unanchored_reason='Shell toolchain behavior not tied to a single repo file.',
        review_by_days=10,
        now=t0,
        storage_dir=storage,
    )
    nid = res['note']['note_id']
    assert mem.project_advisory_notes(project, now=t0 + timedelta(days=9), storage_dir=storage)['notes'][0]['id'] == nid

    expired = mem.project_advisory_notes(project, now=t0 + timedelta(days=10), storage_dir=storage)
    assert expired['notes'] == []
    assert expired['omitted'] == [{'id': nid, 'title': 'PowerShell UTF-8 BOM', 'reason': 'expired'}]

    renewed = mem.supersede_note(project, nid, reanchor=True, review_by_days=15, now=t0 + timedelta(days=11), storage_dir=storage)
    assert renewed['note']['revision'] == 2
    assert mem.project_advisory_notes(project, now=t0 + timedelta(days=20), storage_dir=storage)['notes'][0]['id'] == renewed['note']['note_id']


def test_withdraw_v2_rollback_safety_and_anti_resurrection(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    r1 = mem.create_note(
        project,
        title='Old claim',
        body='Tests skip slow markers by default.',
        cited_paths=['relay/engine.py'],
        now=t0,
        storage_dir=storage,
    )['note']
    r2 = mem.supersede_note(
        project,
        r1['note_id'],
        body='Tests actually run all markers by default.',
        now=t0 + timedelta(minutes=1),
        storage_dir=storage,
    )['note']

    withdrawn = mem.withdraw_note(
        project,
        r2['note_id'],
        reason='Fact was wrong and replaced by CI config.',
        now=t0 + timedelta(minutes=2),
        storage_dir=storage,
    )
    assert withdrawn['schema'] == mem.WITHDRAWN_NOTE_SCHEMA
    assert withdrawn['withdrawal']['original_schema'] == mem.NOTE_SCHEMA
    assert withdrawn['body'] == r2['body']  # audit trail preserved

    # Older v1 reader MUST refuse withdrawn v2 record conservatively.
    with pytest.raises(ValueError, match='Withdrawn or unsupported'):
        mem.validate_note_record(withdrawn, active_only=True)

    # Even if schema were tampered back to v1 while withdrawal remains, active_only refuses it.
    tampered = dict(withdrawn, schema=mem.NOTE_SCHEMA)
    with pytest.raises(ValueError, match='Withdrawn or unsupported'):
        mem.validate_note_record(tampered, active_only=True)

    # Projection excludes entire withdrawn chain and leaks zero withdrawn text into prefix.
    proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=3), storage_dir=storage)
    assert proj['notes'] == []
    assert proj['withdrawn_excluded'] == 2
    assert 'actually run all markers' not in proj['prefix']
    assert 'skip slow markers' not in proj['prefix']

    # Cannot supersede or approve a withdrawn note.
    with pytest.raises(ValueError, match='MEMORY_NOTE_WITHDRAWN_IMMUTABLE'):
        mem.supersede_note(project, r2['note_id'], body='Try revive', storage_dir=storage)
    with pytest.raises(ValueError, match='MEMORY_NOTE_WITHDRAWN_IMMUTABLE'):
        mem.approve_note(project, r2['note_id'], storage_dir=storage)

    # Agent cannot recreate or override a withdrawn content hash.
    with pytest.raises(ValueError, match='MEMORY_NOTE_WITHDRAWN_CONFLICT'):
        mem.create_note(
            project,
            title='Old claim',
            body='Tests actually run all markers by default.',
            origin_kind='agent_note',
            session_id='sess-1',
            cited_paths=['relay/engine.py'],
            storage_dir=storage,
        )
    with pytest.raises(ValueError, match='MEMORY_AGENT_CANNOT_OVERRIDE_WITHDRAWN'):
        mem.create_note(
            project,
            title='Old claim',
            body='Tests actually run all markers by default.',
            origin_kind='agent_note',
            session_id='sess-1',
            cited_paths=['relay/engine.py'],
            override_withdrawn=True,
            storage_dir=storage,
        )

    # Operator can explicitly override if intentionally re-introducing.
    revived = mem.create_note(
        project,
        title='Old claim',
        body='Tests actually run all markers by default.',
        origin_kind='operator_note',
        cited_paths=['relay/engine.py'],
        override_withdrawn=True,
        now=t0 + timedelta(minutes=4),
        storage_dir=storage,
    )
    assert revived['status'] == 'CREATED'


def test_agent_notes_frictionless_guardrails_priority_and_review_toggle(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    mem.configure(project, enabled=True, max_agent_notes_per_session=2, storage_dir=storage)

    # Agent note projects immediately by default (require_review_before_projection=False).
    a1 = mem.create_note(
        project,
        title='UI helper quirk',
        body='relay/ui.py returns ASCII only.',
        origin_kind='agent_note',
        recorded_by='conversation_agent',
        session_id='sess-abc',
        role='implementer',
        cited_paths=['relay/ui.py'],
        allow_duplicate=False,
        now=t0,
        storage_dir=storage,
    )
    assert a1['status'] == 'CREATED'
    assert a1['note']['review_state'] == 'unreviewed'

    # Duplicate does not burn session cap.
    dup = mem.create_note(
        project,
        title='UI helper quirk',
        body='relay/ui.py returns ASCII only.',
        origin_kind='agent_note',
        recorded_by='conversation_agent',
        session_id='sess-abc',
        cited_paths=['relay/ui.py'],
        allow_duplicate=False,
        now=t0 + timedelta(seconds=5),
        storage_dir=storage,
    )
    assert dup['status'] == 'ALREADY_EXISTS'

    # Second distinct note succeeds; third hits session cap.
    mem.create_note(
        project,
        title='Engine quirk',
        body='relay/engine.py must stay pure.',
        origin_kind='agent_note',
        recorded_by='conversation_agent',
        session_id='sess-abc',
        cited_paths=['relay/engine.py'],
        now=t0 + timedelta(seconds=10),
        storage_dir=storage,
    )
    with pytest.raises(ValueError, match='MEMORY_AGENT_SESSION_LIMIT_REACHED'):
        mem.create_note(
            project,
            title='Third quirk',
            body='Exceeds session limit.',
            origin_kind='agent_note',
            recorded_by='conversation_agent',
            session_id='sess-abc',
            unanchored_reason='Operational quirk',
            now=t0 + timedelta(seconds=20),
            storage_dir=storage,
        )

    # Default mode projects both agent_unreviewed notes.
    auto_proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=1), storage_dir=storage)
    assert len(auto_proj['notes']) == 2
    assert all(n['review_state'] == 'unreviewed' for n in auto_proj['notes'])

    # Enabling require_review_before_projection holds agent notes until approved.
    mem.configure(project, require_review_before_projection=True, storage_dir=storage)
    strict_proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=1), storage_dir=storage)
    assert strict_proj['notes'] == []
    assert all(o['reason'] == 'awaiting_review' for o in strict_proj['omitted'])

    # Approving a1 promotes it; operator_reviewed also takes budget priority over agent_unreviewed.
    mem.approve_note(project, a1['note']['note_id'], now=t0 + timedelta(minutes=2), storage_dir=storage)
    mem.configure(project, require_review_before_projection=False, storage_dir=storage)
    tight = mem.project_advisory_notes(project, max_bytes=700, now=t0 + timedelta(minutes=3), storage_dir=storage)
    assert [n['id'] for n in tight['notes']] == [a1['note']['note_id']]
    assert any(o['reason'] == 'budget_exceeded' for o in tight['omitted'])


def test_advisory_notes_never_spoof_parallel_work_context_reuse(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    note = mem.create_note(
        project,
        title='Not parallel',
        body='Distinct origin.',
        cited_paths=['relay/engine.py'],
        storage_dir=storage,
    )['note']
    fake_packet = tmp_path / 'fake.json'
    raw = json.dumps({'origin': {'kind': 'advisory_note'}, 'reports': [note]}).encode('utf-8')
    fake_packet.write_bytes(raw)
    with pytest.raises(ValueError, match='Only parallel findings are supported'):
        work_context_reuse.prepare(fake_packet, hashlib.sha256(raw).hexdigest(), project)


# ---------------------------------------------------------------------------
# MEM-06: Finite, Reviewable, Reproducible Consolidation
# ---------------------------------------------------------------------------

def test_mem06_consolidation_causal_order_idempotency_dedup_overlap_and_apply(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    # 1. Causal supersedes chain: rev1 -> rev2 (later correction must win).
    c1 = mem.create_note(
        project, title='Retry rule', body='Initial claim v1.', cited_paths=['relay/engine.py'],
        now=t0, storage_dir=storage,
    )['note']
    c2 = mem.supersede_note(
        project, c1['note_id'], body='Corrected claim v2.', now=t0 + timedelta(minutes=1), storage_dir=storage,
    )['note']

    # 2. Withdrawn note (must be permanently excluded, never reactivated).
    w1 = mem.create_note(
        project, title='Bad rule', body='Wrong memory to withdraw.', cited_paths=['relay/ui.py'],
        now=t0 + timedelta(minutes=2), storage_dir=storage,
    )['note']
    mem.withdraw_note(project, w1['note_id'], reason='Obsolete', now=t0 + timedelta(minutes=3), storage_dir=storage)

    # 3. Duplicate agent notes touching relay/engine.py (also overlaps with c2!).
    ag1 = mem.create_note(
        project, title='Engine lock', body='Always acquire custody_lock.',
        origin_kind='agent_note', session_id='s1', cited_paths=['relay/engine.py'],
        now=t0 + timedelta(minutes=4), storage_dir=storage,
    )['note']
    ag2 = mem.create_note(
        project, title='Engine lock', body='Always   acquire custody_lock.',
        origin_kind='agent_note', session_id='s2', cited_paths=['relay/engine.py'],
        now=t0 + timedelta(minutes=5), storage_dir=storage,
    )['note']

    # 4. Stale note (docs/guide.md changes before consolidation).
    st1 = mem.create_note(
        project, title='Guide layout', body='Guide has 1 line.', cited_paths=['docs/guide.md'],
        now=t0 + timedelta(minutes=6), storage_dir=storage,
    )['note']
    (project / 'docs' / 'guide.md').write_text('# Guide\nUpdated\n', encoding='utf-8')

    # Plan finite consolidation + verify idempotent retry produces identical batch_digest.
    plan1 = mem.plan_consolidation(project, max_batch=25, now=t0 + timedelta(minutes=10), storage_dir=storage)
    plan2 = mem.plan_consolidation(project, max_batch=25, now=t0 + timedelta(minutes=11), storage_dir=storage)
    assert plan1['status'] == 'PENDING_REVIEW'
    assert plan1['idempotent_replay'] is False
    assert plan2['idempotent_replay'] is True
    assert plan1['batch_digest'] == plan2['batch_digest']

    p = plan1['plan']
    assert [x['note_id'] for x in p['excluded_withdrawn']] == [w1['note_id']]
    assert [x['note_id'] for x in p['superseded_consumed']] == [c1['note_id']]
    assert [x['note_id'] for x in p['stale_for_archive']] == [st1['note_id']]
    assert len(p['duplicates_collapsed']) == 1
    # Overlap warning surfaces c2 and winning agent note sharing relay/engine.py.
    assert any('relay/engine.py' in w['shared_paths'] for w in p['overlap_warnings'])
    # Causal head c2 survived (not c1).
    kept_ids = {x['note_id'] for x in p['promote_candidates']}
    assert c2['note_id'] in kept_ids and c1['note_id'] not in kept_ids
    assert w1['note_id'] not in kept_ids

    # Apply consolidation + verify idempotent replay on second apply.
    applied1 = mem.apply_consolidation(project, plan1['batch_digest'], now=t0 + timedelta(minutes=12), storage_dir=storage)
    assert applied1['status'] == 'APPLIED'
    assert applied1['idempotent_replay'] is False
    receipt = applied1['applied_receipt']
    assert len(receipt['promoted']) == 1
    assert len(receipt['archived_duplicates']) == 1
    assert receipt['archived_stale'] == [st1['note_id']]
    assert receipt['excluded_withdrawn_count'] == 1

    applied2 = mem.apply_consolidation(project, plan1['batch_digest'], now=t0 + timedelta(minutes=13), storage_dir=storage)
    assert applied2['idempotent_replay'] is True
    assert applied2['applied_receipt'] == receipt

    # Promoted note has consolidated_note origin + derivation_batch_digest + reviewed state.
    new_id = receipt['promoted'][0]['to_note_id']
    info = mem.inspect_note(project, new_id, now=t0 + timedelta(minutes=14), storage_dir=storage)
    assert info['note']['origin']['kind'] == 'consolidated_note'
    assert info['note']['origin']['derivation_batch_digest'] == plan1['batch_digest']
    assert info['note']['review_state'] == 'reviewed'

    # Withdrawn note remains withdrawn; stale & duplicate notes are archived.
    assert mem.inspect_note(project, w1['note_id'], now=t0 + timedelta(minutes=14), storage_dir=storage)['evaluation']['status'] == 'withdrawn'
    assert mem.inspect_note(project, st1['note_id'], now=t0 + timedelta(minutes=14), storage_dir=storage)['evaluation']['status'] == 'archived'
    assert ag1['note_id'] != ag2['note_id']


def test_mem06_cursor_pagination_drift_refusal_and_discard(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    ids = []
    for i in range(3):
        n = mem.create_note(
            project,
            title=f'Note {i}',
            body=f'Body {i}',
            unanchored_reason='Operational note',
            now=t0 + timedelta(minutes=i),
            storage_dir=storage,
        )['note']
        ids.append(n['note_id'])

    b1 = mem.plan_consolidation(project, max_batch=2, now=t0 + timedelta(minutes=10), storage_dir=storage)
    assert len(b1['plan']['batch_note_ids']) == 2
    assert b1['plan']['next_cursor'] is not None

    b2 = mem.plan_consolidation(
        project, after_cursor=b1['plan']['next_cursor'], max_batch=2, now=t0 + timedelta(minutes=10), storage_dir=storage
    )
    assert len(b2['plan']['batch_note_ids']) == 1
    assert b2['plan']['next_cursor'] is None

    # Discard b2 cleanly; applying discarded candidate fails closed.
    disc = mem.discard_consolidation(project, b2['batch_digest'], reason='Not needed', storage_dir=storage)
    assert disc['status'] == 'DISCARDED'
    with pytest.raises(ValueError, match='CONSOLIDATION_ALREADY_DISCARDED'):
        mem.apply_consolidation(project, b2['batch_digest'], storage_dir=storage)

    # Mutate an input note of b1 (withdraw it) -> apply fails closed with withdrawal conflict.
    mem.withdraw_note(project, ids[0], reason='Changed mind', now=t0 + timedelta(minutes=11), storage_dir=storage)
    with pytest.raises(ValueError, match='CONSOLIDATION_WITHDRAWN_CONFLICT'):
        mem.apply_consolidation(project, b1['batch_digest'], now=t0 + timedelta(minutes=12), storage_dir=storage)


def test_mem06_apply_rechecks_stale_notes_when_cited_file_reverts(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    guide = project / 'docs' / 'guide.md'
    original = guide.read_text(encoding='utf-8')

    # Note created while cited file is at state A.
    note = mem.create_note(
        project,
        title='Guide invariant',
        body='Guide stays at version A.',
        cited_paths=['docs/guide.md'],
        now=t0,
        storage_dir=storage,
    )['note']
    nid = note['note_id']

    # State A -> B -> Plan: note is stale and planned for archival.
    guide.write_text('# Guide\nChanged to B\n', encoding='utf-8')
    plan = mem.plan_consolidation(project, max_batch=25, now=t0 + timedelta(minutes=1), storage_dir=storage)
    assert [x['note_id'] for x in plan['plan']['stale_for_archive']] == [nid]

    # Restore B -> A before Apply: apply must refuse, ask to replan, and keep note active & projected.
    guide.write_text(original, encoding='utf-8')
    with pytest.raises(ValueError, match=r'CONSOLIDATION_INPUT_DRIFT:.*no longer stale \(active\); replan consolidation'):
        mem.apply_consolidation(project, plan['batch_digest'], now=t0 + timedelta(minutes=2), storage_dir=storage)

    assert mem.inspect_note(project, nid, now=t0 + timedelta(minutes=2), storage_dir=storage)['evaluation']['status'] == 'active'
    proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=2), storage_dir=storage)
    assert [n['id'] for n in proj['notes']] == [nid]
    listed_batches = mem.list_consolidations(project, storage_dir=storage)
    assert listed_batches[0]['status'] == 'PENDING_REVIEW'

    # If file stays at state B, the planned batch archives normally.
    guide.write_text('# Guide\nChanged to B\n', encoding='utf-8')
    applied = mem.apply_consolidation(project, plan['batch_digest'], now=t0 + timedelta(minutes=3), storage_dir=storage)
    assert applied['status'] == 'APPLIED'
    assert applied['applied_receipt']['archived_stale'] == [nid]
    assert mem.inspect_note(project, nid, now=t0 + timedelta(minutes=3), storage_dir=storage)['evaluation']['status'] == 'archived'


def test_mem06_apply_stale_recheck_allows_archive_stale_false_and_crash_resume(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    guide = project / 'docs' / 'guide.md'
    original = guide.read_text(encoding='utf-8')

    # Case 1: archive_stale=False should not block unrelated promotions if a stale note reverted.
    n_stale = mem.create_note(
        project, title='Guide A', body='Guide A body.', cited_paths=['docs/guide.md'], now=t0, storage_dir=storage,
    )['note']
    n_agent = mem.create_note(
        project, title='Engine rule', body='Keep engine pure.', origin_kind='agent_note', session_id='s1',
        cited_paths=['relay/engine.py'], now=t0 + timedelta(minutes=1), storage_dir=storage,
    )['note']
    guide.write_text('# Guide B\n', encoding='utf-8')
    plan = mem.plan_consolidation(project, max_batch=25, now=t0 + timedelta(minutes=2), storage_dir=storage)
    guide.write_text(original, encoding='utf-8')

    applied_no_archive = mem.apply_consolidation(
        project, plan['batch_digest'], archive_stale=False, now=t0 + timedelta(minutes=3), storage_dir=storage,
    )
    assert applied_no_archive['status'] == 'APPLIED'
    assert applied_no_archive['applied_receipt']['archived_stale'] == []
    assert len(applied_no_archive['applied_receipt']['promoted']) == 1
    assert mem.inspect_note(project, n_stale['note_id'], now=t0 + timedelta(minutes=3), storage_dir=storage)['evaluation']['status'] == 'active'

    # Case 2: crash-resume after stale note was already archived by APPLYING batch completes cleanly.
    guide.write_text('# Guide C\n', encoding='utf-8')
    plan2 = mem.plan_consolidation(project, max_batch=25, now=t0 + timedelta(minutes=4), storage_dir=storage)
    bd = plan2['batch_digest']
    store, _, _ = mem._storage_base(project, storage_dir=storage)
    cand_path = mem._consolidation_path(store, bd)
    cand = json.loads(cand_path.read_text(encoding='utf-8'))
    cand['status'] = 'APPLYING'
    cand['apply_options'] = {'archive_stale': True, 'promote_agent_notes': True}
    cand_path.write_text(json.dumps(cand, indent=2), encoding='utf-8')
    note_path = mem._note_path(store, n_stale['note_id'])
    archived_note = json.loads(note_path.read_text(encoding='utf-8'))
    archived_note['archived'] = True
    archived_note['archived_reason'] = f'stale_archived:batch:{bd}'
    note_path.write_text(json.dumps(archived_note, indent=2), encoding='utf-8')

    resumed = mem.apply_consolidation(project, bd, now=t0 + timedelta(minutes=5), storage_dir=storage)
    assert resumed['status'] == 'APPLIED'
    assert resumed['applied_receipt']['archived_stale'] == [n_stale['note_id']]
    assert n_agent['note_id'] != n_stale['note_id']


# ---------------------------------------------------------------------------
# CLI, native_agent config, and context_recall /usage integration
# ---------------------------------------------------------------------------

def test_cli_end_to_end_and_context_recall_explanation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project, storage = _make_project(tmp_path)

    assert mem_cli.main(['toggle', '--root', str(project), '--storage-root', str(storage), '--enable', '--json']) == 0
    cfg = json.loads(capsys.readouterr().out)
    assert cfg['enabled'] is True

    assert mem_cli.main([
        'create', '--root', str(project), '--storage-root', str(storage),
        '--title', 'CLI Gotcha', '--body', 'Keep engine.py pure.',
        '--cite', 'relay/engine.py', '--scope-path', 'relay', '--json',
    ]) == 0
    created = json.loads(capsys.readouterr().out)
    nid = created['note']['note_id']

    assert mem_cli.main(['list', '--root', str(project), '--storage-root', str(storage), '--json']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed['notes']) == 1

    assert mem_cli.main(['project', '--root', str(project), '--storage-root', str(storage), '--json']) == 0
    proj = json.loads(capsys.readouterr().out)
    assert [n['id'] for n in proj['notes']] == [nid]

    # native_agent.configuration validates frozen advisory_notes projection.
    validated_cfg = native_agent.configuration({
        'schema': 'tare.tools/native-agent-config/1',
        'role': 'implementer',
        'repositories': {'project': str(project)},
        'advisory_notes': proj,
    })
    assert validated_cfg['advisory_notes']['prefix_sha256'] == proj['prefix_sha256']

    # deployment_for_advisory_notes populates prompt_cache_key for openai-codex-responses when absent.
    dep = {'native_profile': {'protocol': 'openai-codex-responses', 'model': 'gpt-x', 'parameters_json': '{}'}}
    wired = mem.deployment_for_advisory_notes(dep, proj, 'implementer')
    assert 'prompt_cache_key' in json.loads(wired['native_profile']['parameters_json'])

    # context_recall.inspect_session_context & render_report explain advisory_notes_reuse for /usage.
    custody = tmp_path / 'session'
    custody.mkdir()
    save_json(custody / 'native-agent.json', {
        'schema': 'tare.tools/native-agent/2',
        'session_id': 'sess-recall-1',
        'instruction': 'Inspect engine',
        'config': validated_cfg,
        'invocations': [],
    })
    NativeJournal(custody / 'journal.jsonl').append({'kind': 'session_started', 'session_id': 'sess-recall-1'})
    report = context_recall.inspect_session_context(custody)
    an = report['explanation']['projection_policy']['advisory_notes_reuse']
    assert an['notes_included'] == 1
    assert an['reviewed_included'] == 1
    assert an['agent_unreviewed_included'] == 0
    rendered = context_recall.render_report(report)
    assert 'Advisory project notes (project_gotcha): 1 included (1 reviewed, 0 agent_unreviewed)' in rendered
    rows = context_recall.usage_rows(custody)
    assert len(rows) == 1 and 'Advisory project notes' in rows[0]['body']

    # Withdraw via CLI and confirm status.
    assert mem_cli.main([
        'withdraw', '--root', str(project), '--storage-root', str(storage),
        nid, '--reason', 'No longer applies', '--json',
    ]) == 0
    wd = json.loads(capsys.readouterr().out)
    assert wd['note']['schema'] == mem.WITHDRAWN_NOTE_SCHEMA


def _write_reviewed_findings(tmp_path: Path, project: Path, rel_path: str, question: str, summary: str) -> tuple[Path, str]:
    from graph_backlog.jsonutil import sha256_canonical

    raw = (project / rel_path).read_bytes()
    file_sha = hashlib.sha256(raw).hexdigest()
    fdir = tmp_path / ('findings-' + file_sha[:8])
    (fdir / 'sources').mkdir(parents=True, exist_ok=True)
    (fdir / 'sources' / f'{file_sha}.txt').write_bytes(raw)
    packet = {
        'schema': 'tare.tools/planning-findings/1',
        'authority': 'NONE',
        'root': str(project.resolve()),
        'origin': {'kind': 'parallel', 'directory': str(fdir)},
        'omitted': [],
        'review': {
            'status': 'OPERATOR_SELECTED_FOR_PLANNING',
            'note': 'Reviewed exploration note',
            'meaning': 'Reviewed input selection; not independent approval or proof of current correctness.',
        },
        'reports': [{
            'id': 'r1',
            'question': question,
            'session': str(fdir / 's1'),
            'status': 'PROPOSED',
            'coverage': [],
            'artifact_sha256': 'a' * 64,
            'artifact': {
                'schema': 'tare.tools/native-artifact/1',
                'role': 'explorer',
                'kind': 'exploration',
                'authority': 'NONE',
                'session_id': 's1',
                'profile_digest': 'b' * 64,
                'payload': {
                    'summary': summary,
                    'locations': [{'repository': 'project', 'path': rel_path, 'line': 1, 'claim': 'entry'}],
                    'sources': [{'repository': 'project', 'path': rel_path, 'sha256': file_sha}],
                    'remaining': [],
                },
            },
            'sources': [{
                'repository': 'project',
                'path': rel_path,
                'sha256': file_sha,
                'snapshot': f'sources/{file_sha}.txt',
            }],
            'web_citations': [],
        }],
    }
    manifest = fdir / 'manifest.json'
    save_json(manifest, packet)
    return manifest, sha256_canonical(packet)


def test_mem06_consolidation_with_planning_findings_import_and_drift(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    manifest, digest = _write_reviewed_findings(
        tmp_path,
        project,
        'relay/engine.py',
        'Engine return type',
        'run() returns integer 1 and has no side effects.',
    )

    plan = mem.plan_consolidation(
        project, findings=[(manifest, digest)], now=t0, storage_dir=storage
    )
    assert len(plan['plan']['findings_to_import']) == 1
    assert plan['plan']['findings_omitted'] == []

    # Mutating cited file between plan and apply fails closed on drift.
    (project / 'relay' / 'engine.py').write_text('def run():\n    return 99\n', encoding='utf-8')
    with pytest.raises(ValueError, match='CONSOLIDATION_INPUT_DRIFT'):
        mem.apply_consolidation(project, plan['batch_digest'], now=t0 + timedelta(minutes=1), storage_dir=storage)

    # Restore file and apply cleanly -> creates reviewed consolidated_note.
    (project / 'relay' / 'engine.py').write_text('def run():\n    return 1\n', encoding='utf-8')
    applied = mem.apply_consolidation(project, plan['batch_digest'], now=t0 + timedelta(minutes=2), storage_dir=storage)
    assert len(applied['applied_receipt']['imported_findings']) == 1
    imported_id = applied['applied_receipt']['imported_findings'][0]
    info = mem.inspect_note(project, imported_id, now=t0 + timedelta(minutes=3), storage_dir=storage)
    assert info['note']['origin']['kind'] == 'consolidated_note'
    assert info['note']['review_state'] == 'reviewed'


def test_tare_ops_memory_subcommand_full_cli_flow(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    import tare_ops

    project, storage = _make_project(tmp_path)
    # Create an agent note directly, then inspect, approve, supersede, and consolidate via `tare memory`.
    ag = mem.create_note(
        project,
        title='Agent discovery',
        body='ui.py needs UTF-8 safe output.',
        origin_kind='agent_note',
        recorded_by='conversation_agent',
        session_id='sess-cli-1',
        cited_paths=['relay/ui.py'],
        storage_dir=storage,
    )['note']

    assert tare_ops.main(['memory', 'status', '--root', str(project), '--storage-root', str(storage), '--json']) == 0
    st = json.loads(capsys.readouterr().out)
    assert st['notes_count'] == 1

    assert tare_ops.main(['memory', 'inspect', '--root', str(project), '--storage-root', str(storage), ag['note_id'], '--json']) == 0
    insp = json.loads(capsys.readouterr().out)
    assert insp['note']['note_id'] == ag['note_id']

    assert tare_ops.main(['memory', 'consolidate', '--root', str(project), '--storage-root', str(storage), '--json']) == 0
    cand = json.loads(capsys.readouterr().out)
    bd = cand['batch_digest']

    assert tare_ops.main(['memory', 'consolidate', '--root', str(project), '--storage-root', str(storage), '--apply', bd, '--json']) == 0
    applied = json.loads(capsys.readouterr().out)
    assert applied['status'] == 'APPLIED'
    new_id = applied['applied_receipt']['promoted'][0]['to_note_id']

    assert tare_ops.main(['memory', 'supersede', '--root', str(project), '--storage-root', str(storage), new_id, '--body', 'Updated ui.py guidance.', '--json']) == 0
    sup = json.loads(capsys.readouterr().out)
    assert sup['note']['revision'] == 3

    assert tare_ops.main(['memory', 'consolidate', '--root', str(project), '--storage-root', str(storage), '--list', '--json']) == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed['consolidations']) == 1


def test_work_run_resume_and_snapshot_tamper_boundaries(tmp_path: Path) -> None:
    from relay import work_run

    project, storage = _make_project(tmp_path)
    mem.create_note(project, title='Pure engine', body='No side effects.', cited_paths=['relay/engine.py'], storage_dir=storage)
    proj = mem.project_advisory_notes(project, storage_dir=storage)

    # Tampering frozen prefix fails closed.
    bad = dict(proj, prefix=proj['prefix'] + ' ')
    with pytest.raises(ValueError, match='prefix changed'):
        mem.snapshot_advisory_notes(bad)

    # Resuming a Work with a new advisory_notes override fails closed.
    with pytest.raises(ValueError, match='WORK_RESUME_REUSES_ORIGINAL_ADVISORY_NOTES'):
        work_run._run_work('fake-work', resume=True, advisory_notes=True)


def test_withdrawing_latest_revision_blocks_resurrecting_earlier_revision_content(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)

    rev1 = mem.create_note(
        project, title='Revision A', body='Original content A.', cited_paths=['relay/engine.py'],
        now=t0, storage_dir=storage,
    )['note']
    rev2 = mem.supersede_note(
        project, rev1['note_id'], title='Revision B', body='Updated content B.',
        now=t0 + timedelta(minutes=1), storage_dir=storage,
    )['note']
    mem.withdraw_note(project, rev2['note_id'], reason='Retract entire chain', now=t0 + timedelta(minutes=2), storage_dir=storage)

    # Agent must NOT be able to recreate earlier revision A content under a new chain.
    with pytest.raises(ValueError, match='MEMORY_NOTE_WITHDRAWN_CONFLICT'):
        mem.create_note(
            project,
            title='Revision A',
            body='Original content A.',
            origin_kind='agent_note',
            session_id='sess-resurrect',
            cited_paths=['relay/engine.py'],
            now=t0 + timedelta(minutes=3),
            storage_dir=storage,
        )


def test_full_16kib_projection_passes_snapshot_validation(tmp_path: Path) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    # Create 8 max-sized (2048-byte) notes -> exceeds 16 KiB cap so projection packs up to budget.
    for i in range(8):
        mem.create_note(
            project,
            title=f'Large gotcha {i}',
            body=(f'block-{i}-' + 'x' * 2000)[:2048],
            cited_paths=['relay/engine.py'],
            now=t0 + timedelta(seconds=i),
            storage_dir=storage,
        )
    proj = mem.project_advisory_notes(project, now=t0 + timedelta(minutes=1), storage_dir=storage)
    assert len(proj['notes']) >= 5
    assert proj['bytes'] <= mem.MAX_PROJECTION_BYTES
    assert any(o['reason'] == 'budget_exceeded' for o in proj['omitted'])
    # Runtime snapshot_advisory_notes MUST accept every valid projection returned by project_advisory_notes.
    assert mem.snapshot_advisory_notes(proj) == proj


def test_interrupted_consolidation_apply_is_retryable_without_duplicates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project, storage = _make_project(tmp_path)
    t0 = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
    mem.create_note(
        project,
        title='Agent fact',
        body='ui.py needs ASCII safe titles.',
        origin_kind='agent_note',
        session_id='sess-int',
        cited_paths=['relay/ui.py'],
        now=t0,
        storage_dir=storage,
    )
    manifest, digest = _write_reviewed_findings(
        tmp_path,
        project,
        'relay/engine.py',
        'Engine purity',
        'run() returns integer 1 with zero writes.',
    )
    plan = mem.plan_consolidation(project, findings=[(manifest, digest)], now=t0 + timedelta(minutes=1), storage_dir=storage)
    bd = plan['batch_digest']

    # Simulate crash right when sealing final APPLIED candidate.json (after note writes finished!).
    real_save_json = mem.save_json
    calls = {'count': 0}

    def fail_on_applied_seal(path, data, **kwargs):
        if Path(path).name == 'candidate.json' and isinstance(data, dict) and data.get('status') == 'APPLIED':
            calls['count'] += 1
            if calls['count'] == 1:
                raise OSError('simulated disk interruption before APPLIED seal')
        return real_save_json(path, data, **kwargs)

    monkeypatch.setattr(mem, 'save_json', fail_on_applied_seal)
    with pytest.raises(OSError, match='simulated disk interruption'):
        mem.apply_consolidation(project, bd, now=t0 + timedelta(minutes=2), storage_dir=storage)

    # Candidate is in APPLYING state; discarding is refused, retrying apply succeeds cleanly with zero duplicate imports.
    with pytest.raises(ValueError, match='apply is in progress'):
        mem.discard_consolidation(project, bd, reason='abort', storage_dir=storage)

    recovered = mem.apply_consolidation(project, bd, now=t0 + timedelta(minutes=3), storage_dir=storage)
    assert recovered['status'] == 'APPLIED'
    assert len(recovered['applied_receipt']['promoted']) == 1
    assert len(recovered['applied_receipt']['imported_findings']) == 1
    active_notes = mem.list_notes(project, status_filter='active', now=t0 + timedelta(minutes=4), storage_dir=storage)
    assert len(active_notes) == 2


def test_work_control_state_accepts_host_v3_schema(tmp_path: Path) -> None:
    from relay import work_control

    host = tmp_path / 'host.json'
    save_json(host, {'schema': 'tare.tools/native-work-host/3', 'deadline_utc': 123456.0, 'advisory_notes': {}})
    parsed = work_control._state(host, 'host')
    assert parsed['schema'] == 'tare.tools/native-work-host/3'
