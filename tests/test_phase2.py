"""Phase 2 unit tests: Google Sheets adapter (fake transport, no network),
canonical schema, writer lease, evidence rule, DECISION layer.

Real-Sheets verification lives in scripts/phase2_integration.py and is NOT
run by normal pytest.
"""
import copy

import pytest

from app.engine import ResearchSystem
from app.fake_sheets import DuplicateDedupeError, FakeSheetsAdapter, StoreError
from app.google_sheets import GoogleSheetsAdapter, ensure_test_spreadsheet
from app.models import DataLayer, EntityType, ResearchLog
from app.modules import MODULES, MuOrchestrator, PermissionDenied, ResearchResult
from app.sheets_schema import (
    HEADERS, TABLES, SchemaMismatchError, dict_to_row, row_to_dict,
)
from app.sqlite_ops import OperationalStore, WriterLeaseError


class FakeTransport:
    """In-memory SheetsTransport: values are stored as cell lists, exactly
    like the Sheets API would return them."""

    def __init__(self, title="ARS_PHASE2_INTEGRATION_TEST_V2"):
        self.title = title
        self.tabs = {t: [list(HEADERS[t])] for t in TABLES}
        self.sheet_ids = {t: i for i, t in enumerate(TABLES)}
        self.created = False

    def get_spreadsheet(self, spreadsheet_id):
        return {
            "spreadsheetId": spreadsheet_id,
            "spreadsheetUrl": f"https://example.test/{spreadsheet_id}",
            "properties": {"title": self.title},
            "sheets": [{"properties": {"title": t, "sheetId": self.sheet_ids[t]}}
                       for t in self.tabs],
        }

    def get_values(self, spreadsheet_id, range_a1):
        tab = range_a1.split("!")[0]
        rows = copy.deepcopy(self.tabs[tab])
        if range_a1.endswith("1") and ":" in range_a1:
            return rows[:1]
        return rows

    def append_values(self, spreadsheet_id, range_a1, values):
        tab = range_a1.split("!")[0]
        self.tabs[tab].extend(copy.deepcopy(values))
        return {}

    def update_values(self, spreadsheet_id, range_a1, values):
        tab, rng = range_a1.split("!")
        start = rng.split(":")[0]
        row_number = int("".join(c for c in start if c.isdigit()))
        while len(self.tabs[tab]) < row_number:
            self.tabs[tab].append([])
        self.tabs[tab][row_number - 1] = copy.deepcopy(values[0])
        return {}

    def batch_update(self, spreadsheet_id, requests):
        return {}

    def create_spreadsheet(self, body):
        self.created = True
        self.title = body["properties"]["title"]
        self.tabs = {s["properties"]["title"]: [] for s in body["sheets"]}
        self.sheet_ids = {t: i for i, t in enumerate(self.tabs)}
        return self.get_spreadsheet("test-spreadsheet-id")

    def find_spreadsheet_by_title(self, title):
        return None


def make_adapter(transport=None, **kw):
    return GoogleSheetsAdapter("test-spreadsheet-id",
                               transport=transport or FakeTransport(), **kw)


# -- canonical schema / serialization -----------------------------------------
def test_header_serialization_round_trip():
    episode = {
        "id": "epi_1", "entity_type": "episode", "title": "Tết",
        "summary": "s", "series_id": "ser_1", "score": None,
        "editorial_score": 75, "commercial_score": 51.5,
        "product_ids": ["pro_1", "pro_2"],
        "editorial_evidence_log_ids": ["log_1"],
        "commercial_evidence_log_ids": [],
        "version": 7, "evidence_count": 3,
        "approval_status": "pending",
    }
    row = dict_to_row("EPISODES", episode)
    assert len(row) == len(HEADERS["EPISODES"])
    assert "" in row  # None serialized as empty cell
    back = row_to_dict("EPISODES", row)
    for key, value in episode.items():
        assert back[key] == value, key
    log_row = {"log_id": "log_1", "seq": 2, "payload_json": '{"a": 1}',
               "data_origin": "mock"}
    assert row_to_dict("RESEARCH_LOG", dict_to_row("RESEARCH_LOG", log_row))["seq"] == 2


