"""FLOW-05 passive instrumentation: attempt -> result linkage without learning barriers or prompt leaks."""
import json
from pathlib import Path

from relay import work_inference
from scripts.round_table.report_round_table_telemetry import collect, terminal
from test_inference_telemetry import save
from test_native_work_telemetry import native_call, usage, work


def _outcome(session_id="sess-1", invocation_id="inv-1", **overrides):
    data = {
        "session_id": session_id,
        "invocation_id": invocation_id,
        "role": "implementer",
        "status": "PROPOSED",
        "model_calls": 2,
        "elapsed_from_preparation_ms": 1450.5,
        "output": "PRIVATE OUTPUT TEXT THAT MUST NEVER BE EXPORTED",
        "reason": "PRIVATE FREE-FORM REASON",
        "runtime_observation": {
            "deployment": "openai-api",
            "model": "gpt-6.1-sol",
            "protocol": "openai-responses",
            "endpoint": "https://secret.example/v1",
            "api_key": "sk-secret",
        },
        "usage_coverage": {
            "generation_intents": 2,
            "missing_generation_observations": 0,
            "observation_failures": 0,
        },
    }
    data.update(overrides)
    return data


def test_native_usage_separates_provider_reported_cost_from_tariff_estimate_and_projects_started_at(tmp_path):
    reported_call = native_call(
        "sess-cost/model/1",
        observation={
            "status": "complete",
            "requested_model": "req-or",
            "observed_model": "obs-or",
            "duration_ms": 42,
            "started_at": "2026-11-30T18:00:00+00:00",
        },
        cost={
            "currency": "USD",
            "known_amount": "0.125",
            "complete": True,
            "basis": "provider_reported",
            "source": "openrouter.usage.cost",
        },
    )
    estimated_call = native_call(
        "sess-cost/model/2",
        observation={
            "status": "complete",
            "requested_model": "req-api",
            "observed_model": "obs-api",
            "duration_ms": 55,
        },
        cost={
            "currency": "USD",
            "known_amount": "0.375",
            "complete": True,
            "tariff": {"currency": "USD", "source": "reference", "effective_at": "2026-11-30", "rates_json": "{}"},
        },
    )
    save(tmp_path / "usage.json", {**usage(reported_call, estimated_call), "session_id": "sess-cost"})
    report = collect([tmp_path])
    by_call = {r["call_id"]: r for r in report["rows"]}

    assert by_call["sess-cost/model/1"]["reported_cost_usd"] == "0.125"
    assert by_call["sess-cost/model/1"]["estimated_cost_usd"] is None
    assert by_call["sess-cost/model/1"]["started_at"] == "2026-11-30T18:00:00+00:00"

    assert by_call["sess-cost/model/2"]["reported_cost_usd"] is None
    assert by_call["sess-cost/model/2"]["estimated_cost_usd"] == "0.375"
    assert by_call["sess-cost/model/2"]["started_at"] is None

    assert report["summary"]["reported_cost_usd"] == "0.125"
    assert report["summary"]["estimated_cost_usd"] == "0.375"
    assert report["summary"]["cost_records"] == 2


def test_work_run_call_rows_carry_direct_attempt_outcome_and_settlement_fields(tmp_path):
    call = native_call("sess-w/model/1")
    save(tmp_path / "stage/usage.json", {**usage(call), "session_id": "sess-w"})
    save(
        tmp_path / "runs/r1/run.json",
        work(
            "run-uuid-1",
            status="SETTLED",
            admission={"verdict": "ADMITTED"},
            landing={"landed": True},
            inference_calls=[{"session_id": "sess-w", "call_id": "sess-w/model/1", "stage": "implement"}],
        ),
    )
    report = collect([tmp_path])
    row, = report["rows"]
    assert row["work_link"] == "recorded"
    assert row["attempt_id"] == "run-uuid-1"
    assert row["attempt_outcome"] == "SETTLED"
    assert row["work_admitted"] is True
    assert row["work_landed"] is True
    assert row["work_settlement_confirmed"] is True


def _single_state(session_id, invocation_id):
    return {"session_id": session_id, "invocations": [{"id": invocation_id}]}


