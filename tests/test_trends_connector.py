import hashlib
import json
import sqlite3
import threading
import time
import urllib.error
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app import flow
from app.backup import BackupError, BackupService
from app.connections import ConnectionCenter
from app.engine import ResearchSystem
from app.models import EntityType

RSS = """<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>Tết cổ truyền</title><ht:approx_traffic>50K+</ht:approx_traffic></item>
<item><title>Tết cổ truyền</title><ht:approx_traffic>50K+</ht:approx_traffic></item>
<item><title>Quà tặng làm đẹp</title><ht:approx_traffic>20K+</ht:approx_traffic></item>
<item><title>Xổ số miền Bắc</title><ht:approx_traffic>100K+</ht:approx_traffic></item>
</channel></rss>"""
EMPTY = """<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>Xổ số miền Bắc</title><ht:approx_traffic>100K+</ht:approx_traffic></item>
</channel></rss>"""
T0 = "2026-12-20T00:00:00+00:00"


def rows(system):
    conn = sqlite3.connect(system.adapter.db_path)
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute(
            "SELECT * FROM trend_evidence ORDER BY fetched_at, evidence_id")]
    finally:
        conn.close()


def test_flow_statuses_errors_and_hashes():
    ok = flow.fetch_trends(opener=lambda url: RSS, fetched_at=T0)
    assert (ok["fetch_status"], ok["data_status"]) == ("OK", "OK")
    assert [t["keyword"] for t in ok["trends"]] == ["Tết cổ truyền", "Quà tặng làm đẹp"]
    assert ok["_provenance"]["content_hash"] == hashlib.sha256(RSS.encode()).hexdigest()
    assert ok["_provenance"]["normalized_hash"]
    empty = flow.fetch_trends(opener=lambda url: EMPTY, fetched_at=T0)
    assert (empty["fetch_status"], empty["data_status"], empty["trends"]) == (
        "OK", "NO_MATCHING_TRENDS", [])
    cases = [
        (lambda url: "<rss><channel>", "xml"),
        (lambda url: (_ for _ in ()).throw(TimeoutError("slow")), "timeout"),
        (lambda url: (_ for _ in ()).throw(
            urllib.error.HTTPError(url, 503, "down", {}, None)), "http"),
    ]
    for opener, category in cases:
        result = flow.fetch_trends(opener=opener, fetched_at=T0)
        assert result["fetch_status"] == "ERROR"
        assert result["data_status"] == "SOURCE_UNAVAILABLE"
        assert result["error_category"] == category
        assert "error_detail" not in result


