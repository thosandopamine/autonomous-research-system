"""Nong P2.0 final-review P0/P1 regression tests.

No real Google Sheets writes: Google adapter runs only against the
in-memory FakeTransport. Real Sheets integration remains gated.
"""
import json
import math

import pytest

from app.engine import ResearchSystem
from app.fake_sheets import FakeSheetsAdapter
from app.google_sheets import (
    _WRITE_IDENTITY_REGISTRY, GoogleSheetsAdapter, _WriteIdentity,
    ensure_test_spreadsheet,
)
from app.models import DataLayer, EntityType, ResearchLog
from app.sheets_schema import (
    HEADERS, TEST_SPREADSHEET_TITLE, SchemaValueError, deserialize_value,
    dict_to_row, normalize_snapshot, row_to_dict, serialize_value,
    snapshot_defaults,
)
from app.sqlite_ops import OperationalStore, WriterLeaseError
from app.storage import ResearchStore, VerificationError
from app.storage_contracts import (
    TRANSPORT_TIMEOUT_SECONDS, WRITER_LEASE_SAFETY_MARGIN_SECONDS,
    WRITER_LEASE_TTL_SECONDS, DuplicateDedupeError,
)
from tests.test_phase2 import FakeTransport


@pytest.fixture()
def system(tmp_path):
    adapter = FakeSheetsAdapter(tmp_path / "fake.json")
    return ResearchSystem(adapter, OperationalStore(tmp_path / "ops.sqlite3"))


def make_log(entity_type, entity_id, dedupe, layer=DataLayer.ANALYSIS,
             payload=None, seq=0, parent=""):
    return ResearchLog(entity_type=entity_type, entity_id=entity_id,
                       data_layer=layer, record_type="test",
                       payload=payload or {"snapshot": {}},
                       dedupe_key=dedupe, seq=seq, parent_log_id=parent)


# -- P0.1 batch seq allocation --------------------------------------------------
def test_p01_batch_three_logs_same_entity_consecutive_seq(system):
    sid = system.create_series("Batch seq")
    base = max(int(r["seq"]) for r in system.store.list_logs(
        EntityType.SERIES, sid))
    logs = [make_log(EntityType.SERIES, sid, f"batch:{i}") for i in range(3)]
    rows = system.store.append_logs_verified(logs)
    assert [int(r["seq"]) for r in rows] == [base + 1, base + 2, base + 3]
    assert [log.seq for log in logs] == [base + 1, base + 2, base + 3]
    seqs = [int(r["seq"]) for r in system.store.list_verified_logs(
        EntityType.SERIES, sid)]
    assert len(seqs) == len(set(seqs))


def test_p01_retry_after_timeout_keeps_log_id_dedupe_and_seq(system):
    sid = system.create_series("Batch retry")
    logs = [make_log(EntityType.SERIES, sid, f"retry-batch:{i}")
            for i in range(3)]
    system.adapter.set_fault("timeout_after_commit", 1)
    rows = system.store.append_logs_verified(logs)
    identity = [(log.log_id, log.dedupe_key, log.seq) for log in logs]
    again = system.store.append_logs_verified(logs)  # idempotent retry
    assert [(log.log_id, log.dedupe_key, log.seq) for log in logs] == identity
    assert [(r["log_id"], r["dedupe_key"], int(r["seq"])) for r in again] == \
        [(r["log_id"], r["dedupe_key"], int(r["seq"])) for r in rows]
    for log in logs:
        assert len([r for r in system.store.list_logs()
                    if r["dedupe_key"] == log.dedupe_key]) == 1


def test_p01_batch_duplicate_preset_seq_rejected_before_write(system):
    sid = system.create_series("Batch preset dup")
    logs = [make_log(EntityType.SERIES, sid, "preset:1", seq=50),
            make_log(EntityType.SERIES, sid, "preset:2", seq=50)]
    with pytest.raises(VerificationError):
        system.store.append_logs_verified(logs)
    assert not [r for r in system.store.list_logs()
                if r["dedupe_key"].startswith("preset:")]


# -- P0.2 snapshot hash verification ---------------------------------------------
def test_p02_projection_exact_field_set_product_ids_episode_only(system):
    sid = system.create_series("Exact fields")
    series = system.store.project_snapshot(EntityType.SERIES, sid)
    assert set(series) == set(HEADERS["SERIES"])
    assert "product_ids" not in series
    eid = system.create_episode(sid, "Episode exact")
    episode = system.store.project_snapshot(EntityType.EPISODE, eid)
    assert set(episode) == set(HEADERS["EPISODES"])
    assert episode["product_ids"] == []
    pid = system.create_product("Product exact")
    product = system.store.project_snapshot(EntityType.PRODUCT, pid)
    assert set(product) == set(HEADERS["PRODUCTS"])
    assert "product_ids" not in product


def test_p02_mutated_snapshot_cell_with_old_hash_detected_and_rebuilt(system):
    sid = system.create_series("Hash rebuild")
    system.run_series(sid)
    before = system.store.get_snapshot(EntityType.SERIES, sid)
    # Mutate a data cell, keep the old snapshot_hash untouched.
    stored = system.adapter.tables["SERIES"][0]
    assert stored["snapshot_hash"] == before["snapshot_hash"]
    stored["summary"] = "MUTATED-CELL"
    stored["approval_status"] = "approved"
    assert stored["snapshot_hash"] == before["snapshot_hash"]
    # Restart/recover: integrity check recomputes hash from actual fields.
    restarted = ResearchSystem(
        FakeSheetsAdapter(system.adapter.state_path),
        OperationalStore(system.ops.db_path))
    healed = restarted.store.recover_entity(EntityType.SERIES, sid)
    assert healed["summary"] == before["summary"]
    assert healed["approval_status"] == "pending"  # never from corrupt snapshot
    assert healed["snapshot_hash"] == before["snapshot_hash"]


