"""Phase 1 tests: mock-only architecture, checkpoint/recovery, DECISION truth."""
import pytest

from app.engine import ResearchSystem
from app.fake_sheets import FakeSheetsAdapter, SnapshotWriteError
from app.models import DataLayer, EntityType, ResearchLog
from app.modules import MODULES, MockClaudeResearchAdapter, PermissionDenied
from app.sqlite_ops import OperationalStore
from app.storage import ResearchStore


@pytest.fixture()
def system(tmp_path):
    adapter = FakeSheetsAdapter(tmp_path / "fake_sheets_state.json")
    ops = OperationalStore(tmp_path / "operational.sqlite3")
    return ResearchSystem(adapter, ops)


def make_log(entity_id, dedupe, layer=DataLayer.ANALYSIS, snapshot=None, seq=0):
    return ResearchLog(
        entity_type=EntityType.SERIES, entity_id=entity_id, data_layer=layer,
        record_type="test", payload={"snapshot": snapshot or {}},
        dedupe_key=dedupe, seq=seq)


# -- Fake Sheets: batch, partial, timeouts, duplicates, stale readback -------
def test_batch_write_and_readback(system):
    sid = system.create_series("Tết cổ truyền", "ý tưởng")
    logs = [make_log(sid, f"batch:{i}", snapshot={"summary": f"s{i}"}) for i in range(3)]
    rows = system.store.append_logs_verified(logs)
    assert len(rows) == 3
    assert all(r["content_hash"] for r in rows)
    assert len(system.store.list_logs(EntityType.SERIES, sid)) == 4  # + creation


def test_partial_batch_failure_recovers_without_duplicates(system):
    sid = system.create_series("Series A")
    logs = [make_log(sid, f"partial:{i}") for i in range(4)]
    system.adapter.set_fault("partial_batch_after", 2)
    system.store.append_logs_verified(logs)  # retries only the missing rows
    dedupes = [r["dedupe_key"] for r in system.store.list_logs(EntityType.SERIES, sid)]
    assert sorted(d for d in dedupes if d.startswith("partial:")) == \
        [f"partial:{i}" for i in range(4)]


def test_timeout_before_commit(system):
    sid = system.create_series("Series B")
    system.adapter.set_fault("timeout_before_commit", 1)
    system.store.append_log_verified(make_log(sid, "t-before"))
    assert system.adapter.find_log_by_dedupe("t-before") is not None
    assert len([r for r in system.store.list_logs() if r["dedupe_key"] == "t-before"]) == 1


def test_timeout_after_commit_ambiguous_no_duplicate(system):
    sid = system.create_series("Series C")
    system.adapter.set_fault("timeout_after_commit", 1)
    system.store.append_log_verified(make_log(sid, "t-after"))
    assert len([r for r in system.store.list_logs() if r["dedupe_key"] == "t-after"]) == 1


def test_duplicate_dedupe_detection(system):
    sid = system.create_series("Series D")
    log = make_log(sid, "dup:1")
    system.store.append_log_verified(log)
    system.store.append_log_verified(log)  # idempotent retry: adopted, not duplicated
    assert len([r for r in system.store.list_logs() if r["dedupe_key"] == "dup:1"]) == 1
    with pytest.raises(Exception):
        system.adapter.append_logs([make_log(sid, "dup:1").to_row()])


def test_stale_readback_eventually_verifies(system):
    sid = system.create_series("Series E")
    system.adapter.set_fault("stale_readback_calls", 2)
    system.store.append_log_verified(make_log(sid, "stale:1"))
    assert system.adapter.find_log_by_dedupe("stale:1") is not None


# -- Snapshot recovery ---------------------------------------------------------
def test_crash_after_log_verified_before_snapshot(system):
    sid = system.create_series("Series F")
    log = make_log(sid, "crash:1", snapshot={"summary": "đã ghi log, chưa snapshot"})
    system.store.append_log_verified(log)  # "crash" here: snapshot not applied
    before = system.store.get_snapshot(EntityType.SERIES, sid)
    assert before["summary"] != "đã ghi log, chưa snapshot"
    recovered = system.store.recover_entity(EntityType.SERIES, sid)
    assert recovered["summary"] == "đã ghi log, chưa snapshot"
    assert recovered["last_applied_log_id"] == log.log_id
    again = system.store.recover_entity(EntityType.SERIES, sid)
    assert again["version"] == recovered["version"]  # no double increment


