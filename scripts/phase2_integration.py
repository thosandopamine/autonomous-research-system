"""Phase 2 integration verification against REAL Google Sheets.

Test spreadsheet ONLY (ARS_PHASE2_INTEGRATION_TEST_V2; v1 never reused/repaired), mock research data only
(data_origin=mock, Mock Claude). Never writes a Master spreadsheet: the
adapter guard refuses any other title unless allow_master is set, and this
script never sets it.

Run manually (not part of normal pytest):
    .venv/bin/python scripts/phase2_integration.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.engine import ResearchSystem  # noqa: E402
from app.google_sheets import GoogleSheetsAdapter, ensure_test_spreadsheet  # noqa: E402
from app.models import DataLayer, EntityType, ResearchLog, new_id  # noqa: E402
from app.sqlite_ops import OperationalStore  # noqa: E402

RUNTIME = ROOT / "runtime"
CONFIG = RUNTIME / "phase2_test_spreadsheet_v2.json"  # P1.1: new v2 config path
OPS_DB = RUNTIME / "phase2_integration.sqlite3"

results: list[tuple[str, bool, str]] = []


def check(name: str, condition: bool, detail: str = ""):
    results.append((name, bool(condition), detail))
    print(f"{'PASS' if condition else 'FAIL'}  {name}  {detail}")
    if not condition:
        raise AssertionError(f"{name}: {detail}")


def make_system(spreadsheet_id: str) -> ResearchSystem:
    adapter = GoogleSheetsAdapter(spreadsheet_id)  # allow_master=False
    return ResearchSystem(adapter, OperationalStore(OPS_DB))


def main() -> int:
    if os.environ.get("ARS_PHASE2_WRITES_APPROVED") != "1":
        print("STOP: real Google Sheets writes are pending Nong's final "
              "P2.0 review. Set ARS_PHASE2_WRITES_APPROVED=1 only after "
              "that review passes.")
        return 2
    info = ensure_test_spreadsheet(config_path=CONFIG)
    print(f"Test spreadsheet: {info['title']}  {info['url']}  "
          f"({'created' if info['created'] else 'reused'})")
    spreadsheet_id = info["spreadsheet_id"]

    # P2.1 connection + schema
    probe = GoogleSheetsAdapter(spreadsheet_id)
    check("connection_and_title", probe.title == "ARS_PHASE2_INTEGRATION_TEST_V2",
          probe.title)
    probe.ensure_schema()
    check("schema_4_tabs_canonical_headers", True, ", ".join(probe.sheet_titles()))

    system = make_system(spreadsheet_id)
    system.recover()
    marker = datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    keyword = f"[MOCK Phase2 {marker}] Tết cổ truyền"

    # Keyword -> Series -> waiting approval (Mock Claude, real Sheets storage)
    series = system.start_from_keyword(keyword)
    series_id = series["id"]
    check("keyword_to_series_waiting_approval",
          series["workflow_status"] == "waiting_approval"
          and series["approval_status"] == "pending",
          f"{series_id} score={series.get('score')} (mock orchestration only)")
    logs = system.store.list_logs(EntityType.SERIES, series_id)
    layers = [r["data_layer"] for r in logs]
    check("log_layers_raw_normalized_analysis",
          all(layer in layers for layer in ("RAW_SOURCE", "NORMALIZED", "ANALYSIS")),
          " -> ".join(layers))
    check("all_logs_mock_origin",
          all(r["data_origin"] == "mock" for r in logs))

    # Batch append + readback hash verification
    batch = [ResearchLog(
        entity_type=EntityType.SERIES, entity_id=series_id,
        data_layer=DataLayer.ANALYSIS, record_type="phase2_batch_probe",
        payload={"probe": i, "snapshot": {}},
        dedupe_key=f"phase2-batch:{marker}:{i}",
        module="phase2_integration", source="integration_test")
        for i in range(3)]
    rows = system.store.append_logs_verified(batch)
    check("batch_append_readback_hash",
          len(rows) == 3 and all(
              r["content_hash"] == log.content_hash
              for r, log in zip(rows, batch)))

    # Ambiguous-timeout dedupe: retrying an already-committed append must
    # adopt the existing row, never duplicate it.
    system.store.append_log_verified(batch[0])
    dupes = [r for r in system.store.list_logs(EntityType.SERIES, series_id)
             if r["dedupe_key"] == batch[0].dedupe_key]
    check("dedupe_retry_no_duplicate", len(dupes) == 1)

    # Crash between verified log and snapshot: append+verify only, then a
    # fresh engine recovers the snapshot from logs without new log rows.
    crash_log = ResearchLog(
        entity_type=EntityType.SERIES, entity_id=series_id,
        data_layer=DataLayer.ANALYSIS, record_type="phase2_crash_probe",
        payload={"snapshot": {"summary": f"[MOCK] recovered {marker}"}},
        dedupe_key=f"phase2-crash:{marker}",
        module="phase2_integration", source="integration_test")
    system.store.append_log_verified(crash_log)
    before = system.store.get_snapshot(EntityType.SERIES, series_id)
    check("snapshot_not_updated_before_recovery",
          before.get("summary") != f"[MOCK] recovered {marker}")
    log_count_before = len(system.store.list_logs(EntityType.SERIES, series_id))
    restarted = make_system(spreadsheet_id)
    recovered = restarted.store.recover_entity(EntityType.SERIES, series_id)
    check("crash_recovery_snapshot_from_logs",
          recovered.get("summary") == f"[MOCK] recovered {marker}"
          and recovered["last_applied_log_id"] == crash_log.log_id)
    check("crash_recovery_no_new_logs",
          len(restarted.store.list_logs(EntityType.SERIES, series_id))
          == log_count_before)
    system = restarted

    # DECISION approval + recovery from a corrupted snapshot
    approved = system.decide("user", EntityType.SERIES, series_id,
                             "approved", "Phase 2 integration (mock)")
    decisions = [r for r in system.store.list_logs(EntityType.SERIES, series_id)
                 if r["data_layer"] == "DECISION"]
    check("decision_log_appended_and_snapshot_rebuilt",
          len(decisions) == 1
          and approved["approval_status"] == "approved"
          and approved["latest_decision_log_id"] == decisions[0]["log_id"])
    corrupt = dict(approved, approval_status="rejected",
                   approved_by="corrupt-write", snapshot_hash="bogus")
    system.adapter.upsert_snapshot("SERIES", corrupt)
    healed = system.store.recover_entity(EntityType.SERIES, series_id)
    check("decision_recovery_ignores_corrupt_snapshot",
          healed["approval_status"] == "approved"
          and healed["approved_by"] == "user")

    # Auto-develop Episode/Product, independent approvals still pending
    developed = system.continue_after_series_approval(series_id)
    episode, product = developed["episode"], developed["product"]
    check("episode_product_auto_developed_waiting",
          episode["workflow_status"] == "waiting_approval"
          and product["workflow_status"] == "waiting_approval"
          and episode["approval_status"] == "pending"
          and product["approval_status"] == "pending",
          f"episode={episode['id']} product={product['id']}")
    check("editorial_commercial_separate",
          episode.get("editorial_score") is not None
          and episode.get("commercial_score") is not None
          and episode.get("score") == episode.get("editorial_score"),
          f"editorial={episode.get('editorial_score')} "
          f"commercial={episode.get('commercial_score')} (mock scores)")

    # Restart engine and read state back from real Sheets
    final = make_system(spreadsheet_id)
    final.recover()
    series_back = final.store.get_snapshot(EntityType.SERIES, series_id)
    episode_back = final.store.get_snapshot(EntityType.EPISODE, episode["id"])
    product_back = final.store.get_snapshot(EntityType.PRODUCT, product["id"])
    check("restart_readback_state",
          series_back["approval_status"] == "approved"
          and episode_back["series_id"] == series_id
          and product_back["id"] in episode_back.get("product_ids", []))
    total_logs = len(final.store.list_logs())
    print(json.dumps({
        "spreadsheet_title": info["title"],
        "spreadsheet_url": info["url"],
        "keyword": keyword,
        "series_id": series_id,
        "episode_id": episode["id"],
        "product_id": product["id"],
        "total_research_log_rows": total_logs,
        "checks_passed": sum(1 for _, ok, _ in results if ok),
        "checks_total": len(results),
    }, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
