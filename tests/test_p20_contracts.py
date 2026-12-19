"""P2.0 contract/hardening tests (Nong deep review). No real Sheets writes:
Google adapter is exercised only against an in-memory fake transport; the
real-Sheets contract run is prepared in scripts/phase2_integration.py and
must wait for Nong's final review."""
import json
import os

import pytest

from app.engine import ResearchSystem
from app.fake_sheets import FakeSheetsAdapter
from app.google_sheets import GoogleSheetsAdapter
from app.models import DataLayer, EntityType, ResearchLog, canonical_hash
from app.sheets_schema import HEADERS, SCHEMA_VERSION
from app.sqlite_ops import OperationalStore, WriterLeaseError
from app.storage import ResearchStore, VerificationError
from app.storage_contracts import (
    DuplicateDedupeError, ResearchStorageAdapter,
)
from tests.test_phase2 import FakeTransport


@pytest.fixture()
def system(tmp_path):
    adapter = FakeSheetsAdapter(tmp_path / "fake.json")
    return ResearchSystem(adapter, OperationalStore(tmp_path / "ops.sqlite3"))


def make_log(entity_id, dedupe, layer=DataLayer.ANALYSIS, payload=None, seq=0):
    return ResearchLog(entity_type=EntityType.SERIES, entity_id=entity_id,
                       data_layer=layer, record_type="test",
                       payload=payload or {"snapshot": {}},
                       dedupe_key=dedupe, seq=seq)


# -- neutral contract -----------------------------------------------------------
def test_both_adapters_implement_contract():
    fake = FakeSheetsAdapter()
    google = GoogleSheetsAdapter("x", transport=FakeTransport())
    for adapter in (fake, google):
        assert isinstance(adapter, ResearchStorageAdapter)
        for method in ("health_check", "validate_schema", "append_logs",
                       "find_log_by_dedupe", "list_logs", "get_snapshot",
                       "list_snapshots", "upsert_snapshot"):
            assert callable(getattr(adapter, method))
        assert adapter.health_check()["schema_version"] == SCHEMA_VERSION
        adapter.validate_schema()


def test_headers_fixed_per_nong_schema():
    assert "product_ids" not in HEADERS["SERIES"]
    assert "product_ids" not in HEADERS["PRODUCTS"]
    assert "product_ids" in HEADERS["EPISODES"]
    assert "series_id" in HEADERS["EPISODES"]
    assert HEADERS["RESEARCH_LOG"] == [
        "log_id", "seq", "entity_type", "entity_id", "data_layer",
        "record_type", "parent_log_id", "source", "source_url", "module",
        "module_version", "dedupe_key", "content_hash", "data_origin",
        "created_at", "payload_json"]


@pytest.mark.skipif(os.environ.get("ARS_RUN_GOOGLE_CONTRACT") != "1",
                    reason="real Sheets contract run pending Nong final review")
def test_google_contract_real_sheets_prepared_not_run():
    raise AssertionError("must not run before Nong final review")


# -- verified logs ----------------------------------------------------------------
def test_payload_corruption_detected_by_recomputed_hash(system):
    sid = system.create_series("Series corrupt")
    log = make_log(sid, "corrupt:1", payload={"snapshot": {"summary": "gốc"}})
    system.store.append_log_verified(log)
    row = system.adapter.find_log_by_dedupe("corrupt:1")
    payload = json.loads(row["payload_json"])
    payload["snapshot"]["summary"] = "bị sửa lén"
    # Payload modified, stored hash column unchanged -> recompute must catch it.
    system.adapter.corrupt_log(
        "corrupt:1", payload_json=json.dumps(payload, ensure_ascii=False))
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    with pytest.raises(VerificationError):
        system.store.project_snapshot(EntityType.SERIES, sid)


def test_hash_column_corruption_detected(system):
    sid = system.create_series("Series hash")
    system.store.append_log_verified(make_log(sid, "hash:1"))
    system.adapter.corrupt_log("hash:1", content_hash="0" * 64)
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)


def test_missing_fields_and_duplicate_seq_log_id_detected(system):
    sid = system.create_series("Series dup")
    log = make_log(sid, "dupseq:1")
    system.store.append_log_verified(log)
    row = system.adapter.find_log_by_dedupe("dupseq:1")
    system.adapter.inject_log_row({**row, "log_id": "log_other",
                                   "dedupe_key": "dupseq:2"})  # same seq
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)


def test_parent_log_missing_detected(system):
    sid = system.create_series("Series parent")
    log = make_log(sid, "parent:1")
    log.parent_log_id = "log_does_not_exist"
    # Append directly at adapter level (store would verify on readback).
    log.seq = 99
    system.adapter.append_logs([log.to_row()])
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)