def test_partial_snapshot_recovery_ignores_corrupt_approval(system):
    sid = system.create_series("Series G")
    system.run_series(sid)
    # User has NOT approved. A partial snapshot write plants bogus approval.
    system.adapter.set_fault("snapshot_partial", 1)
    log = make_log(sid, "after-partial", snapshot={"summary": "mới"})
    system.store.append_log_verified(log)
    with pytest.raises(SnapshotWriteError):
        system.store.apply_snapshot(EntityType.SERIES, sid)
    corrupt = system.store.get_snapshot(EntityType.SERIES, sid)
    assert corrupt["approval_status"] == "approved"  # bogus, from partial write
    assert corrupt["approved_by"] == "corrupt-partial-write"
    recovered = system.store.recover_entity(EntityType.SERIES, sid)
    # Approval rebuilt ONLY from DECISION logs: none exist -> still pending.
    assert recovered["approval_status"] == "pending"
    assert recovered["approved_by"] == ""
    assert recovered["summary"] == "mới"


def test_decision_is_source_of_truth_after_corrupt_snapshot(system):
    sid = system.create_series("Series H")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved", "ok")
    # Corrupt the snapshot row directly, as a partial write could.
    row = system.store.get_snapshot(EntityType.SERIES, sid)
    row.update({"approval_status": "rejected", "approved_by": "ai",
                "snapshot_hash": "bogus", "_partial": True})
    system.adapter.tables["SERIES"][0] = row
    recovered = system.store.recover_entity(EntityType.SERIES, sid)
    assert recovered["approval_status"] == "approved"
    assert recovered["approved_by"] == "user"
    assert recovered["latest_decision"] == "approved"


# -- Approval permissions --------------------------------------------------------
def test_ai_cannot_create_decision_or_approve(system):
    sid = system.create_series("Series I")
    system.run_series(sid)
    for actor in ("mock_muse", "mock_claude", "claude", "muse", "engine"):
        with pytest.raises(PermissionDenied):
            system.decide(actor, EntityType.SERIES, sid, "approved")
    for spec in MODULES.values():
        with pytest.raises(PermissionDenied):
            spec.check_output(DataLayer.DECISION, {})
        with pytest.raises(PermissionDenied):
            spec.check_output(spec.layer, {"approval_status": "approved"})
    snap = system.store.get_snapshot(EntityType.SERIES, sid)
    assert snap["approval_status"] == "pending"
    assert not [r for r in system.store.list_logs() if r["data_layer"] == "DECISION"]


def test_episode_and_product_approval_independent(system):
    sid = system.create_series("Series J")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved")
    eid = system.create_episode(sid, "Episode 1")
    pid = system.create_product("Product 1")
    system.links.link(eid, pid)
    system.run_episode(eid)
    system.run_product(pid)
    system.decide("user", EntityType.EPISODE, eid, "approved")
    assert system.store.get_snapshot(EntityType.PRODUCT, pid)["approval_status"] == "pending"
    system.decide("user", EntityType.PRODUCT, pid, "rejected")
    assert system.store.get_snapshot(EntityType.EPISODE, eid)["approval_status"] == "approved"
    assert system.store.get_snapshot(EntityType.PRODUCT, pid)["approval_status"] == "rejected"


# -- Workflows -------------------------------------------------------------------
def test_end_to_end_series_waiting_approval_then_user_approval(system):
    sid = system.create_series("Tết cổ truyền", "series về Tết")
    snap = system.run_series(sid)
    assert snap["workflow_status"] == "waiting_approval"
    assert snap["research_status"] == "analyzed"
    assert snap["approval_status"] == "pending"
    layers = [r["data_layer"] for r in system.store.list_logs(EntityType.SERIES, sid)]
    assert "RAW_SOURCE" in layers and "NORMALIZED" in layers and "ANALYSIS" in layers
    decided = system.decide("user", EntityType.SERIES, sid, "approved", "duyệt")
    assert decided["approval_status"] == "approved"
    assert decided["approved_by"] == "user"
    decisions = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                 if r["data_layer"] == "DECISION"]
    assert len(decisions) == 1
    assert decided["latest_decision_log_id"] == decisions[0]["log_id"]