def test_native_session_and_delegated_unit_link_attempt_to_result_without_leaking_text(tmp_path):
    unit_dir = tmp_path / "conv-1" / "units" / "unit-abc"
    sess_dir = unit_dir / "session-1"
    save(sess_dir / "usage.json", {**usage(native_call("s-unit/model/1")), "session_id": "s-unit"})
    save(sess_dir / "native-agent.json", _single_state("s-unit", "inv-uuid-1"))
    save(sess_dir / "outcome.json", _outcome(session_id="s-unit", invocation_id="inv-uuid-1"))
    save(
        unit_dir / "receipt.json",
        {
            "unit": {"id": "unit-abc", "prompt": "PRIVATE UNIT PROMPT"},
            "rungs": [
                {
                    "route": "openai-api",
                    "verdict": "VERIFIED",
                    "audit": {"verdict": "ACCEPT", "summary": "PRIVATE AUDIT SUMMARY"},
                }
            ],
            "result": {"verdict": "VERIFIED", "applied": True, "route": "openai-api"},
            "finished": "2026-11-30T19:00:00+00:00",
        },
    )

    report = collect([tmp_path])
    assert not report["warnings"]
    assert len(report["session_attempts"]) == 1
    attempt = report["session_attempts"][0]
    assert attempt["attempt_id"] == "s-unit:inv-uuid-1"
    assert attempt["status"] == "PROPOSED"
    assert attempt["role"] == "implementer"
    assert attempt["elapsed_ms"] == 1450.5
    assert attempt["runtime_identity"] == {
        "deployment": "openai-api",
        "model": "gpt-6.1-sol",
        "protocol": "openai-responses",
    }
    assert attempt["unit_result"] == {
        "unit_id": "unit-abc",
        "unit_rung": 1,
        "unit_route": "openai-api",
        "unit_verdict": "VERIFIED",
        "unit_applied": True,
        "unit_audit_verdict": "ACCEPT",
        "unit_finished_at": "2026-11-30T19:00:00+00:00",
    }
    assert attempt["inference_usage"]["calls"] == 1
    assert attempt["inference_usage"]["input_tokens"] == 100

    row, = report["rows"]
    assert row["session_attempt_link"] == "recorded"
    assert row["attempt_id"] == "s-unit:inv-uuid-1"
    assert row["attempt_outcome"] == "PROPOSED"
    assert row["unit_id"] == "unit-abc"
    assert row["unit_verdict"] == "VERIFIED"
    assert row["unit_applied"] is True
    assert row["unit_audit_verdict"] == "ACCEPT"

    assert report["attempt_summary"] == {
        "attempts": 1,
        "by_status": {"PROPOSED": 1},
        "linked_calls": 1,
        "unit_verified": 1,
        "unit_applied": 1,
    }
    rendered = terminal(report)
    assert "Session attempts: 1 | linked calls: 1 | unit verified: 1 | unit applied: 1" in rendered
    dumped = json.dumps(report)
    for forbidden in ("PRIVATE", "sk-secret", "secret.example"):
        assert forbidden not in dumped


def test_malformed_mismatched_and_contradictory_session_outcomes_fail_safely_without_blocking(tmp_path):
    # 1. Mismatched session_id in outcome.json warns and does not link.
    d1 = tmp_path / "mismatch"
    save(d1 / "usage.json", {**usage(native_call("s1/model/1")), "session_id": "s1"})
    save(d1 / "outcome.json", _outcome(session_id="other-session", invocation_id="inv-1"))

    # 2. Malformed outcome.json warns without dropping usage calls.
    d2 = tmp_path / "broken"
    save(d2 / "usage.json", {**usage(native_call("s2/model/1")), "session_id": "s2"})
    (d2 / "outcome.json").write_text("{not json", encoding="utf-8")

    # 3. Contradictory duplicate outcome.json for the same attempt_id marks CONTRADICTORY and refuses call link.
    d3a = tmp_path / "dup_a"
    d3b = tmp_path / "dup_b"
    save(d3a / "usage.json", {**usage(native_call("s3/model/1")), "session_id": "s3"})
    save(d3a / "native-agent.json", _single_state("s3", "inv-3"))
    save(d3a / "outcome.json", _outcome(session_id="s3", invocation_id="inv-3", status="PROPOSED"))
    save(d3b / "usage.json", {**usage(native_call("s3/model/1")), "session_id": "s3"})
    save(d3b / "native-agent.json", _single_state("s3", "inv-3"))
    save(d3b / "outcome.json", _outcome(session_id="s3", invocation_id="inv-3", status="BLOCKED"))

    report = collect([tmp_path])
    by_sid = {r["session_id"]: r for r in report["rows"]}
    assert set(by_sid) == {"s1", "s2", "s3"}
    assert "session_attempt_link" not in by_sid["s1"]
    assert "session_attempt_link" not in by_sid["s2"]
    assert by_sid["s3"]["session_attempt_link"] == "contradictory"
    assert "attempt_id" not in by_sid["s3"]
    contradictory = [a for a in report["session_attempts"] if a["attempt_id"] == "s3:inv-3"]
    assert len(contradictory) == 1 and contradictory[0]["status"] == "CONTRADICTORY"
    reasons = {w["reason"] for w in report["warnings"]}
    assert {"session_id_mismatch", "JSONDecodeError", "contradictory_session_attempt"} <= reasons