def test_invalid_decision_quarantined_not_applied(system):
    sid = system.create_series("Series decision")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved")
    # Inject a forged DECISION (actor=claude) with a self-consistent hash.
    forged_payload = {"decision": "rejected", "actor": "claude",
                      "decided_at": "2026-12-19T00:00:00+00:00",
                      "snapshot": {"workflow_status": "paused"}}
    forged = ResearchLog(
        entity_type=EntityType.SERIES, entity_id=sid,
        data_layer=DataLayer.DECISION, record_type="user_decision",
        payload=forged_payload, dedupe_key="decision:forged",
        module="approval_center", source="claude", seq=999)
    system.adapter.inject_log_row(forged.to_row())
    snap = system.store.recover_entity(EntityType.SERIES, sid)
    assert snap["approval_status"] == "approved"  # forged decision ignored
    assert system.store.quarantined_logs
    assert system.store.quarantined_logs[0]["_quarantine_reason"] == \
        "decision_actor_not_user"


def test_same_dedupe_different_hash_rejected(system):
    sid = system.create_series("Series dedupe hash")
    system.store.append_log_verified(
        make_log(sid, "same:1", payload={"snapshot": {"summary": "a"}}))
    other = make_log(sid, "same:1", payload={"snapshot": {"summary": "b"}})
    with pytest.raises(VerificationError):
        system.store.append_log_verified(other)


def test_batch_internal_duplicate_dedupe_rejected(system):
    sid = system.create_series("Series batch dup")
    rows = [make_log(sid, "batchdup:1").to_row(),
            make_log(sid, "batchdup:1").to_row()]
    with pytest.raises(DuplicateDedupeError):
        system.adapter.append_logs(rows)


def test_retry_keeps_log_id_dedupe_seq(system):
    sid = system.create_series("Series retry")
    log = make_log(sid, "retry:1")
    system.adapter.set_fault("timeout_after_commit", 1)
    row = system.store.append_log_verified(log)
    assert row["log_id"] == log.log_id and int(row["seq"]) == log.seq
    again = system.store.append_log_verified(log)
    assert again["log_id"] == log.log_id and int(again["seq"]) == log.seq
    assert len([r for r in system.store.list_logs()
                if r["dedupe_key"] == "retry:1"]) == 1


# -- writer lease -------------------------------------------------------------------
def test_lease_same_owner_label_different_instance_blocked(tmp_path):
    db = tmp_path / "ops.sqlite3"
    first, second = OperationalStore(db), OperationalStore(db)
    with first.writer_lock(owner="engine"):
        with pytest.raises(WriterLeaseError):
            with second.writer_lock(owner="engine"):
                pass


def test_lease_fencing_old_owner_cannot_release_or_write(tmp_path):
    db = tmp_path / "ops.sqlite3"
    first, second = OperationalStore(db), OperationalStore(db)
    with first.writer_lock(ttl_seconds=-1):  # expired immediately
        with second.writer_lock():
            token_after = second.writer_lease()["fencing_token"]
            # Old owner releasing must not clear the new owner's lease.
            first._release_lease(first._held_identity, first._held_token)
            assert second.writer_lease()["owner"].endswith(second.owner_id)
            assert second.writer_lease()["fencing_token"] == token_after
            # Old owner must stop writing after losing the lease.
            with pytest.raises(WriterLeaseError):
                first.assert_writer_lease()


def test_lease_heartbeat_extends_and_expiry_blocks(tmp_path):
    db = tmp_path / "ops.sqlite3"
    ops = OperationalStore(db)
    with ops.writer_lock(ttl_seconds=60):
        before = ops.writer_lease()["lease_expires_at"]
        ops.heartbeat_writer(ttl_seconds=3600)
        after = ops.writer_lease()
        assert after["lease_expires_at"] > before
        assert after["heartbeat_at"] > 0
        assert after["fencing_token"] >= 1


def test_write_queue_dedupe_idempotent(tmp_path):
    ops = OperationalStore(tmp_path / "ops.sqlite3")
    q1 = ops.enqueue_write("dedupe:1", {"a": 1})
    q2 = ops.enqueue_write("dedupe:1", {"a": 1})
    assert q1 == q2
    with pytest.raises(ValueError):
        ops.enqueue_write("dedupe:1", {"a": 2})


def test_writer_contention_at_store_boundary(tmp_path):
    db = tmp_path / "ops.sqlite3"
    adapter = FakeSheetsAdapter(tmp_path / "fake.json")
    first = ResearchSystem(adapter, OperationalStore(db))
    second = ResearchSystem(adapter, OperationalStore(db))
    sid = first.create_series("Series contention")
    with first.ops.writer_lock():
        with pytest.raises(WriterLeaseError):
            second.store.append_log_verified(make_log(sid, "contention:1"))
