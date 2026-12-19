"""Architecture Freeze: SQLite sole source, backup/restore, export,
automation filters (shadow default), pastel UI routes."""
import io
import json
import sqlite3
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.automation import PolicyEngine
from app.backup import BackupError, BackupService
from app.engine import ResearchSystem
from app.export_service import ExportService
from app.models import EntityType
from app.sqlite_storage import SQLiteResearchStorageAdapter


@pytest.fixture()
def system(tmp_path):
    return ResearchSystem.from_data_dir(tmp_path / "data")

def _principal(system, username="kao"):
    from app.auth import OwnerAuth
    auth = OwnerAuth(system.adapter.db_path)
    if not auth.is_setup():
        auth.setup_owner(username, "mat-khau-dai")
    session = auth.login(username, "mat-khau-dai")
    return auth.authenticate_principal(session["session_token"],
                                       session["csrf_token"],
                                       require_csrf=True)


def _owner_login(client, username="kao", password="mat-khau-dai"):
    import os
    os.environ["ARS_ALLOW_INSECURE_HTTP_LOCAL"] = "1"  # local HTTP tests
    client.get("/login")
    client.post("/setup-owner", data={
        "username": username, "password": password,
        "csrf_token": client.cookies.get("ars_preauth_csrf")})
    client.get("/login")
    client.post("/login", data={
        "username": username, "password": password,
        "csrf_token": client.cookies.get("ars_preauth_csrf")})
    return client.cookies.get("ars_csrf")



def test_sqlite_is_default_and_keyword_flow(system):
    assert isinstance(system.adapter, SQLiteResearchStorageAdapter)
    series = system.start_from_keyword("Tết cổ truyền")
    assert series["workflow_status"] == "waiting_approval"
    assert series["approval_status"] == "pending"
    counts = system.adapter.counts()
    assert counts["series"] == 1 and counts["research_log"] >= 4
    with pytest.raises(RuntimeError):
        ResearchSystem.from_google_sheets("x", "y")


def test_append_only_triggers_and_unique(system):
    system.start_from_keyword("Phở")
    conn = sqlite3.connect(system.adapter.db_path)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE research_log SET record_type='x'")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM research_log")
    conn.rollback(); conn.close()


def test_decision_recovery_and_episode_product_links(system):
    series = system.start_from_keyword("Bánh chưng")
    system.decide("user", EntityType.SERIES, series["id"], "approved")
    developed = system.continue_after_series_approval(series["id"])
    ep, prod = developed["episode"], developed["product"]
    assert prod["id"] in ep["product_ids"]
    assert system.adapter.counts()["episode_products"] == 1
    decisions = system.adapter.list_decisions("series", series["id"])
    assert decisions[0]["actor_type"] == "human"
    restarted = ResearchSystem.from_data_dir(system.data_dir)
    assert restarted.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "approved"


def test_backup_restore_real_and_tamper_rejected(system, tmp_path):
    series = system.start_from_keyword("Áo dài")
    svc = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = svc.backup()
    assert svc.verify(info["path"])["sha256"] == info["sha256"]
    # Mutate live DB, then restore brings the snapshot back.
    system.decide("user", EntityType.SERIES, series["id"], "rejected")
    svc.restore(info["path"])
    restored = ResearchSystem.from_data_dir(system.data_dir)
    assert restored.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "pending"
    # Tampered backup is refused.
    data = bytearray(open(info["path"], "rb").read())
    data[-10] ^= 0xFF
    open(info["path"], "wb").write(data)
    with pytest.raises(BackupError):
        svc.verify(info["path"])


def test_exports_csv_excel_json_report(system):
    system.start_from_keyword("=SUM(A1:A2) Tết")
    svc = ExportService(system.adapter.db_path)
    payload = json.loads(svc.export_json())
    assert payload["schema_version"] == 4
    assert payload["tables"]["series"][0]["title"].startswith("=")
    assert payload["tables"]["research_log"][0]["payload"]
    zf = zipfile.ZipFile(io.BytesIO(svc.export_csv_zip()))
    assert "series.csv" in zf.namelist() and "decision_log.csv" in zf.namelist()
    assert "'=SUM" in zf.read("series.csv").decode("utf-8-sig")
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(svc.export_excel()))
    assert {"series", "episodes", "products", "research_log",
            "decision_log"} <= set(wb.sheetnames)
    assert wb["series"].freeze_panes == "A2"
    assert "Báo cáo" in svc.export_report().decode()


def test_automation_shadow_then_live_auto_approve(system):
    series = system.start_from_keyword("Chợ nổi")
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        "series", {"min_score": 0, "min_evidence_count": 1},
        auto_approve=True, auto_run=True)
    assert policy["mode"] == "shadow" and not policy["enabled"]
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["evaluations"][0]["outcome"] == "PASS"
    assert result["snapshot"]["approval_status"] == "pending"  # shadow: no act
    engine.authorize(policy["policy_id"], principal=_principal(system, "user"), mode="live")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["snapshot"]["approval_status"] == "approved"
    assert result["snapshot"]["approved_by"] == "policy_engine"
    decisions = system.adapter.list_decisions("series", series["id"])
    assert decisions[-1]["actor_type"] == "automation"
    assert decisions[-1]["policy_id"] == policy["policy_id"]
    # auto_run developed Episode/Product candidates
    assert system.store.list_snapshots(EntityType.EPISODE)


def test_automation_unknown_never_pass_and_kill_switch(system):
    series = system.start_from_keyword("Đèn lồng")
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        "series", {"min_editorial_score": 50}, auto_approve=True)
    engine.authorize(policy["policy_id"], principal=_principal(system), scopes=["auto_approve"], mode="live")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["evaluations"][0]["outcome"] == "UNKNOWN"
    assert result["snapshot"]["approval_status"] == "pending"
    engine.set_kill_switch("global", True)
    assert engine.kill_switch_on("series")


def test_ui_tabs_and_export_routes(tmp_path, monkeypatch):
    monkeypatch.setenv("ARS_DATA_DIR", str(tmp_path / "ui"))
    import importlib
    import app.main as main
    importlib.reload(main)
    client = TestClient(main.app)
    for path in ("/", "/series", "/episodes", "/products", "/approvals",
                 "/automation", "/export", "/monitor"):
        resp = client.get(path)
        assert resp.status_code == 200, path
        assert "Cạp Cạp" in resp.text
    # Keyword intake is owner+CSRF now: anonymous refused.
    assert "Đăng nhập" in client.post(
        "/keyword", data={"keyword": "Tết"}).text
    assert client.get("/export/json").status_code == 200
    assert client.get("/export/excel").status_code == 200
    # Backup is owner-only now: anonymous refused, owner+CSRF succeeds.
    assert "Đăng nhập" in client.post("/backup").text
    csrf = _owner_login(client)
    assert client.post(
        "/keyword", data={"keyword": "Tết", "csrf_token": csrf},
        follow_redirects=False).status_code == 303
    assert client.post(
        "/backup", data={"csrf_token": csrf},
        follow_redirects=False).status_code == 303