def test_optional_work_telemetry_failure_does_not_block_journal_append(tmp_path, monkeypatch):
    class MemoryJournal:
        def __init__(self):
            self.events = []

        def append(self, event):
            self.events.append(event)
            return event

    receipt = {}
    journal = MemoryJournal()
    with work_inference.scope():
        work_inference.bind(receipt, tmp_path / "unwritable" / "run.json")
        monkeypatch.setattr("compute_plane.native_journal.save_json", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
        wrapped = work_inference.wrap(journal, "sess-opt", "implement")
        event = {"kind": "model_requested", "call_id": "sess-opt/model/1"}
        assert wrapped.append(event) == event

    assert journal.events == [event]
    assert receipt["inference_observation_failures"] == 1
    assert receipt["inference_calls"] == [{"session_id": "sess-opt", "call_id": "sess-opt/model/1", "stage": "implement"}]


def test_resumed_multi_invocation_session_attributes_only_latest_invocation_calls(tmp_path):
    from compute_plane.native_journal import NativeJournal

    sess_dir = tmp_path / "resumed-sess"
    sess_dir.mkdir()
    j = NativeJournal(sess_dir / "journal.jsonl")
    j.append({"kind": "session_started", "session_id": "s-res"})
    j.append({"kind": "model_requested", "call_id": "s-res/model/1"})
    j.append({"kind": "model_requested", "call_id": "s-res/model/2"})
    save(
        sess_dir / "native-agent.json",
        {
            "session_id": "s-res",
            "invocations": [
                {"id": "inv-1", "journal_start": 0, "journal_end": 2},
                {"id": "inv-2", "journal_start": 2, "journal_end": 3},
            ],
        },
    )
    save(
        sess_dir / "usage.json",
        {**usage(native_call("s-res/model/1"), native_call("s-res/model/2")), "session_id": "s-res"},
    )
    save(sess_dir / "outcome.json", _outcome(session_id="s-res", invocation_id="inv-2", status="PROPOSED"))

    report = collect([tmp_path])
    by_call = {r["call_id"]: r for r in report["rows"]}
    assert "session_attempt_link" not in by_call["s-res/model/1"]
    assert by_call["s-res/model/2"]["session_attempt_link"] == "recorded"
    assert by_call["s-res/model/2"]["attempt_id"] == "s-res:inv-2"
    attempt, = report["session_attempts"]
    assert attempt["inference_link"] == "recorded"
    assert attempt["invocation_call_ids"] == ["s-res/model/2"]
    assert attempt["inference_usage"]["calls"] == 1
    assert attempt["inference_usage"]["estimated_cost_usd"] == "0.25"
    assert report["summary"]["calls"] == 2
    assert report["summary"]["estimated_cost_usd"] == "0.50"

    # Regression (#361): removing native-agent.json removes proof of invocation boundaries;
    # preserve session totals while leaving per-attempt attribution unknown (never charge old calls to inv-2).
    (sess_dir / "native-agent.json").unlink()
    report_missing = collect([tmp_path])
    assert report_missing["summary"]["calls"] == 2
    assert report_missing["summary"]["estimated_cost_usd"] == "0.50"
    by_call_missing = {r["call_id"]: r for r in report_missing["rows"]}
    assert "session_attempt_link" not in by_call_missing["s-res/model/1"]
    assert "session_attempt_link" not in by_call_missing["s-res/model/2"]
    attempt_missing, = report_missing["session_attempts"]
    assert attempt_missing["inference_link"] == "unknown"
    assert attempt_missing["invocation_call_ids"] is None
    assert attempt_missing["inference_usage"] == {
        "calls": None,
        "input_tokens": None,
        "output_tokens": None,
        "reported_cost_usd": None,
        "estimated_cost_usd": None,
        "unknown_cost_calls": None,
    }
    assert report_missing["attempt_summary"]["linked_calls"] == 0
    assert {"source": "native-agent.json", "reason": "invocation_state_missing"} in report_missing["warnings"]


def test_rejected_unit_result_verdict_overrides_rung_verified(tmp_path):
    unit_dir = tmp_path / "conv-2" / "units" / "unit-rej"
    sess_dir = unit_dir / "session-1"
    save(sess_dir / "usage.json", {**usage(native_call("s-rej/model/1")), "session_id": "s-rej"})
    save(sess_dir / "native-agent.json", _single_state("s-rej", "inv-rej"))
    save(sess_dir / "outcome.json", _outcome(session_id="s-rej", invocation_id="inv-rej"))
    save(
        unit_dir / "receipt.json",
        {
            "unit": {"id": "unit-rej"},
            "rungs": [{"route": "openai-api", "verdict": "VERIFIED", "audit": {"verdict": "REVISE"}}],
            "result": {"verdict": "NOT_REVIEWED", "applied": False, "route": "openai-api", "audit": {"verdict": "REVISE"}},
        },
    )

    report = collect([tmp_path])
    row, = report["rows"]
    assert row["unit_verdict"] == "NOT_REVIEWED"
    assert row["unit_applied"] is False
    assert row["unit_audit_verdict"] == "REVISE"
    assert report["attempt_summary"]["unit_verified"] == 0
    assert report["attempt_summary"]["unit_applied"] == 0