def test_cache_history_replay_error_and_alias(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    assert system.get_cached_trends(now=T0)["data_status"] == "NO_DATA"
    first = system.refresh_trends(opener=lambda url: RSS, fetched_at=T0)
    replay = system.refresh_trends(opener=lambda url: RSS, fetched_at=T0)
    assert replay["evidence_id"] == first["evidence_id"]
    assert len(rows(system)) == 1
    later = "2026-12-20T00:10:00+00:00"
    # Accepted limitation: explicit manual refresh may bypass TTL;
    # TTL labels cache freshness rather than throttling manual refresh.
    second = system.refresh_trends(opener=lambda url: RSS, fetched_at=later)
    assert second["evidence_id"] != first["evidence_id"]
    assert len(rows(system)) == 2  # same content, new observation
    fresh = system.get_cached_trends(now="2026-12-20T00:20:00+00:00")
    assert fresh["freshness"] == "FRESH" and fresh["fetch_performed"] is False
    stale = system.get_cached_trends(now="2026-12-20T01:00:00+00:00")
    assert stale["freshness"] == "STALE" and stale["trends"]
    def boom(url):
        raise TimeoutError("slow")
    failed = system.refresh_trends(opener=boom, fetched_at="2026-12-20T01:01:00+00:00")
    assert failed["data_status"] == "SOURCE_UNAVAILABLE"
    assert failed["trends"] == second["trends"]
    assert failed["evidence_id"] == second["evidence_id"]
    assert failed["cached_evidence_id"] == second["evidence_id"]
    assert failed["selectable_evidence_id"] == second["evidence_id"]
    assert failed["refresh_attempt"]["status"] == "ERROR"
    assert failed["refresh_attempt"]["attempted_at"] == "2026-12-20T01:01:00+00:00"
    assert failed["refresh_attempt_evidence_id"] != second["evidence_id"]
    assert rows(system)[-1]["evidence_id"] == failed["refresh_attempt_evidence_id"]
    assert json.loads(rows(system)[-1]["provenance_json"])["fetch_status"] == "ERROR"
    cached = system.get_cached_trends(now="2026-12-20T01:02:00+00:00")
    assert cached["runtime_status"] == "SOURCE_UNAVAILABLE"
    assert cached["trends"] and cached["evidence_id"] == second["evidence_id"]
    assert cached["cached_evidence_id"] == second["evidence_id"]
    assert cached["selectable_evidence_id"] == second["evidence_id"]
    assert cached["refresh_attempt"]["status"] == "ERROR"
    assert cached["last_attempt_at"] == "2026-12-20T01:01:00+00:00"
    assert len(rows(system)) == 3
    # Old alias evidence remains readable and is not rewritten.
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute(
        "INSERT INTO trend_evidence VALUES (?,?,?,?,?,?,?,?)",
        ("tev_alias", "google_trends", flow.TRENDS_RSS_URL, "a" * 64,
         "2026-12-20T02:00:00+00:00", "ok",
         json.dumps([{"keyword": "Áo dài"}]),
         json.dumps({"fetch_status": "ok", "normalized_hash": "b" * 64})))
    conn.commit(); conn.close()
    assert system.get_cached_trends(now="2026-12-20T02:05:00+00:00")["evidence_id"] == "tev_alias"
    assert rows(system)[-1]["source_id"] == "google_trends"


def test_registry_seed_preserves_custom_and_dimensions(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    center = ConnectionCenter(system.adapter.db_path)
    center.seed_sources()
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute("UPDATE source_registry SET name='Custom RSS', terms='custom terms' WHERE source_id='google_trends_rss'")
    conn.commit(); conn.close()
    center.seed_sources(); center.seed_sources()
    sources = {s["source_id"]: s for s in center.list_sources()}
    assert sources["google_trends_rss"]["name"] == "Custom RSS"
    assert sources["google_trends_rss"]["terms"] == "custom terms"
    assert sources["google_trends_rss"]["implementation_status"] == "IMPLEMENTED"
    assert sources["google_trends_rss"]["access_status"] == "PUBLIC_NO_LOGIN"
    assert sources["google_trends_rss"]["runtime_status"] == "NOT_TESTED"
    assert sources["google_trends"]["canonical_source_id"] == "google_trends_rss"
    assert sources["google_trends"]["status"] == "compatibility_alias"
    assert sources["google_trends"]["is_alias"] is True
    assert sources["google_trends"]["alias_of"] == "google_trends_rss"
    assert sources["google_trends"]["implementation_status"] == sources["google_trends_rss"]["implementation_status"]
    assert sources["google_trends"]["access_status"] == sources["google_trends_rss"]["access_status"]
    assert sources["google_trends"]["runtime_status"] == sources["google_trends_rss"]["runtime_status"]
    assert sources["google_trends"]["freshness"] == sources["google_trends_rss"]["freshness"]
    conn = sqlite3.connect(system.adapter.db_path)
    assert conn.execute("SELECT COUNT(*) FROM source_registry WHERE source_id='google_trends_rss'").fetchone()[0] == 1
    conn.close()


def test_single_flight_refresh_per_instance_only(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    calls = []
    def opener(url):
        calls.append(url); time.sleep(0.15); return RSS
    results = []
    threads = [threading.Thread(target=lambda: results.append(
        system.refresh_trends(opener=opener, fetched_at=T0))) for _ in range(3)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert len(calls) == 1
    assert len({r["evidence_id"] for r in results}) == 1


def test_keyword_evidence_reference_and_manual(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    fetched = system.refresh_trends(opener=lambda url: RSS, fetched_at=T0)
    result = system.start_from_keyword(
        "Tết cổ truyền", keyword_origin="GOOGLE_TRENDS_RSS",
        evidence_id=fetched["evidence_id"])
    assert result["keyword_origin"] == "GOOGLE_TRENDS_RSS"
    ref = result["evidence_references"][0]
    assert ref["evidence_id"] == fetched["evidence_id"]
    assert ref["reference_status"] == "VERIFIED"
    assert ref["evidence_integrity_status"] == "VERIFIED"
    assert ref["verification_scope"] == (
        "STRUCTURAL_DB_FIELD_CONSISTENCY_ONLY_"
        "NO_RAW_DIGEST_RECOMPUTATION_"
        "NO_CONTENT_OR_MARKET_VERIFICATION")
    assert ref["digest_recomputed_from_raw_source"] is False
    assert ref["content_verified"] is False
    assert ref["market_verified"] is False
    logs = system.store.list_logs(EntityType.SERIES, result["id"])
    payloads = [json.loads(r["payload_json"]) if isinstance(r.get("payload_json"), str) else r.get("payload", {}) for r in logs]
    assert any(p.get("evidence_references") == [ref] for p in payloads)
    task_payload = next(p for p in payloads if p.get("research_task"))
    assert task_payload["research_task"]["evidence_references"] == [ref]
    assert task_payload["research_task"]["keyword_origin"] == "GOOGLE_TRENDS_RSS"
    manual = system.start_from_keyword("Chủ đề thủ công")
    assert manual["keyword_origin"] == "MANUAL"
    assert manual["evidence_references"] == []
    with pytest.raises(ValueError):
        system.start_from_keyword("Tết cổ truyền", keyword_origin="GOOGLE_TRENDS_RSS", evidence_id="tev_fake")
    with pytest.raises(ValueError):
        system.start_from_keyword("Không có trong evidence", evidence_id=fetched["evidence_id"])


def test_backup_counts_and_old_manifest(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    ConnectionCenter(system.adapter.db_path).seed_sources()
    system.refresh_trends(opener=lambda url: RSS, fetched_at=T0)
    service = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = service.backup()
    assert info["counts"]["trend_evidence"] == 1
    assert info["counts"]["source_registry"] >= 2
    assert service.verify(info["path"])["counts"] == info["counts"]
    manifest_path = tmp_path / "backups" / (info["path"].split("/")[-1].replace(".sqlite3", ".manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    old_manifest = json.loads(json.dumps(manifest))
    old_manifest.pop("counts_version"); old_manifest.pop("count_tables")
    old_manifest["counts"].pop("trend_evidence")
    old_manifest["counts"].pop("source_registry")
    manifest_path.write_text(json.dumps(old_manifest))
    verified_old = service.verify(info["path"])
    assert verified_old["counts"]["trend_evidence"] == 1  # actual, not recorded
    assert "trend_evidence" not in verified_old["manifest_counts"]
    assert verified_old["count_verification"]["trend_evidence"] == "NOT_RECORDED"
    assert verified_old["count_verification_status"] == "NOT_CHECKED"
    assert verified_old["counts_match"] is False
    restored = service.restore(info["path"])
    assert restored["counts"]["trend_evidence"] == 1
    assert restored["count_verification"]["trend_evidence"] == "NOT_RECORDED"
    assert restored["counts_match"] is False
    # A current-format manifest missing an expected count is an error,
    # distinct from an old manifest that never recorded it.
    new_manifest = json.loads(json.dumps(manifest))
    new_manifest["counts"].pop("trend_evidence")
    manifest_path.write_text(json.dumps(new_manifest))
    with pytest.raises(BackupError, match="missing expected counts"):
        service.verify(info["path"])
    conn = sqlite3.connect(system.adapter.db_path)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_get_pages_read_cache_only(tmp_path, monkeypatch):
    monkeypatch.setenv("ARS_DATA_DIR", str(tmp_path / "ui"))
    import importlib
    import app.main as main
    importlib.reload(main)
    fetched = main.system.refresh_trends(opener=lambda url: RSS)
    calls = []
    monkeypatch.setattr(main.system, "refresh_trends", lambda *a, **k: calls.append(1))
    client = TestClient(main.app)
    for path in ("/", "/trends"):
        response = client.get(path)
        assert response.status_code == 200
        assert "Tết cổ truyền" in response.text
        assert fetched["evidence_id"] in response.text
        assert "Làm mới trends" in response.text
    assert calls == []
    conn = sqlite3.connect(main.DB_PATH)
    conn.execute("DELETE FROM source_registry WHERE source_id='google_trends_rss'")
    conn.commit()
    before = conn.execute("SELECT * FROM source_registry ORDER BY source_id").fetchall()
    conn.close()
    response = client.get("/sources")
    assert response.status_code == 200
    assert "Google Trends RSS đã triển khai" in response.text
    assert "planned/chưa kết nối" in response.text
    assert "Chưa scrape, chưa nối thật" not in response.text
    conn = sqlite3.connect(main.DB_PATH)
    after = conn.execute("SELECT * FROM source_registry ORDER BY source_id").fetchall()
    conn.close()
    assert after == before
    assert all(row[0] != "google_trends_rss" for row in after)


def _recordable_result(source_id, fetched_at=T0):
    result = flow.fetch_trends(opener=lambda url: RSS, fetched_at=fetched_at)
    result["_provenance"]["source_id"] = source_id
    return result


def test_record_trend_evidence_canonicalizes_alias_and_canonical_writes(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    alias_id = system.record_trend_evidence(_recordable_result("google_trends"))
    canonical_id = system.record_trend_evidence(
        _recordable_result("google_trends_rss", "2026-12-20T00:01:00+00:00"))
    stored = {r["evidence_id"]: r for r in rows(system)}
    assert stored[alias_id]["source_id"] == "google_trends_rss"
    assert stored[canonical_id]["source_id"] == "google_trends_rss"
    assert json.loads(stored[alias_id]["provenance_json"])["submitted_source_id"] == "google_trends"
    # Historical alias rows remain readable and are not rewritten.
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute(
        "INSERT INTO trend_evidence VALUES (?,?,?,?,?,?,?,?)",
        ("tev_legacy_alias", "google_trends", flow.TRENDS_RSS_URL, "c" * 64,
         "2026-12-20T00:02:00+00:00", "OK",
         json.dumps([{"keyword": "Áo dài"}]),
         json.dumps({"source_id": "google_trends",
                     "source_url": flow.TRENDS_RSS_URL,
                     "content_hash": "c" * 64,
                     "normalized_hash": "d" * 64,
                     "fetch_status": "OK", "data_status": "OK"})))
    conn.commit(); conn.close()
    assert system.get_trend_evidence("tev_legacy_alias")["source_id"] == "google_trends"
    assert rows(system)[-1]["source_id"] == "google_trends"


def test_evidence_integrity_rejects_wrong_url_or_hash_and_keeps_stale(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    fetched = system.refresh_trends(opener=lambda url: RSS, fetched_at=T0)
    # Stale is separate from integrity: old successful evidence remains
    # referenceable and reports STALE.
    ref = system.validate_trend_evidence_reference(
        fetched["evidence_id"], "Tết cổ truyền",
        now="2026-12-20T01:00:00+00:00")
    assert ref["freshness"] == "STALE"
    assert ref["reference_status"] == "VERIFIED"
    assert ref["verification_scope"] == (
        "STRUCTURAL_DB_FIELD_CONSISTENCY_ONLY_"
        "NO_RAW_DIGEST_RECOMPUTATION_"
        "NO_CONTENT_OR_MARKET_VERIFICATION")
    assert ref["digest_recomputed_from_raw_source"] is False
    assert ref["content_verified"] is False
    assert ref["market_verified"] is False

    def insert_bad(evidence_id, source_url, content_hash, normalized_hash,
                   prov_overrides=None, row_status="OK",
                   prov_content_hash=None, trends=None):
        provenance = {"source_id": "google_trends_rss",
                      "canonical_source_id": "google_trends_rss",
                      "source_url": source_url,
                      "content_hash": (content_hash if prov_content_hash is None
                                       else prov_content_hash),
                      "normalized_hash": normalized_hash,
                      "fetch_status": "OK", "data_status": "OK",
                      "fetched_at": T0}
        provenance.update(prov_overrides or {})
        conn = sqlite3.connect(system.adapter.db_path)
        conn.execute(
            "INSERT INTO trend_evidence VALUES (?,?,?,?,?,?,?,?)",
            (evidence_id, "google_trends_rss", source_url, content_hash,
             T0, row_status,
             json.dumps([{"keyword": "Tết cổ truyền"}]
                        if trends is None else trends),
             json.dumps(provenance)))
        conn.commit(); conn.close()

    insert_bad("tev_bad_url", "https://example.invalid/rss", "a" * 64, "b" * 64)
    with pytest.raises(ValueError, match="integrity error: source_url"):
        system.validate_trend_evidence_reference("tev_bad_url", "Tết cổ truyền")
    insert_bad("tev_bad_hash", flow.TRENDS_RSS_URL, "not-a-hash", "b" * 64)
    with pytest.raises(ValueError, match="integrity error: content_hash"):
        system.validate_trend_evidence_reference("tev_bad_hash", "Tết cổ truyền")
    insert_bad("tev_bad_normalized", flow.TRENDS_RSS_URL, "e" * 64, "nope")
    with pytest.raises(ValueError, match="integrity error: normalized_hash"):
        system.validate_trend_evidence_reference(
            "tev_bad_normalized", "Tết cổ truyền")
    insert_bad("tev_hash_mismatch", flow.TRENDS_RSS_URL, "f" * 64, "b" * 64,
               prov_content_hash="0" * 64)
    with pytest.raises(ValueError, match="integrity error: content_hash mismatch"):
        system.validate_trend_evidence_reference(
            "tev_hash_mismatch", "Tết cổ truyền")
    insert_bad("tev_fetched_mismatch", flow.TRENDS_RSS_URL, "1" * 64, "b" * 64,
               prov_overrides={"fetched_at": "2026-12-20T00:05:00+00:00"})
    with pytest.raises(ValueError, match="provenance fetched_at mismatch"):
        system.validate_trend_evidence_reference(
            "tev_fetched_mismatch", "Tết cổ truyền")
    insert_bad("tev_bad_fetch_status", flow.TRENDS_RSS_URL, "2" * 64, "b" * 64,
               prov_overrides={"fetch_status": "MAYBE"})
    with pytest.raises(ValueError, match="provenance fetch_status invalid"):
        system.validate_trend_evidence_reference(
            "tev_bad_fetch_status", "Tết cổ truyền")
    insert_bad("tev_bad_data_status", flow.TRENDS_RSS_URL, "3" * 64, "b" * 64,
               prov_overrides={"data_status": "PARTIAL"})
    with pytest.raises(ValueError, match="provenance data_status invalid"):
        system.validate_trend_evidence_reference(
            "tev_bad_data_status", "Tết cổ truyền")
    # Contradictory pair: successful fetch cannot be SOURCE_UNAVAILABLE,
    # and provenance must not contradict the row status column.
    insert_bad("tev_status_contradiction", flow.TRENDS_RSS_URL, "4" * 64, "b" * 64,
               prov_overrides={"data_status": "SOURCE_UNAVAILABLE"})
    with pytest.raises(ValueError, match="integrity error"):
        system.validate_trend_evidence_reference(
            "tev_status_contradiction", "Tết cổ truyền")
    insert_bad("tev_row_contradiction", flow.TRENDS_RSS_URL, "5" * 64, "b" * 64,
               row_status="SOURCE_UNAVAILABLE", trends=[])
    with pytest.raises(ValueError, match="row status contradiction"):
        system.validate_trend_evidence_reference(
            "tev_row_contradiction", "Tết cổ truyền")
    # Unknown row statuses are corrupt evidence, even when provenance and
    # trends otherwise look like a successful fetch.
    insert_bad("tev_unknown_row_status", flow.TRENDS_RSS_URL, "7" * 64,
               "b" * 64, row_status="PARTIAL")
    with pytest.raises(ValueError, match="row status invalid"):
        system.validate_trend_evidence_reference(
            "tev_unknown_row_status", "Tết cổ truyền")
    # SOURCE_UNAVAILABLE evidence must not carry selectable trends.
    insert_bad("tev_unavailable_with_trends", flow.TRENDS_RSS_URL, "8" * 64,
               "b" * 64, row_status="SOURCE_UNAVAILABLE")
    with pytest.raises(ValueError, match="SOURCE_UNAVAILABLE with trends"):
        system.validate_trend_evidence_reference(
            "tev_unavailable_with_trends", "Tết cổ truyền")
    # A failed fetch likewise cannot smuggle trends into evidence.
    insert_bad("tev_error_with_trends", flow.TRENDS_RSS_URL, "9" * 64,
               "b" * 64, row_status="SOURCE_UNAVAILABLE",
               prov_overrides={"fetch_status": "ERROR",
                               "data_status": "SOURCE_UNAVAILABLE"})
    with pytest.raises(ValueError, match="ERROR fetch with trends"):
        system.validate_trend_evidence_reference(
            "tev_error_with_trends", "Tết cổ truyền")
    # Valid empty success remains structurally valid (it simply has no
    # keyword to reference), including when it is stale.
    insert_bad("tev_no_matching", flow.TRENDS_RSS_URL, "d" * 64, "b" * 64,
               row_status="NO_MATCHING_TRENDS", trends=[],
               prov_overrides={"data_status": "NO_MATCHING_TRENDS"})
    no_matching = system.get_trend_evidence("tev_no_matching")
    assert system._validate_trend_evidence_integrity(
        no_matching, now="2026-12-20T01:00:00+00:00") == "STALE"
    # A valid-format digest with no raw source stored is only checked
    # for format/DB consistency; it must not claim digest verification.
    insert_bad("tev_unverifiable_digest", flow.TRENDS_RSS_URL, "6" * 64, "b" * 64)
    digest_ref = system.validate_trend_evidence_reference(
        "tev_unverifiable_digest", "Tết cổ truyền",
        now="2026-12-20T01:00:00+00:00")
    assert digest_ref["freshness"] == "STALE"
    assert "NO_RAW_DIGEST_RECOMPUTATION" in digest_ref["verification_scope"]
    assert digest_ref["digest_recomputed_from_raw_source"] is False
    assert digest_ref["content_verified"] is False
    assert digest_ref["market_verified"] is False
    # Client-supplied provenance fields in the keyword route are not an
    # input at all; validation is rebuilt from the DB record above.


def test_list_sources_is_read_only_and_alias_status_consistent(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    center = ConnectionCenter(system.adapter.db_path)
    assert center.list_sources() == []  # listing does not seed
    center.seed_sources()
    # Simulate a legacy DB whose alias row still stores planned.
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute("UPDATE source_registry SET status='planned' WHERE source_id='google_trends'")
    conn.commit()
    before = conn.execute("SELECT * FROM source_registry ORDER BY source_id").fetchall()
    conn.close()
    sources = {s["source_id"]: s for s in center.list_sources()}
    conn = sqlite3.connect(system.adapter.db_path)
    after = conn.execute("SELECT * FROM source_registry ORDER BY source_id").fetchall()
    conn.close()
    assert after == before
    alias = sources["google_trends"]
    canonical = sources["google_trends_rss"]
    assert alias["stored_status"] == "planned"
    assert alias["status"] == "compatibility_alias"
    assert alias["runtime_status"] == canonical["runtime_status"] == "NOT_TESTED"
    assert alias["implementation_status"] == canonical["implementation_status"]
    assert alias["access_status"] == canonical["access_status"]
    assert alias["freshness"] == canonical["freshness"]


def test_backup_new_manifest_missing_table_is_error_not_zero(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    ConnectionCenter(system.adapter.db_path).seed_sources()
    service = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = service.backup()
    assert info["counts_version"] == 2
    assert service.verify(info["path"])["counts_match"] is True
    # Drop a table in the backup file and refresh only the file checksum:
    # missing table must error, never be reported as count 0.
    conn = sqlite3.connect(info["path"])
    conn.execute("DROP TABLE trend_evidence")
    conn.commit(); conn.close()
    manifest_path = tmp_path / "backups" / (
        info["path"].split("/")[-1].replace(".sqlite3", ".manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    manifest["sha256"] = hashlib.sha256(
        (tmp_path / "backups" / info["path"].split("/")[-1]).read_bytes()).hexdigest()
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(BackupError, match="missing expected tables"):
        service.verify(info["path"])