def test_p02_google_corrupt_typed_snapshot_cell_rebuilt_from_logs(tmp_path):
    transport = FakeTransport()
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    system = ResearchSystem(adapter, OperationalStore(tmp_path / "ops.sqlite3"))
    sid = system.create_series("Google corrupt cell")
    system.run_series(sid)
    score_col = HEADERS["SERIES"].index("score")
    transport.tabs["SERIES"][1][score_col] = "not-a-number"  # hash retained
    adapter.refresh()
    healed = system.store.recover_entity(EntityType.SERIES, sid)
    assert isinstance(healed["score"], (int, float))
    adapter.refresh()
    assert system.store.get_snapshot(EntityType.SERIES, sid)["score"] == \
        healed["score"]


# -- P0.3 global uniqueness / verified parents ------------------------------------
def test_p03_duplicate_log_id_across_entities_detected(system):
    sid = system.create_series("Dup log id A")
    pid = system.create_product("Dup log id B")
    first = make_log(EntityType.SERIES, sid, "global:logid:1", seq=90)
    second = make_log(EntityType.PRODUCT, pid, "global:logid:2", seq=90)
    second.log_id = first.log_id
    system.adapter.inject_log_row(first.to_row())
    system.adapter.inject_log_row(second.to_row())
    with pytest.raises(VerificationError, match="duplicate_log_id"):
        system.store.list_verified_logs(EntityType.SERIES, sid)


def test_p03_duplicate_dedupe_across_entities_detected(system):
    sid = system.create_series("Dup dedupe A")
    pid = system.create_product("Dup dedupe B")
    system.adapter.inject_log_row(
        make_log(EntityType.SERIES, sid, "global:dedupe", seq=90).to_row())
    system.adapter.inject_log_row(
        make_log(EntityType.PRODUCT, pid, "global:dedupe", seq=90).to_row())
    with pytest.raises(VerificationError, match="duplicate_dedupe_key"):
        system.store.list_verified_logs(EntityType.PRODUCT, pid)


def test_p03_child_of_quarantined_decision_parent_invalid(system):
    sid = system.create_series("Quarantined parent")
    system.run_series(sid)
    forged = ResearchLog(
        entity_type=EntityType.SERIES, entity_id=sid,
        data_layer=DataLayer.DECISION, record_type="user_decision",
        payload={"decision": "approved", "actor": "claude",
                 "decided_at": "2026-12-19T00:00:00+00:00",
                 "snapshot": {}},
        dedupe_key="decision:forged-parent", module="approval_center",
        source="claude", seq=900)
    child = make_log(EntityType.SERIES, sid, "child:of-forged", seq=901,
                     parent=forged.log_id)
    system.adapter.inject_log_row(forged.to_row())
    system.adapter.inject_log_row(child.to_row())
    with pytest.raises(VerificationError, match="parent_log_not_verified"):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    assert system.store.quarantined_logs[0]["dedupe_key"] == \
        "decision:forged-parent"


# -- P0.4 Google adapter internal-batch duplicate ---------------------------------
class CountingTransport(FakeTransport):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.write_calls = 0

    def append_values(self, *args, **kwargs):
        self.write_calls += 1
        return super().append_values(*args, **kwargs)

    def update_values(self, *args, **kwargs):
        self.write_calls += 1
        return super().update_values(*args, **kwargs)

    def batch_update(self, *args, **kwargs):
        self.write_calls += 1
        return super().batch_update(*args, **kwargs)

    def create_spreadsheet(self, *args, **kwargs):
        self.write_calls += 1
        return super().create_spreadsheet(*args, **kwargs)


def test_p04_google_internal_batch_duplicate_rejected_before_transport_write():
    transport = CountingTransport()
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    row = make_log(EntityType.SERIES, "ser_1", "dup:inside", seq=1).to_row()
    with pytest.raises(DuplicateDedupeError):
        adapter.append_logs([row, dict(row)])
    assert transport.write_calls == 0
    assert len(transport.tabs["RESEARCH_LOG"]) == 1  # header only


# -- P1.1 test spreadsheet v2 identity ---------------------------------------------
def test_p11_v2_identity_never_reuses_v1_config(tmp_path):
    config = tmp_path / "phase2_test_spreadsheet_v2.json"
    config.write_text(json.dumps({
        "spreadsheet_id": "v1-old-id",
        "title": "ARS_PHASE2_INTEGRATION_TEST",
        "url": "https://example.test/v1"}), encoding="utf-8")
    transport = CountingTransport(title="placeholder")
    info = ensure_test_spreadsheet(transport, config)
    assert TEST_SPREADSHEET_TITLE == "ARS_PHASE2_INTEGRATION_TEST_V2"
    assert info["title"] == TEST_SPREADSHEET_TITLE
    assert info["created"] is True
    assert info["identity_source"] == "created_new_v2"
    assert info["spreadsheet_id"] != "v1-old-id"
    saved = json.loads(config.read_text(encoding="utf-8"))
    assert saved["spreadsheet_id"] == info["spreadsheet_id"]  # new ID recorded
    assert saved["title"] == TEST_SPREADSHEET_TITLE
    with pytest.raises(ValueError, match="never be reused"):
        ensure_test_spreadsheet(
            CountingTransport(), config,
            title="ARS_PHASE2_INTEGRATION_TEST")


def test_p11_allow_master_default_false_and_v1_title_refused():
    adapter = GoogleSheetsAdapter(
        "test-id", transport=FakeTransport(title="ARS_PHASE2_INTEGRATION_TEST"))
    assert adapter.allow_master is False
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    with pytest.raises(Exception, match="refusing to write"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})


# -- P1.2 writer lease vs transport timeout -----------------------------------------
def test_p12_lease_ttl_significantly_greater_than_transport_timeout():
    assert WRITER_LEASE_TTL_SECONDS >= 5 * TRANSPORT_TIMEOUT_SECONDS
    assert WRITER_LEASE_SAFETY_MARGIN_SECONDS >= 240