def test_schema_mismatch_refused_not_autofixed():
    transport = FakeTransport()
    transport.tabs["SERIES"][0] = ["wrong", "headers"]
    adapter = make_adapter(transport)
    with pytest.raises(SchemaMismatchError):
        adapter.ensure_schema()
    transport2 = FakeTransport()
    del transport2.tabs["PRODUCTS"]
    with pytest.raises(SchemaMismatchError):
        make_adapter(transport2).ensure_schema()


def test_write_guard_refuses_non_test_title():
    adapter = make_adapter(FakeTransport(title="ARS_MASTER"))
    with pytest.raises(StoreError):
        adapter.append_logs([{"dedupe_key": "x"}])
    with pytest.raises(StoreError):
        adapter.upsert_snapshot("SERIES", {"id": "ser_1"})
    # Master requires the separate explicit grant: allow_master=True AND
    # the canonical Master expected_title together.
    master = make_adapter(FakeTransport(title="ARS_MASTER"),
                          allow_master=True, expected_title="ARS_MASTER")
    master.upsert_snapshot("SERIES", {"id": "ser_1", "title": "T"})
    assert master.get_snapshot("SERIES", "ser_1")["title"] == "T"


def test_google_adapter_log_and_snapshot_interface():
    adapter = make_adapter()
    log = ResearchLog(entity_type=EntityType.SERIES, entity_id="ser_1",
                      data_layer=DataLayer.RAW_SOURCE, record_type="entity_created",
                      payload={"snapshot": {"title": "Tết"}},
                      dedupe_key="create:ser_1", seq=1)
    adapter.append_logs([log.to_row()])
    found = adapter.find_log_by_dedupe("create:ser_1")
    assert found["content_hash"] == log.content_hash
    assert found["seq"] == 1
    with pytest.raises(DuplicateDedupeError):
        adapter.append_logs([log.to_row()])
    adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "Tết", "version": 1})
    adapter.upsert_snapshot("SERIES", {"id": "ser_1", "title": "Tết 2", "version": 2})
    snapshots = adapter.list_snapshots("SERIES")
    assert len(snapshots) == 1 and snapshots[0]["title"] == "Tết 2"
    assert snapshots[0]["version"] == 2


def test_ensure_test_spreadsheet_creates_then_reuses(tmp_path):
    transport = FakeTransport(title="placeholder")
    config = tmp_path / "phase2_test_spreadsheet_v2.json"
    info = ensure_test_spreadsheet(transport, config)
    assert info["created"] is True
    assert info["title"] == "ARS_PHASE2_INTEGRATION_TEST_V2"
    assert config.exists()
    again = ensure_test_spreadsheet(transport, config)
    assert again["created"] is False
    assert again["spreadsheet_id"] == info["spreadsheet_id"]


# -- writer lease ---------------------------------------------------------------
def test_writer_lease_blocks_second_instance(tmp_path):
    db = tmp_path / "operational.sqlite3"
    first = OperationalStore(db)
    second = OperationalStore(db)
    with first.writer_lock():
        assert first.writer_lease()["owner"].endswith(first.owner_id)
        with pytest.raises(WriterLeaseError):
            with second.writer_lock():
                pass
    assert first.writer_lease() is None
    with second.writer_lock():  # released lease can be taken
        pass


def test_writer_lease_expired_can_be_taken_over(tmp_path):
    db = tmp_path / "operational.sqlite3"
    first = OperationalStore(db)
    second = OperationalStore(db)
    with first.writer_lock(ttl_seconds=-1):  # already expired (crashed writer)
        with second.writer_lock():
            assert second.writer_lease()["owner"].endswith(second.owner_id)


