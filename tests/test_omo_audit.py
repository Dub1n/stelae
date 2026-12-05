import sqlite3
from contextlib import closing

import pytest
from pydantic import ValidationError

from stelae_lib.omo_jobs import audit
from stelae_lib.omo_jobs.mailbox import Refusal


@pytest.fixture
def db():
    with closing(sqlite3.connect(":memory:")) as conn, conn:
        yield conn


@pytest.fixture
def declaration():
    return audit.Declaration(
        workspace="/private/workspace",
        request_id="audit-job-01",
        audit_id="stable-audit-01",
        kind="security",
    )


def test_declaration_progress_and_receipt_are_durable(db, declaration):
    assert audit.report(db, declaration)
    assert not audit.report(db, declaration)
    assert audit.snapshot(db, declaration.request_id) == {
        "request_id": declaration.request_id,
        "audits": [{
            "audit_id": "stable-audit-01",
            "kind": "security",
            "progress": [],
        }],
    }

    audit.report(db, audit.ProgressReport(
        workspace=declaration.workspace, request_id=declaration.request_id,
        audit_id=declaration.audit_id, sequence=1, phase="queued",
    ))
    audit.report(db, audit.ProgressReport(
        workspace=declaration.workspace, request_id=declaration.request_id,
        audit_id=declaration.audit_id, sequence=3, phase="reviewing",
    ))
    final_report = audit.FinalizationReport(
        workspace=declaration.workspace, request_id=declaration.request_id,
        audit_id=declaration.audit_id, outcome="passed",
    )
    receipt = audit.report(db, final_report)
    assert receipt == {"audit_id": "stable-audit-01", "outcome": "passed", "final_sequence": 3}
    assert audit.report(db, final_report) == receipt
    assert audit.snapshot(db, declaration.request_id) == {
        "request_id": declaration.request_id,
        "audits": [{
            "audit_id": "stable-audit-01",
            "kind": "security",
            "progress": [
                {"sequence": 1, "phase": "queued"},
                {"sequence": 3, "phase": "reviewing"},
            ],
            "receipt": receipt,
        }],
    }


def test_snapshot_is_read_only_and_missing_audit_does_not_create_schema(db, declaration):
    assert audit.snapshot(db, declaration.request_id) == {"request_id": declaration.request_id, "audits": []}
    assert db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == []
    audit.report(db, declaration)
    before = db.total_changes
    audit.snapshot(db, declaration.request_id)
    assert db.total_changes == before


def test_declaration_id_is_bound_to_exact_ticket_and_kind(db, declaration):
    audit.report(db, declaration)
    with pytest.raises(Refusal, match="audit_declaration_conflict"):
        audit.report(db, declaration.model_copy(update={"kind": "privacy"}))
    with pytest.raises(Refusal, match="audit_declaration_conflict"):
        audit.report(db, declaration.model_copy(update={"workspace": "/other/workspace"}))
    with pytest.raises(Refusal, match="audit_not_found"):
        audit.report(db, audit.ProgressReport(
            workspace="/other/workspace", request_id=declaration.request_id,
            audit_id=declaration.audit_id, sequence=1, phase="queued",
        ))


def test_progress_is_monotonic_and_final_receipt_is_immutable(db, declaration):
    audit.report(db, declaration)
    progress = audit.ProgressReport(
        workspace=declaration.workspace, request_id=declaration.request_id,
        audit_id=declaration.audit_id, sequence=4, phase="running",
    )
    audit.report(db, progress)
    with pytest.raises(Refusal, match="audit_sequence_conflict"):
        audit.report(db, progress.model_copy(update={"phase": "reviewing"}))
    with pytest.raises(Refusal, match="audit_sequence_conflict"):
        audit.report(db, progress.model_copy(update={"sequence": 3, "phase": "reviewing"}))

    audit.report(db, audit.FinalizationReport(
        workspace=declaration.workspace, request_id=declaration.request_id,
        audit_id=declaration.audit_id, outcome="blocked",
    ))
    with pytest.raises(Refusal, match="audit_receipt_immutable"):
        audit.report(db, audit.FinalizationReport(
            workspace=declaration.workspace, request_id=declaration.request_id,
            audit_id=declaration.audit_id, outcome="passed",
        ))
    with pytest.raises(Refusal, match="audit_already_finalized"):
        audit.report(db, progress.model_copy(update={"sequence": 5, "phase": "reviewing"}))
    assert audit.snapshot(db, declaration.request_id)["audits"][0]["receipt"] == {
        "audit_id": declaration.audit_id,
        "outcome": "blocked",
        "final_sequence": 4,
    }


@pytest.mark.parametrize("kwargs", [
    {"audit_id": "short", "kind": "security"},
    {"audit_id": "stable-audit-01", "kind": "sensitive details"},
    {"audit_id": "stable-audit-01", "kind": "security", "paths": ["/tmp/result"]},
])
def test_declaration_rejects_invalid_or_extra_fields(kwargs):
    with pytest.raises(ValidationError):
        audit.Declaration.model_validate({
            "workspace": "/private/workspace",
            "request_id": "audit-job-01",
            **kwargs,
        })


@pytest.mark.parametrize("sequence", [0, -1, True, audit.MAX_SEQUENCE + 1])
def test_progress_rejects_invalid_sequence(db, declaration, sequence):
    with pytest.raises(ValidationError):
        audit.ProgressReport(
            workspace=declaration.workspace, request_id=declaration.request_id,
            audit_id=declaration.audit_id, sequence=sequence, phase="queued",
        )


def test_lifecycle_values_are_bounded(db, declaration):
    with pytest.raises(ValidationError):
        audit.ProgressReport(
            workspace=declaration.workspace, request_id=declaration.request_id,
            audit_id=declaration.audit_id, sequence=1, phase="contains sensitive text",
        )
    with pytest.raises(ValidationError):
        audit.FinalizationReport(
            workspace=declaration.workspace, request_id=declaration.request_id,
            audit_id=declaration.audit_id, outcome="findings: private",
        )


def test_progress_cap_preserves_history_and_allows_final_receipt(db, declaration):
    audit.report(db, declaration)
    exact = {
        "workspace": declaration.workspace, "request_id": declaration.request_id,
        "audit_id": declaration.audit_id,
    }
    for sequence in range(1, audit.MAX_PROGRESS_PER_AUDIT + 1):
        audit.report(db, audit.ProgressReport(**exact, sequence=sequence, phase="running"))
    with pytest.raises(Refusal, match="audit_progress_limit"):
        audit.report(db, audit.ProgressReport(**exact, sequence=sequence + 1, phase="reviewing"))
    receipt = audit.report(db, audit.FinalizationReport(**exact, outcome="passed"))
    assert receipt["final_sequence"] == audit.MAX_PROGRESS_PER_AUDIT
    assert [item["sequence"] for item in audit.snapshot(db, declaration.request_id)["audits"][0]["progress"]] == list(
        range(1, audit.MAX_PROGRESS_PER_AUDIT + 1)
    )