def test_p12_expired_writer_a_cannot_write_after_b_takeover(tmp_path):
    db = tmp_path / "ops.sqlite3"
    adapter = FakeSheetsAdapter(tmp_path / "fake.json")
    writer_a = ResearchSystem(adapter, OperationalStore(db))
    writer_b = ResearchSystem(adapter, OperationalStore(db))
    sid = writer_a.create_series("Lease takeover")
    # Writer A's transport call outlives its (simulated expired) lease;
    # writer B takes over with a new fencing token.
    with writer_a.ops.writer_lock(ttl_seconds=-1):
        with writer_b.ops.writer_lock():
            writer_b.store.append_log_verified(
                make_log(EntityType.SERIES, sid, "lease:b"))
            rows_before = len(adapter.tables["RESEARCH_LOG"])
            with pytest.raises(WriterLeaseError):
                writer_a.store.append_log_verified(
                    make_log(EntityType.SERIES, sid, "lease:a-late"))
            assert len(adapter.tables["RESEARCH_LOG"]) == rows_before
            assert adapter.find_log_by_dedupe("lease:a-late") is None


# -- P1.3 schema round-trip strictness ------------------------------------------------
def _realistic_snapshot(tab):
    snap = snapshot_defaults(tab)
    snap.update({
        "id": "ent_1", "entity_type": tab.lower().rstrip("s"),
        "title": "Tết cổ truyền", "summary": "Tóm tắt",
        "research_status": "analyzed", "workflow_status": "waiting_approval",
        "approval_status": "pending", "score": 82.5,
        "recommendation": "proceed_to_review", "data_quality": "sufficient",
        "evidence_count": 3, "version": 7,
        "last_applied_log_id": "log_7", "snapshot_hash": "abc123",
    })
    if tab == "EPISODES":
        snap.update({
            "series_id": "ser_1", "product_ids": ["pro_1", "pro_2"],
            "editorial_summary": "Văn hóa", "editorial_score": 75,
            "editorial_evidence_log_ids": ["log_1"],
            "commercial_summary": "Affiliate", "commercial_score": 51.5,
            "commercial_evidence_log_ids": [],
            "integration_position": "Giữa", "integration_method": "Tự nhiên",
            "affiliate_opportunity": "Có",
        })
    return snap


@pytest.mark.parametrize("tab", ["SERIES", "EPISODES", "PRODUCTS"])
def test_p13_round_trip_all_entities_realistic_values(tab):
    snap = _realistic_snapshot(tab)
    back = row_to_dict(tab, dict_to_row(tab, snap))
    assert back == normalize_snapshot(tab, snap)
    assert set(back) == set(HEADERS[tab])


def test_p13_valid_empty_cells_decode_to_defaults():
    assert deserialize_value("product_ids", "") == []
    assert deserialize_value("version", "") == 0
    assert deserialize_value("score", "") is None
    assert deserialize_value("title", "") == ""
    assert serialize_value(None, "score") == ""
    assert serialize_value([], "product_ids") == "[]"


@pytest.mark.parametrize("header,value", [
    ("product_ids", "not-json"),
    ("product_ids", '{"a": 1}'),          # JSON but not a list
    ("product_ids", '["ok", 2]'),          # list but not list[str]
    ("editorial_evidence_log_ids", "123"),
    ("version", "abc"),
    ("version", "1.5"),                    # non-integral int
    ("evidence_count", True),
    ("score", "abc"),
    ("commercial_score", []),
    ("payload_json", "not-json"),
    ("payload_json", '["not", "object"]'),
])
def test_p13_corrupt_cells_raise_instead_of_silent_default(header, value):
    with pytest.raises(SchemaValueError):
        deserialize_value(header, value)


@pytest.mark.parametrize("header,value", [
    ("product_ids", "pro_1"),
    ("version", "7"),
    ("version", 1.5),
    ("score", "82"),
    ("title", 123),
    ("payload_json", "not-json"),
])
def test_p13_serialize_rejects_wrong_internal_types(header, value):
    with pytest.raises(SchemaValueError):
        serialize_value(value, header)


def test_p13_google_readback_corrupt_cell_is_verification_error(tmp_path):
    transport = FakeTransport()
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    store = ResearchStore(adapter, ops=OperationalStore(tmp_path / "ops.sqlite3"))
    adapter.upsert_snapshot("EPISODES", _realistic_snapshot("EPISODES"))
    col = HEADERS["EPISODES"].index("product_ids")
    transport.tabs["EPISODES"][1][col] = "corrupt-json"
    adapter.refresh()
    with pytest.raises(VerificationError, match="schema decode"):
        store.get_snapshot(EntityType.EPISODE, "ent_1")


# -- Nong BLOCKED re-review: duplicate identity groups (P0.3) -------------------
def test_p03_duplicate_log_id_group_all_invalid_child_not_verified(system):
    sid = system.create_series("Dup log id group A")
    pid = system.create_product("Dup log id group B")
    first = make_log(EntityType.SERIES, sid, "group:logid:1", seq=90)
    second = make_log(EntityType.PRODUCT, pid, "group:logid:2", seq=90)
    second.log_id = first.log_id
    child = make_log(EntityType.SERIES, sid, "group:logid:child", seq=91,
                     parent=first.log_id)
    for log in (first, second, child):
        system.adapter.inject_log_row(log.to_row())
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    quarantined = {q["dedupe_key"]: q["_quarantine_reason"]
                   for q in system.store.quarantined_logs}
    # BOTH parent candidates are quarantined; the first row is not kept
    # as a canonical verified parent.
    assert quarantined["group:logid:1"] == "duplicate_log_id"
    assert quarantined["group:logid:2"] == "duplicate_log_id"
    # Projection must not silently use the first duplicate either.
    with pytest.raises(VerificationError):
        system.store.project_snapshot(EntityType.SERIES, sid)