# -- evidence rule ----------------------------------------------------------------
def _result(sources, title="Tết"):
    return ResearchResult(
        task_id="task_1",
        findings={"market_demand": f"nhu cầu {title}", "trend": f"xu hướng {title}",
                  "user_need": f"người dùng {title}", "competition": f"cạnh tranh {title}"},
        sources=sources, evidence=[s["url"] for s in sources],
        gaps=[], confidence=0.8)


def _task():
    mu = MuOrchestrator()
    task = mu.create_task("series_workflow", "series", "ser_1", "Tết")
    return mu, task


def test_evidence_single_primary_source_accepted_with_limitation():
    mu, task = _task()
    result = _result([{"title": "Báo cáo chính thức", "url": "https://gov.example/report",
                       "snippet": "số liệu", "source_type": "official"}])
    result.task_id = task.task_id
    validation = mu.validate(task, result, "Tết")
    assert validation["accepted"]
    assert validation["limitations"]
    assert "single_primary_source" in validation["limitations"][0]


def test_evidence_copied_sources_not_independent():
    mu, task = _task()
    copied = [
        {"title": "Bài A", "url": "https://news.example/a", "snippet": "nội dung giống hệt"},
        {"title": "Bài A", "url": "https://other.example/b", "snippet": "nội dung giống hệt"},
        {"title": "Bài khác", "url": "https://news.example/c", "snippet": "nội dung khác"},
    ]
    result = _result(copied)
    result.task_id = task.task_id
    assessment = mu.assess_sources(task, result)
    assert assessment["raw_source_count"] == 3
    assert assessment["independent_source_count"] == 1
    assert not mu.validate(task, result, "Tết")["accepted"]


def test_evidence_missing_or_single_nonprimary_rejected():
    mu, task = _task()
    for sources in ([], [{"title": "Blog", "url": "https://blog.example/x",
                          "snippet": "ý kiến"}]):
        result = _result(sources)
        result.task_id = task.task_id
        validation = mu.validate(task, result, "Tết")
        assert not validation["accepted"]
        assert "insufficient_sources" in validation["problems"]


# -- DECISION layer ------------------------------------------------------------------
def test_decision_layer_immutable_append_readback_before_snapshot(tmp_path):
    adapter = FakeSheetsAdapter(tmp_path / "fake.json")
    system = ResearchSystem(adapter, OperationalStore(tmp_path / "ops.sqlite3"))
    sid = system.create_series("Tết cổ truyền")
    system.run_series(sid)
    assert system.store.get_snapshot(EntityType.SERIES, sid)["approval_status"] == "pending"

    snap = system.decide("user", EntityType.SERIES, sid, "approved", "ok")
    decisions = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                 if r["data_layer"] == "DECISION"]
    assert len(decisions) == 1
    assert decisions[0]["record_type"] == "user_decision"
    # Snapshot approval was rebuilt from the verified DECISION log only.
    assert snap["approval_status"] == "approved"
    assert snap["latest_decision_log_id"] == decisions[0]["log_id"]

    # A second decision appends a new DECISION; the first is never modified.
    system.decide("user", EntityType.SERIES, sid, "revision_requested", "sửa lại")
    decisions = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                 if r["data_layer"] == "DECISION"]
    assert len(decisions) == 2
    assert decisions[0]["content_hash"] != decisions[1]["content_hash"]
    snap = system.store.get_snapshot(EntityType.SERIES, sid)
    assert snap["approval_status"] == "revision_requested"
    assert snap["latest_decision_log_id"] == decisions[1]["log_id"]

    # AI modules can never create DECISION records.
    with pytest.raises(PermissionDenied):
        MODULES["mu_evaluate"].check_output(DataLayer.DECISION, {})
    with pytest.raises(PermissionDenied):
        system.decide("claude", EntityType.SERIES, sid, "approved")