def test_workflow_isolation_on_forced_failure(system):
    bad = system.create_series("Series lỗi")
    good = system.create_series("Series tốt")
    with pytest.raises(RuntimeError):
        system.run_series(bad, force_fail_module="mu_evaluate")
    snap = system.run_series(good)  # other workflow unaffected
    assert snap["workflow_status"] == "waiting_approval"
    assert system.store.get_snapshot(EntityType.SERIES, bad)["workflow_status"] == "failed"


def test_module_rerun_new_analysis_raw_preserved(system):
    sid = system.create_series("Series K")
    system.run_series(sid)
    raw_before = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                  if r["data_layer"] == "RAW_SOURCE"]
    analysis_before = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                       if r["record_type"] == "mu_evaluate"]
    system.rerun_module(EntityType.SERIES, sid, "mu_evaluate")
    raw_after = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                 if r["data_layer"] == "RAW_SOURCE"]
    analysis_after = [r for r in system.store.list_logs(EntityType.SERIES, sid)
                      if r["record_type"] == "mu_evaluate"]
    assert raw_after == raw_before
    assert len(analysis_after) == len(analysis_before) + 1


def test_many_to_many_repository(system):
    sid = system.create_series("Series L")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved")
    e1 = system.create_episode(sid, "Ep 1")
    e2 = system.create_episode(sid, "Ep 2")
    p1 = system.create_product("Prod 1")
    p2 = system.create_product("Prod 2")
    system.links.link(e1, p1)
    system.links.link(e1, p2)
    system.links.link(e2, p1)
    assert {l.product_id for l in system.links.list_products_for_episode(e1)} == {p1, p2}
    assert {l.episode_id for l in system.links.list_episodes_for_product(p1)} == {e1, e2}
    system.links.unlink(e1, p2)
    assert {l.product_id for l in system.links.list_products_for_episode(e1)} == {p1}
    # Candidate link does not approve the product.
    assert system.store.get_snapshot(EntityType.PRODUCT, p1)["approval_status"] == "pending"


def test_three_statuses_independent(system):
    sid = system.create_series("Series M")
    snap = system.store.get_snapshot(EntityType.SERIES, sid)
    assert (snap["research_status"], snap["workflow_status"], snap["approval_status"]) == \
        ("not_started", "queued", "pending")
    snap = system.run_series(sid)
    assert (snap["research_status"], snap["workflow_status"], snap["approval_status"]) == \
        ("analyzed", "waiting_approval", "pending")
    snap = system.decide("user", EntityType.SERIES, sid, "revision_requested")
    assert snap["approval_status"] == "revision_requested"
    assert snap["research_status"] == "analyzed"  # research state untouched by decision


def test_episode_requires_approved_series(system):
    sid = system.create_series("Series N")
    eid = system.create_episode(sid, "Ep sớm")
    with pytest.raises(Exception):
        system.run_episode(eid)


def test_write_queue_payload_purged_after_ack(system):
    sid = system.create_series("Series O")
    queue = system.ops.list_write_queue()
    assert queue and all(q["status"] == "acked" for q in queue)
    raw = system.ops._query("SELECT payload_json FROM write_queue")
    assert all(r["payload_json"] == "" for r in raw)


# -- New AI collaboration model: Claude researches, Mu orchestrates ----------
def _system_with_mode(tmp_path, mode):
    adapter = FakeSheetsAdapter(tmp_path / f"fake_{mode}.json")
    ops = OperationalStore(tmp_path / f"ops_{mode}.sqlite3")
    return ResearchSystem(adapter, ops, claude_adapter=MockClaudeResearchAdapter(mode))