def test_p03_duplicate_decision_log_id_both_quarantined_none_applied(system):
    sid = system.create_series("Dup decision id")
    system.run_series(sid)
    decisions = []
    for i in range(2):
        log = ResearchLog(
            entity_type=EntityType.SERIES, entity_id=sid,
            data_layer=DataLayer.DECISION, record_type="user_decision",
            payload={"decision": "approved", "actor": "user",
                     "decided_at": "2026-12-19T00:00:00+00:00",
                     "snapshot": {}},
            dedupe_key=f"decision:dup-id:{i}", module="approval_center",
            source="user", seq=900 + i)
        decisions.append(log)
    decisions[1].log_id = decisions[0].log_id
    for log in decisions:
        system.adapter.inject_log_row(log.to_row())
    healed = system.store.recover_entity(EntityType.SERIES, sid)
    # Neither duplicated DECISION is canonical: approval stays pending.
    assert healed["approval_status"] == "pending"
    reasons = {q["dedupe_key"]: q["_quarantine_reason"]
               for q in system.store.quarantined_logs}
    assert reasons["decision:dup-id:0"] == "duplicate_log_id"
    assert reasons["decision:dup-id:1"] == "duplicate_log_id"


def test_p03_duplicate_dedupe_group_all_invalid_child_not_verified(system):
    sid = system.create_series("Dup dedupe group A")
    pid = system.create_product("Dup dedupe group B")
    first = make_log(EntityType.SERIES, sid, "group:dedupe", seq=90)
    second = make_log(EntityType.PRODUCT, pid, "group:dedupe", seq=90)
    child = make_log(EntityType.SERIES, sid, "group:dedupe:child", seq=91,
                     parent=first.log_id)
    for log in (first, second, child):
        system.adapter.inject_log_row(log.to_row())
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    dupes = [q for q in system.store.quarantined_logs
             if q["dedupe_key"] == "group:dedupe"]
    assert len(dupes) == 2
    assert all(q["_quarantine_reason"] == "duplicate_dedupe_key"
               for q in dupes)
    # Retry/adoption must not pick the first duplicate row as canonical.
    with pytest.raises(VerificationError, match="duplicate_dedupe_key"):
        system.store.append_log_verified(
            make_log(EntityType.SERIES, sid, "group:dedupe"))


# -- Nong BLOCKED re-review: mixed auto/preset seq (P0.1) -----------------------
def test_p01_mixed_auto_preset_auto_no_duplicate_defined_order(system):
    sid = system.create_series("Mixed seq collision")
    system.store.append_logs_verified(
        [make_log(EntityType.SERIES, sid, f"mixed:base:{i}")
         for i in range(3)])  # existing seq now 1..4
    logs = [make_log(EntityType.SERIES, sid, "mixed:a"),          # auto
            make_log(EntityType.SERIES, sid, "mixed:b", seq=5),   # preset
            make_log(EntityType.SERIES, sid, "mixed:c")]          # auto
    rows = system.store.append_logs_verified(logs)
    # Preset 5 is reserved: first auto skips it, later auto continues
    # after the preset jump. No duplicates, defined allocation order.
    assert [int(r["seq"]) for r in rows] == [6, 5, 7]
    seqs = [int(r["seq"]) for r in system.store.list_verified_logs(
        EntityType.SERIES, sid)]
    assert len(seqs) == len(set(seqs))
    assert seqs == sorted(seqs)


def test_p01_mixed_auto_preset_far_ahead_then_auto_continues_after(system):
    sid = system.create_series("Mixed seq far preset")
    logs = [make_log(EntityType.SERIES, sid, "far:a"),
            make_log(EntityType.SERIES, sid, "far:b", seq=20),
            make_log(EntityType.SERIES, sid, "far:c")]
    rows = system.store.append_logs_verified(logs)
    assert [int(r["seq"]) for r in rows] == [2, 20, 21]


@pytest.mark.parametrize("bad_seq", [True, -1, 1.5, "5"])
def test_p01_preset_seq_wrong_type_rejected_before_write(system, bad_seq):
    sid = system.create_series("Bad preset seq")
    log = make_log(EntityType.SERIES, sid, "badseq:1")
    log.seq = bad_seq
    with pytest.raises(VerificationError):
        system.store.append_log_verified(log)
    assert system.adapter.find_log_by_dedupe("badseq:1") is None


# -- Nong BLOCKED re-review: strict schema edge cases (P1.3) --------------------
@pytest.mark.parametrize("header,value", [
    ("score", math.nan), ("score", math.inf), ("score", -math.inf),
    ("score", "NaN"), ("score", "Infinity"), ("score", "-Infinity"),
    ("score", "1e999"), ("editorial_score", True),
    ("commercial_score", False), ("version", math.inf),
    ("version", "Infinity"), ("version", "1e999"),
    ("evidence_count", math.nan), ("seq", True),
    ("product_ids", '{"pro_1": true}'),       # JSON dict, not list
    ("product_ids", '"pro_1"'),               # JSON string, not list
    ("product_ids", {"pro_1": True}),         # dict structure
    ("product_ids", "pro_1"),                 # bare string structure
    ("editorial_evidence_log_ids", "log_1"),  # string, not list
    ("commercial_evidence_log_ids", [1, 2]),  # list, wrong item type
    ("commercial_evidence_log_ids", [True]),
    ("payload_json", '["list", "payload"]'),  # valid JSON, wrong structure
    ("payload_json", '"just-a-string"'),
    ("payload_json", '{"score": NaN}'),
    ("payload_json", '{"score": Infinity}'),
    ("payload_json", '{"score": 1e999}'),     # overflow float -> inf
    ("payload_json", '{"nested": {"x": -Infinity}}'),
    ("title", math.nan), ("title", True), ("title", ["x"]),
])
def test_p13_nonfinite_bool_and_wrong_structure_cells_raise(header, value):
    with pytest.raises(SchemaValueError):
        deserialize_value(header, value)


@pytest.mark.parametrize("header,value", [
    ("score", math.nan), ("score", math.inf), ("score", True),
    ("editorial_score", -math.inf), ("version", True),
    ("evidence_count", 1.5), ("product_ids", {"pro_1": True}),
    ("product_ids", "pro_1"), ("editorial_evidence_log_ids", "log_1"),
    ("commercial_evidence_log_ids", [1]),
    ("payload_json", '["list"]'), ("payload_json", '{"x": NaN}'),
    ("payload_json", '{"x": 1e999}'),
    (None, math.nan), (None, {"x": math.inf}), (None, [math.nan]),
])
def test_p13_serialize_nonfinite_bool_and_wrong_structure_raise(header, value):
    with pytest.raises(SchemaValueError):
        serialize_value(value, header)


def test_p13_normalize_snapshot_wrong_structure_raises():
    row = _realistic_snapshot("EPISODES")
    for field_name, bad in [("product_ids", {"pro_1": True}),
                            ("product_ids", '"pro_1"'),
                            ("editorial_evidence_log_ids", "log_1"),
                            ("score", True), ("score", math.nan)]:
        with pytest.raises(SchemaValueError):
            normalize_snapshot("EPISODES", {**row, field_name: bad})


@pytest.mark.parametrize("payload_json", [
    '["not", "an", "object"]',
    '{"snapshot": ["not", "object"]}',
    '{"snapshot": {"product_ids": {"pro_1": true}}}',
    '{"snapshot": {"editorial_evidence_log_ids": "log_1"}}',
    '{"snapshot": {"score": true}}',
    '{"snapshot": {"score": NaN}}',
    '{"snapshot": {"score": 1e999}}',
])
def test_p13_stored_log_wrong_structure_payload_not_verified(
        system, payload_json):
    sid = system.create_series("Wrong structure payload")
    log = make_log(EntityType.SERIES, sid, "wrongstruct:1", seq=90)
    row = log.to_row()
    row["payload_json"] = payload_json
    system.adapter.inject_log_row(row)
    with pytest.raises(VerificationError):
        system.store.list_verified_logs(EntityType.SERIES, sid)


def test_p13_log_payload_nonfinite_rejected_before_write(system):
    sid = system.create_series("Nonfinite payload")
    log = make_log(EntityType.SERIES, sid, "nonfinite:1",
                   payload={"snapshot": {"score": math.nan}})
    with pytest.raises((ValueError, VerificationError)):
        system.store.append_log_verified(log)
    assert system.adapter.find_log_by_dedupe("nonfinite:1") is None