def test_insufficient_result_triggers_supplemental_then_succeeds(tmp_path):
    system = _system_with_mode(tmp_path, "insufficient_then_ok")
    sid = system.create_series("Series bổ sung")
    snap = system.run_series(sid)
    assert snap["workflow_status"] == "waiting_approval"
    logs = system.store.list_logs(EntityType.SERIES, sid)
    types = [r["record_type"] for r in logs]
    assert types.count("claude_research_result") == 2
    assert "mu_supplemental_request" in types
    assert len(system.claude.executed_tasks) == 2
    assert system.claude.executed_tasks[1].missing_data  # specifies what's missing


def test_still_insufficient_after_bound_stops_safely(tmp_path):
    system = _system_with_mode(tmp_path, "always_insufficient")
    sid = system.create_series("Series thiếu dữ liệu")
    snap = system.run_series(sid)
    assert snap["research_status"] == "needs_more_research"
    assert snap["workflow_status"] == "paused"
    assert snap["approval_status"] == "pending"
    # Bounded: 1 initial + max 2 supplemental rounds, then stop.
    assert len(system.claude.executed_tasks) == 3
    types = [r["record_type"] for r in system.store.list_logs(EntityType.SERIES, sid)]
    assert "mu_normalize" not in types and "mu_evaluate" not in types


def test_missing_sources_not_distributed_as_fact(tmp_path):
    system = _system_with_mode(tmp_path, "missing_sources_always")
    sid = system.create_series("Series không nguồn")
    snap = system.run_series(sid)
    assert snap["research_status"] == "needs_more_research"
    types = [r["record_type"] for r in system.store.list_logs(EntityType.SERIES, sid)]
    assert "mu_normalize" not in types and "mu_evaluate" not in types
    assert not snap.get("summary") or "Đánh giá" not in snap["summary"]


def test_distribution_to_correct_entity_and_tab(system):
    sid = system.create_series("Series phân phối")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved")
    eid = system.create_episode(sid, "Episode phân phối")
    pid = system.create_product("Product phân phối")
    system.run_episode(eid)
    system.run_product(pid)
    # Each entity's research logs live under its own entity; snapshots in own tab.
    for entity_type, entity_id in [(EntityType.SERIES, sid), (EntityType.EPISODE, eid),
                                   (EntityType.PRODUCT, pid)]:
        logs = system.store.list_logs(entity_type, entity_id)
        assert logs and all(r["entity_id"] == entity_id for r in logs)
        assert system.store.get_snapshot(entity_type, entity_id)["id"] == entity_id
    ep_logs = system.store.list_logs(EntityType.EPISODE, eid)
    raw = [r for r in ep_logs if r["data_layer"] == "RAW_SOURCE"
           and r["record_type"] == "claude_research_result"]
    assert raw and "research_task" in raw[0]["payload_json"]
    # Traceability chain RAW -> NORMALIZED -> ANALYSIS via parent_log_id.
    by_type = {r["record_type"]: r for r in ep_logs}
    assert by_type["mu_normalize"]["parent_log_id"]
    assert by_type["mu_evaluate"]["parent_log_id"] == by_type["mu_normalize"]["log_id"]


def test_episode_editorial_commercial_separate(system):
    sid = system.create_series("Series biên tập")
    system.run_series(sid)
    system.decide("user", EntityType.SERIES, sid, "approved")
    eid = system.create_episode(sid, "Episode Tết")
    snap_no_product = system.run_episode(eid)
    assert snap_no_product["editorial_score"] != snap_no_product["commercial_score"]
    assert snap_no_product["editorial_summary"] and snap_no_product["commercial_summary"]
    assert snap_no_product["integration_position"] and snap_no_product["cultural_notes"]
    # Adding products raises commercial potential but must NOT inflate editorial.
    for i in range(3):
        pid = system.create_product(f"Product {i}")
        system.links.link(eid, pid)
    snap_with = system.rerun_module(EntityType.EPISODE, eid, "mu_evaluate")
    assert snap_with["commercial_score"] > snap_no_product["commercial_score"]
    assert snap_with["editorial_score"] == snap_no_product["editorial_score"]
    # Distinct ANALYSIS payload sections.
    import json
    eval_logs = [r for r in system.store.list_logs(EntityType.EPISODE, eid)
                 if r["record_type"] == "mu_evaluate"]
    payload = json.loads(eval_logs[-1]["payload_json"])
    assert "editorial" in payload and "commercial" in payload
    assert payload["editorial"]["editorial_score"] == snap_with["editorial_score"]