# -- Nong FAIL re-review: write boundary identity lock -------------------------
class TrackingTransport(CountingTransport):
    """Counts EVERY transport call, reads included."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls = 0

    def get_spreadsheet(self, *args, **kwargs):
        self.calls += 1
        return super().get_spreadsheet(*args, **kwargs)

    def get_values(self, *args, **kwargs):
        self.calls += 1
        return super().get_values(*args, **kwargs)

    def append_values(self, *args, **kwargs):
        self.calls += 1
        return super().append_values(*args, **kwargs)

    def update_values(self, *args, **kwargs):
        self.calls += 1
        return super().update_values(*args, **kwargs)

    def batch_update(self, *args, **kwargs):
        self.calls += 1
        return super().batch_update(*args, **kwargs)

    def create_spreadsheet(self, *args, **kwargs):
        self.calls += 1
        return super().create_spreadsheet(*args, **kwargs)

    def find_spreadsheet_by_title(self, *args, **kwargs):
        self.calls += 1
        return super().find_spreadsheet_by_title(*args, **kwargs)


def test_write_boundary_master_title_refused_without_allow_master():
    # Nong FAIL: relabelling expected_title="ARS_MASTER" must not let an
    # allow_master=False adapter write a Master-titled spreadsheet.
    transport = TrackingTransport(title="ARS_MASTER")
    with pytest.raises(ValueError, match="allow_master=False locks"):
        GoogleSheetsAdapter("master-id", transport=transport,
                            expected_title="ARS_MASTER",
                            allow_master=False)
    assert transport.calls == 0
    assert transport.write_calls == 0


@pytest.mark.parametrize("bad_title", [
    "ARS_MASTER", "ARS_PHASE2_INTEGRATION_TEST", "anything-else", ""])
def test_write_boundary_arbitrary_expected_title_refused(bad_title):
    transport = TrackingTransport(title=bad_title)
    with pytest.raises(ValueError):
        GoogleSheetsAdapter("some-id", transport=transport,
                            expected_title=bad_title, allow_master=False)
    assert transport.calls == 0
    assert transport.write_calls == 0


def test_write_boundary_master_requires_both_grants():
    # allow_master=True alone (default test expected_title) is refused.
    transport = TrackingTransport(title="ARS_MASTER")
    with pytest.raises(ValueError, match="allow_master=True requires"):
        GoogleSheetsAdapter("master-id", transport=transport,
                            allow_master=True)
    assert transport.calls == 0
    # Both grants together are the only Master path (fake transport only).
    master = GoogleSheetsAdapter("master-id", transport=transport,
                                 allow_master=True,
                                 expected_title="ARS_MASTER")
    master.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert master.get_snapshot("SERIES", "ser_1")["title"] == "T"


def test_write_boundary_mutated_expected_title_guard_refuses_no_write():
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    # Post-construction tampering is refused outright (read-only property).
    with pytest.raises(AttributeError, match="locked at construction"):
        adapter.expected_title = "ARS_MASTER"
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0


@pytest.mark.parametrize("attr,value", [
    ("allow_master", True),
    ("expected_title", "ARS_MASTER"),
])
def test_write_boundary_single_attr_mutation_blocked(attr, value):
    # Nong P0: each public identity attribute is individually read-only,
    # via normal assignment and via object.__setattr__.
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    with pytest.raises(AttributeError, match="locked at construction"):
        setattr(adapter, attr, value)
    with pytest.raises(AttributeError, match="locked at construction"):
        object.__setattr__(adapter, attr, value)
    assert adapter.allow_master is False
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0


def test_write_boundary_simultaneous_mutation_cannot_bypass_to_master():
    # Nong P0: the exact bypass -- construct in test mode, then flip BOTH
    # allow_master=True and expected_title="ARS_MASTER" so a guard reading
    # public attributes would compute required_title == ARS_MASTER and
    # allow writing a Master-titled spreadsheet. Locked identity must win.
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    for setter in (setattr, object.__setattr__):
        with pytest.raises(AttributeError, match="locked at construction"):
            setter(adapter, "allow_master", True)
        with pytest.raises(AttributeError, match="locked at construction"):
            setter(adapter, "expected_title", "ARS_MASTER")
    # Even planting instance-dict entries under the public names cannot
    # shadow the read-only properties or the locked identity.
    adapter.__dict__["allow_master"] = True
    adapter.__dict__["expected_title"] = "ARS_MASTER"
    assert adapter.allow_master is False
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    assert adapter.config["allow_master"] is False
    assert adapter.config["expected_title"] == TEST_SPREADSHEET_TITLE
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0


@pytest.mark.parametrize("tamper", ["setattr", "dict_plant", "object_setattr"])
def test_write_boundary_replacing_write_identity_cannot_bypass(tamper):
    # Nong P0: grant source is the module-private registry, not the
    # instance. Replacing adapter._write_identity with a forged Master
    # identity -- by setattr, __dict__ planting, or object.__setattr__ --
    # must not let a test-mode adapter write a Master-titled sheet.
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    forged = _WriteIdentity(allow_master=True, expected_title="ARS_MASTER")
    if tamper == "setattr":
        with pytest.raises(AttributeError, match="cannot be replaced"):
            adapter._write_identity = forged
    elif tamper == "object_setattr":
        with pytest.raises(AttributeError, match="cannot be replaced"):
            object.__setattr__(adapter, "_write_identity", forged)
    else:
        adapter.__dict__["_write_identity"] = forged
    # Registry tuple untouched by every tampering route; the property
    # returns a fresh view, never a stored object.
    registered = _WRITE_IDENTITY_REGISTRY[adapter]
    assert registered == (False, TEST_SPREADSHEET_TITLE, "master-id")
    assert type(registered) is tuple
    view = adapter._write_identity
    assert view.allow_master is False
    assert view.expected_title == TEST_SPREADSHEET_TITLE
    assert adapter._write_identity is not view
    assert adapter.allow_master is False
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    log_row = make_log(EntityType.SERIES, "ser_1", "tamper:1").to_row()
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0


def test_write_boundary_registry_identity_survives_all_tampering():
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    original = _WRITE_IDENTITY_REGISTRY[adapter]
    forged = _WriteIdentity(allow_master=True, expected_title="ARS_MASTER")
    adapter.__dict__["_write_identity"] = forged
    adapter.__dict__["allow_master"] = True
    adapter.__dict__["expected_title"] = "ARS_MASTER"
    for setter in (setattr, object.__setattr__):
        with pytest.raises(AttributeError):
            setter(adapter, "_write_identity", forged)
    assert _WRITE_IDENTITY_REGISTRY[adapter] == original
    assert type(_WRITE_IDENTITY_REGISTRY[adapter]) is tuple
    assert adapter.config == {
        "spreadsheet_id": "master-id",
        "expected_title": TEST_SPREADSHEET_TITLE,
        "allow_master": False,
        "schema_version": adapter.schema_version}
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0


def test_write_boundary_mutating_returned_identity_view_cannot_bypass():
    # Nong P0: registry must not hand out the stored grant object.
    # Mutating the returned _WriteIdentity view in place -- both fields,
    # via object.__setattr__ -- must not widen a test-mode adapter into
    # writing a Master-titled, schema-valid spreadsheet.
    transport = TrackingTransport(title="ARS_MASTER")
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    identity = adapter._write_identity
    object.__setattr__(identity, "allow_master", True)
    object.__setattr__(identity, "expected_title", "ARS_MASTER")
    assert identity.allow_master is True  # the disposable view changed...
    # ...but the registry tuple is intact and a fresh read is the
    # original test grant, a different object from the mutated view.
    assert _WRITE_IDENTITY_REGISTRY[adapter] == \
        (False, TEST_SPREADSHEET_TITLE, "master-id")
    fresh = adapter._write_identity
    assert fresh is not identity
    assert fresh.allow_master is False
    assert fresh.expected_title == TEST_SPREADSHEET_TITLE
    assert adapter.allow_master is False
    assert adapter.expected_title == TEST_SPREADSHEET_TITLE
    log_row = make_log(EntityType.SERIES, "ser_1", "view-tamper:1").to_row()
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="tampering|__dict__ plants|locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert _WRITE_IDENTITY_REGISTRY[adapter] == \
        (False, TEST_SPREADSHEET_TITLE, "master-id")


class MultiIdTransport(TrackingTransport):
    """Distinguishes spreadsheets by ID: test-id is the test v2 sheet,
    master-id is a schema-valid ARS_MASTER. Records write targets."""

    TITLES = {"test-id": TEST_SPREADSHEET_TITLE, "master-id": "ARS_MASTER"}

    def __init__(self):
        super().__init__(title=TEST_SPREADSHEET_TITLE)
        self.write_targets = []
        self.metadata_calls = 0

    def get_spreadsheet(self, spreadsheet_id):
        self.calls += 1
        self.metadata_calls += 1
        result = FakeTransport.get_spreadsheet(self, spreadsheet_id)
        result["properties"]["title"] = self.TITLES[spreadsheet_id]
        return result

    def append_values(self, spreadsheet_id, range_a1, values):
        self.write_targets.append(spreadsheet_id)
        return super().append_values(spreadsheet_id, range_a1, values)

    def update_values(self, spreadsheet_id, range_a1, values):
        self.write_targets.append(spreadsheet_id)
        return super().update_values(spreadsheet_id, range_a1, values)


@pytest.mark.parametrize("tamper", ["setattr", "object_setattr", "dict_plant"])
def test_write_boundary_spreadsheet_id_tamper_cannot_retarget_to_master(
        tamper):
    # Nong P0: spreadsheet_id was mutable and the metadata cache was not
    # bound to an ID, so retargeting adapter.spreadsheet_id to the Master
    # ID after ensure_schema could write Master while the guard saw the
    # cached test title. The ID is now locked in the registry tuple with
    # the grant; tampering fails closed before any transport write.
    transport = MultiIdTransport()
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    adapter.ensure_schema()  # metadata/schema caches filled for test-id
    assert adapter.title == TEST_SPREADSHEET_TITLE
    assert _WRITE_IDENTITY_REGISTRY[adapter] == \
        (False, TEST_SPREADSHEET_TITLE, "test-id")
    if tamper == "setattr":
        with pytest.raises(AttributeError, match="locked at construction"):
            adapter.spreadsheet_id = "master-id"
    elif tamper == "object_setattr":
        with pytest.raises(AttributeError, match="locked at construction"):
            object.__setattr__(adapter, "spreadsheet_id", "master-id")
    else:
        adapter.__dict__["spreadsheet_id"] = "master-id"
    # Property still reports the locked ID; registry untouched.
    assert adapter.spreadsheet_id == "test-id"
    assert adapter.config["spreadsheet_id"] == "test-id"
    assert _WRITE_IDENTITY_REGISTRY[adapter] == \
        (False, TEST_SPREADSHEET_TITLE, "test-id")
    log_row = make_log(EntityType.SERIES, "ser_1", "retarget:1").to_row()
    with pytest.raises(Exception, match="tampering|__dict__ plants"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="tampering|__dict__ plants"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert transport.write_targets == []  # never Master, never anywhere


def test_write_boundary_untampered_adapter_writes_only_locked_id():
    transport = MultiIdTransport()
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    adapter.ensure_schema()
    # Clean adapter still writes: the guard fetches fresh metadata for
    # the locked test-id on every write and sees the test title.
    metadata_calls_before = transport.metadata_calls
    log_row = make_log(EntityType.SERIES, "ser_1", "locked:1").to_row()
    adapter.append_logs([log_row])
    assert transport.metadata_calls > metadata_calls_before
    metadata_calls_before = transport.metadata_calls
    adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.metadata_calls > metadata_calls_before
    assert transport.write_targets == ["test-id", "test-id"]
    # Metadata cache is tagged with the locked ID and describes it.
    assert adapter._metadata_id == "test-id"
    assert adapter.metadata()["spreadsheetId"] == "test-id"
    assert adapter._schema_checked_id == "test-id"


def test_write_boundary_mutating_returned_metadata_cannot_bypass():
    # Nong P0 metadata-cache forgery: metadata() must return a deep
    # copy. Retitling the returned dict of a test-mode adapter pointing
    # at a schema-valid ARS_MASTER must not poison the internal cache,
    # and the guard must re-fetch the real title before writing.
    transport = MultiIdTransport()
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    adapter.ensure_schema()  # caches filled; actual title is ARS_MASTER
    returned = adapter.metadata()
    assert returned["properties"]["title"] == "ARS_MASTER"
    returned["properties"]["title"] = TEST_SPREADSHEET_TITLE
    returned["spreadsheetId"] = "test-id"
    # Internal cache untouched; a fresh read still shows Master.
    assert adapter._metadata["properties"]["title"] == "ARS_MASTER"
    assert adapter.metadata()["properties"]["title"] == "ARS_MASTER"
    assert adapter.title == "ARS_MASTER"
    log_row = make_log(EntityType.SERIES, "ser_1", "meta-copy:1").to_row()
    with pytest.raises(Exception, match="locked title"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert transport.write_targets == []  # never master-id, never anywhere


def test_write_boundary_forged_metadata_caches_cannot_bypass():
    # Nong P0: forging _metadata/_metadata_id/_schema_checked_id via
    # the instance dict must not skip guard verification. The guard
    # fetches fresh metadata for the locked master-id, sees ARS_MASTER,
    # and refuses both write paths with zero transport writes.
    transport = MultiIdTransport()
    adapter = GoogleSheetsAdapter("master-id", transport=transport)
    adapter.ensure_schema()
    adapter.__dict__["_metadata"] = {
        "spreadsheetId": "master-id",
        "spreadsheetUrl": "https://example.test/master-id",
        "properties": {"title": TEST_SPREADSHEET_TITLE},
        "sheets": [{"properties": {"title": tab, "sheetId": i}}
                   for i, tab in enumerate(HEADERS)],
    }
    adapter.__dict__["_metadata_id"] = "master-id"
    adapter.__dict__["_schema_checked_id"] = "master-id"
    metadata_calls_before = transport.metadata_calls
    log_row = make_log(EntityType.SERIES, "ser_1", "meta-forge:1").to_row()
    with pytest.raises(Exception, match="locked title"):
        adapter.append_logs([log_row])
    # Guard really went back to the transport instead of trusting cache.
    assert transport.metadata_calls > metadata_calls_before
    with pytest.raises(Exception, match="locked title"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert transport.write_targets == []


def test_write_boundary_forged_schema_cache_cannot_skip_fresh_schema():
    # Forged caches claiming canonical schema must not skip the fresh
    # header re-validation before a write, even when the fresh title
    # is the legitimate test title.
    transport = MultiIdTransport()
    transport.tabs["SERIES"][0] = ["wrong", "headers"]
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    adapter.__dict__["_metadata"] = {
        "spreadsheetId": "test-id",
        "properties": {"title": TEST_SPREADSHEET_TITLE},
        "sheets": [{"properties": {"title": tab, "sheetId": i}}
                   for i, tab in enumerate(HEADERS)],
    }
    adapter.__dict__["_metadata_id"] = "test-id"
    adapter.__dict__["_schema_checked_id"] = "test-id"
    log_row = make_log(EntityType.SERIES, "ser_1", "schema-forge:1").to_row()
    with pytest.raises(Exception, match="header mismatch"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="header mismatch"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert transport.write_targets == []


def test_write_boundary_ensure_test_spreadsheet_refuses_master_title(
        tmp_path):
    transport = TrackingTransport(title="ARS_MASTER")
    with pytest.raises(ValueError, match="only .* is accepted"):
        ensure_test_spreadsheet(transport, tmp_path / "cfg.json",
                                title="ARS_MASTER")
    assert transport.calls == 0
    assert transport.write_calls == 0
    assert transport.created is False


# -- Nong FAIL re-review: duplicate seq group + schema-invalid member ----------
def test_p03_duplicate_persisted_seq_group_all_invalid_no_survivor(system):
    sid = system.create_series("Dup seq group")
    first = make_log(EntityType.SERIES, sid, "group:seq:1", seq=90)
    second = make_log(EntityType.SERIES, sid, "group:seq:2", seq=90)
    child = make_log(EntityType.SERIES, sid, "group:seq:child", seq=91,
                     parent=first.log_id)
    for log in (first, second, child):
        system.adapter.inject_log_row(log.to_row())
    with pytest.raises(VerificationError, match="duplicate_seq"):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    quarantined = {q["dedupe_key"]: q["_quarantine_reason"]
                   for q in system.store.quarantined_logs}
    # Whole (entity_type, entity_id, seq) group invalid; no canonical
    # survivor is kept as verified or as a verified parent.
    assert quarantined["group:seq:1"] == "duplicate_seq"
    assert quarantined["group:seq:2"] == "duplicate_seq"
    with pytest.raises(VerificationError):
        system.store.project_snapshot(EntityType.SERIES, sid)


def test_p03_duplicate_group_schema_invalid_member_quarantined_audited(
        system):
    sid = system.create_series("Dup group schema invalid")
    clean = make_log(EntityType.SERIES, sid, "group:mixed:clean", seq=90)
    broken = make_log(EntityType.SERIES, sid, "group:mixed:broken", seq=90)
    broken_row = broken.to_row()
    broken_row["payload_json"] = "{not-json"  # schema-invalid AND duplicate
    system.adapter.inject_log_row(clean.to_row())
    system.adapter.inject_log_row(broken_row)
    with pytest.raises(VerificationError, match="duplicate_seq"):
        system.store.list_verified_logs(EntityType.SERIES, sid)
    quarantined = {q["dedupe_key"]: q["_quarantine_reason"]
                   for q in system.store.quarantined_logs}
    # Full group audited: the schema-invalid member is quarantined too,
    # with both the duplicate and schema reasons recorded.
    assert quarantined["group:mixed:clean"] == "duplicate_seq"
    assert "duplicate_seq" in quarantined["group:mixed:broken"]
    assert "invalid_schema" in quarantined["group:mixed:broken"]


# -- Nong P0: fresh metadata must carry exact locked spreadsheetId ------------
class BadMetadataIdTransport(CountingTransport):
    """Title/schema look perfect; only spreadsheetId is missing/wrong."""

    def __init__(self, mode, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.mode = mode
        self.write_targets = []

    def get_spreadsheet(self, spreadsheet_id):
        metadata = super().get_spreadsheet(spreadsheet_id)
        if self.mode == "missing":
            metadata.pop("spreadsheetId", None)
        elif self.mode == "wrong":
            metadata["spreadsheetId"] = "some-other-id"
        elif self.mode == "non_str":
            metadata["spreadsheetId"] = 12345
        return metadata

    def append_values(self, spreadsheet_id, *args, **kwargs):
        self.write_targets.append(spreadsheet_id)
        return super().append_values(spreadsheet_id, *args, **kwargs)

    def update_values(self, spreadsheet_id, *args, **kwargs):
        self.write_targets.append(spreadsheet_id)
        return super().update_values(spreadsheet_id, *args, **kwargs)

    def batch_update(self, spreadsheet_id, *args, **kwargs):
        self.write_targets.append(spreadsheet_id)
        return super().batch_update(spreadsheet_id, *args, **kwargs)

    def find_spreadsheet_by_title(self, title):
        return {"id": "test-id"}


@pytest.mark.parametrize("mode", ["missing", "wrong", "non_str"])
def test_write_boundary_metadata_without_exact_spreadsheet_id_refused(mode):
    # Nong P0: metadata with the test title and valid schema but no exact
    # string spreadsheetId == locked ID must never authorize a write.
    transport = BadMetadataIdTransport(mode)  # default title = test v2
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    log_row = make_log(EntityType.SERIES, "ser_1", f"bad-meta-id:{mode}").to_row()
    with pytest.raises(Exception, match="spreadsheetId"):
        adapter.append_logs([log_row])
    with pytest.raises(Exception, match="spreadsheetId"):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert transport.write_calls == 0
    assert transport.write_targets == []


@pytest.mark.parametrize("mode", ["missing", "wrong", "non_str"])
def test_write_boundary_ensure_test_spreadsheet_bad_metadata_id_no_header_write(
        tmp_path, mode):
    transport = BadMetadataIdTransport(mode)
    # Empty header rows: header-init would write if verification passed.
    transport.tabs = {t: [] for t in transport.tabs}
    with pytest.raises(Exception, match="spreadsheetId"):
        ensure_test_spreadsheet(transport, tmp_path / "cfg.json")
    assert transport.write_calls == 0
    assert transport.write_targets == []


def test_write_boundary_exact_spreadsheet_id_metadata_still_writes():
    transport = CountingTransport()  # metadata spreadsheetId == locked ID
    adapter = GoogleSheetsAdapter("test-id", transport=transport)
    adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert adapter.get_snapshot("SERIES", "ser_1")["title"] == "T"
    assert transport.write_calls > 0