# -- Gap fixes: keyword intake, task schema, ranking, insufficient_data -----
def test_keyword_intake_auto_develops_after_series_approval(system):
    snap = system.start_from_keyword("Tết cổ truyền")
    sid = snap["id"]
    assert snap["workflow_status"] == "waiting_approval"
    assert snap["approval_status"] == "pending"  # nothing auto-approved
    assert system.store.list_snapshots(EntityType.EPISODE) == []
    system.decide("user", EntityType.SERIES, sid, "approved")
    out = system.continue_after_series_approval(sid)
    episode, product = out["episode"], out["product"]
    assert episode["workflow_status"] == "waiting_approval"
    assert product["workflow_status"] == "waiting_approval"
    assert episode["approval_status"] == "pending"
    assert product["approval_status"] == "pending"
    links = system.links.list_products_for_episode(episode["id"])
    assert product["id"] in [l.product_id for l in links]
    assert len(links) == 2  # full candidate set
    # Idempotent: re-running the continuation creates no duplicates.
    out2 = system.continue_after_series_approval(sid)
    assert out2["episode"]["id"] == episode["id"]
    assert out2["product"]["id"] == product["id"]
    assert len(system.store.list_snapshots(EntityType.EPISODE)) == 5  # full plan
    assert len(system.store.list_snapshots(EntityType.PRODUCT)) == 2


def test_keyword_intake_rejects_empty_and_unapproved_continuation(system):
    with pytest.raises(ValueError):
        system.start_from_keyword("  ")
    snap = system.start_from_keyword("Chủ đề chưa duyệt")
    with pytest.raises(Exception):
        system.continue_after_series_approval(snap["id"])


def test_research_task_has_evidence_criteria_and_completion_conditions(system):
    import json
    sid = system.create_series("Series schema task")
    system.run_series(sid)
    raw = [r for r in system.store.list_logs(EntityType.SERIES, sid)
           if r["record_type"] == "claude_research_result"][0]
    task = json.loads(raw["payload_json"])["research_task"]
    assert task["evidence_criteria"] and task["completion_conditions"]
    assert all(isinstance(x, str) and x for x in task["evidence_criteria"])
    assert all(isinstance(x, str) and x for x in task["completion_conditions"])
    result = json.loads(raw["payload_json"])["research_result"]
    assert set(result) == {"task_id", "findings", "sources", "evidence",
                           "gaps", "confidence"}


def test_episode_ranking_editorial_only_commercial_never_raises_rank(system):
    episodes = [
        {"id": "ep_rich", "editorial_score": 40, "commercial_score": 100},
        {"id": "ep_good", "editorial_score": 90, "commercial_score": 0},
        {"id": "ep_mid", "editorial_score": 70, "commercial_score": 100},
        {"id": "ep_unknown", "editorial_score": None, "commercial_score": 100},
    ]
    ranked = [e["id"] for e in system.rank_episodes(episodes)]
    assert ranked == ["ep_good", "ep_mid", "ep_rich", "ep_unknown"]


def test_insufficient_data_is_not_a_low_quality_evaluation(tmp_path):
    system = _system_with_mode(tmp_path, "always_insufficient")
    sid = system.create_series("Series insufficient_data")
    snap = system.run_series(sid)
    assert snap["data_quality"] == "insufficient_data"
    assert snap["research_status"] == "needs_more_research"
    assert snap["recommendation"] == "insufficient_data"
    assert snap["score"] is None  # missing evidence != poor quality score
    assert "không phải đánh giá chất lượng thấp" in snap["summary"]
    assert len(system.claude.executed_tasks) == 3  # 1 + max 2 supplemental
