"""Nong review fixes: authorization service, hash/effective fail-closed,
evidence provenance, atomic log+projection, restore reload, quarantine
fail-closed, scope separation, Connection Center, Source Registry, bundle."""
import io
import json
import sqlite3
import threading
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.auth import AuthError, OwnerAuth
from app.automation import PolicyEngine
from app.backup import BackupService
from app.connections import ConnectionCenter, ConnectionError_
from app.engine import ResearchSystem
from app.export_service import ExportService
from app.models import DataLayer, EntityType, ResearchLog
from app.storage import VerificationError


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



def _live_policy(system, entity="series", conditions=None, **kw):
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        entity, conditions or {"min_score": 0, "min_evidence_count": 1}, **kw)
    return engine, policy


def test_authorize_requires_authenticated_identity_and_scopes(system):
    engine, policy = _live_policy(system, auto_approve=True, auto_run=True)
    with pytest.raises(ValueError):  # free-form string rejected
        engine.authorize(policy["policy_id"], approved_by="kao",
                         scopes=["auto_approve"])
    with pytest.raises(ValueError):  # no principal rejected
        engine.authorize(policy["policy_id"], scopes=["auto_approve"])
    with pytest.raises(ValueError):  # scope not enabled on policy
        engine.authorize(policy["policy_id"], principal=_principal(system),
                         scopes=["bogus"])
    granted = engine.authorize(policy["policy_id"], principal=_principal(system),
                               scopes=["auto_approve"])
    assert granted["approved_by"] == "kao"
    assert json.loads(granted["authorized_scope"]) == ["auto_approve"]
    conn = sqlite3.connect(system.adapter.db_path)
    row = conn.execute("SELECT approved_by, scopes_json FROM "
                       "automation_authorizations").fetchone()
    assert row[0] == "kao" and json.loads(row[1]) == ["auto_approve"]


def test_policy_hash_tamper_and_update_void_authorization(system):
    series = system.start_from_keyword("Hash tamper")
    engine, policy = _live_policy(system, auto_approve=True)
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_approve"])
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute("UPDATE automation_policies SET conditions_json=? "
                 "WHERE policy_id=?",
                 (json.dumps({"min_score": 999}), policy["policy_id"]))
    conn.commit(); conn.close()
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["snapshot"]["approval_status"] == "pending"
    assert "policy_hash_tampered" in result["evaluations"][0]["reason"]
    # Legit update: version+hash change, authorization voided.
    engine2, policy2 = _live_policy(system, auto_approve=True)
    engine2.authorize(policy2["policy_id"], principal=_principal(system),
                      scopes=["auto_approve"])
    updated = engine2.update_policy(policy2["policy_id"],
                                    conditions={"min_score": 10})
    assert updated["version"] == policy2["version"] + 1
    assert updated["policy_hash"] != policy2["policy_hash"]
    assert not updated["enabled"] and updated["mode"] == "shadow"
    assert updated["authorization_id"] == ""


def test_authorization_effective_window_fail_closed(system):
    series = system.start_from_keyword("Hết hạn")
    engine, policy = _live_policy(system, auto_approve=True)
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_approve"], effective_until=past)
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["snapshot"]["approval_status"] == "pending"
    assert "authorization_expired" in result["evaluations"][0]["reason"]


def test_evidence_provenance_in_automation_decision(system):
    series = system.start_from_keyword("Bằng chứng")
    engine, policy = _live_policy(system, auto_approve=True)
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_approve"])
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    # Mock guard: evidence provenance is recorded, but mock data blocks
    # the automation DECISION entirely.
    assert result["snapshot"]["approval_status"] == "pending"
    assert "mock_data_blocked" in result["evaluations"][0]["reason"]
    evidence_ids = result["evaluations"][0]["evidence_log_ids"]
    assert len(evidence_ids) >= 3
    log_types = {r["log_id"]: r["record_type"]
                 for r in system.store.list_logs()}
    assert all(log_types[i] in {"claude_research_result", "mu_validation",
                                "mu_normalize", "mu_evaluate"}
               for i in evidence_ids)


def test_scope_separation_auto_run_without_auto_approve(system):
    series = system.start_from_keyword("Chỉ auto run")
    engine, policy = _live_policy(system, auto_approve=False, auto_run=True)
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_run"])
    # Not approved yet: auto_run alone must not approve or develop.
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["snapshot"]["approval_status"] == "pending"
    assert not system.store.list_snapshots(EntityType.EPISODE)
    # Human approves; mock guard still blocks auto-execute.
    system.decide("user", EntityType.SERIES, series["id"], "approved")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert "auto_run" not in result["evaluations"][0]["action"]
    assert "mock_data_blocked" in result["evaluations"][0]["reason"]
    assert not system.store.list_snapshots(EntityType.EPISODE)


def test_atomic_log_projection_rollback(system, monkeypatch):
    series_id = system.create_series("Atomic")
    before = len(system.store.list_logs())
    log = ResearchLog(
        entity_type=EntityType.SERIES, entity_id=series_id,
        data_layer=DataLayer.ANALYSIS, record_type="atomic_probe",
        payload={"snapshot": {"summary": "should roll back"}},
        dedupe_key="atomic-probe-1", module="test", source="test")
    original = system.adapter._upsert_snapshot_locked
    def boom(*a, **k):
        raise RuntimeError("simulated crash during projection")
    monkeypatch.setattr(system.adapter, "_upsert_snapshot_locked", boom)
    with pytest.raises(RuntimeError):
        system.store.commit_log_and_snapshot(log)
    monkeypatch.setattr(system.adapter, "_upsert_snapshot_locked", original)
    assert len(system.store.list_logs()) == before  # log rolled back too
    assert system.store.get_snapshot(
        EntityType.SERIES, series_id)["summary"] != "should roll back"


def test_quarantine_write_failure_fail_closed(system, monkeypatch):
    series = system.start_from_keyword("Quarantine")
    # Forge an invalid DECISION directly in DB (bypasses store validation).
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute(
        "INSERT INTO research_log (log_id, seq, entity_type, entity_id, "
        "data_layer, record_type, dedupe_key, content_hash, created_at, "
        "payload_json) VALUES ('log_bad', 99, 'series', ?, 'DECISION', "
        "'user_decision', 'bad-decision', 'x', '2026-01-01', ?)",
        (series["id"], json.dumps({"decision": "approved", "actor": "ai",
                                   "decided_at": "2026-01-01"})))
    conn.commit(); conn.close()
    def boom(rows):
        raise RuntimeError("quarantine disk full")
    monkeypatch.setattr(system.adapter, "record_quarantine", boom)
    with pytest.raises(VerificationError, match="quarantine"):
        system.store.list_verified_logs()


def test_restore_reloads_same_system_and_scheduler(system, tmp_path):
    series = system.start_from_keyword("Restore reload")
    svc = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = svc.backup()
    system.decide("user", EntityType.SERIES, series["id"], "rejected")
    svc.restore(info["path"], on_restored=system.reload_from_disk)
    # Same ResearchSystem instance now reads the restored DB...
    assert system.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "pending"
    # ...and writes to it.
    system.decide("user", EntityType.SERIES, series["id"], "approved")
    assert system.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "approved"
    svc.start_scheduler(interval_seconds=3600)
    assert svc.scheduler_running
    svc.stop_scheduler()
    assert not svc.scheduler_running


def test_concurrent_writes_and_backup_rollback(system, tmp_path):
    series = system.start_from_keyword("Concurrent")
    errors = []
    def write(i):
        try:
            log = ResearchLog(
                entity_type=EntityType.SERIES, entity_id=series["id"],
                data_layer=DataLayer.ANALYSIS, record_type="concurrent_probe",
                payload={"i": i, "snapshot": {}},
                dedupe_key=f"concurrent-{i}", module="test", source="test")
            system.store.append_log_verified(log)
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)
    threads = [threading.Thread(target=write, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    seqs = [r["seq"] for r in system.store.list_logs(
        EntityType.SERIES, series["id"])]
    assert len(seqs) == len(set(seqs))
    # Failed restore (corrupt manifest) leaves live DB untouched.
    svc = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = svc.backup()
    manifest = json.loads(open(info["manifest_path"]).read())
    manifest["sha256"] = "0" * 64
    open(info["manifest_path"], "w").write(json.dumps(manifest))
    with pytest.raises(Exception):
        svc.restore(info["path"], on_restored=system.reload_from_disk)
    assert system.store.get_snapshot(EntityType.SERIES, series["id"])


def test_owner_auth_session_csrf(system):
    auth = OwnerAuth(system.adapter.db_path)
    assert not auth.is_setup()
    auth.setup_owner("kao", "mat-khau-dai")
    with pytest.raises(AuthError):
        auth.setup_owner("other", "mat-khau-dai")
    with pytest.raises(AuthError):
        auth.login("kao", "sai-mat-khau")
    session = auth.login("kao", "mat-khau-dai")
    assert auth.authenticate(session["session_token"],
                             session["csrf_token"], require_csrf=True) == "kao"
    with pytest.raises(AuthError):
        auth.authenticate(session["session_token"], "csrf-gia",
                          require_csrf=True)
    with pytest.raises(AuthError):
        auth.authenticate("token-gia")


def test_connection_center_modes_and_secret_ref(system, monkeypatch):
    center = ConnectionCenter(system.adapter.db_path)
    assert center.status()["mode"] == "mock"
    browser = center.configure("browser", "Claude của Káo")
    assert browser["status"] == "needs_login"
    assert not browser["credential_present"]
    assert not browser["authenticated"] and not browser["research_enabled"]
    with pytest.raises(ConnectionError_):
        center.configure("api", secret_ref="sk-ant-plaintext-key")
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    api = center.configure("api", secret_ref="env:ANTHROPIC_API_KEY")
    assert api["status"] == "needs_secret"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    assert center.status()["status"] == "configured_unverified"
    assert center.status()["credential_present"]
    # Plaintext key never stored.
    conn = sqlite3.connect(system.adapter.db_path)
    stored = conn.execute(
        "SELECT secret_ref FROM connection_settings").fetchone()[0]
    assert stored == "env:ANTHROPIC_API_KEY"


def test_source_registry_tiktok_facebook_priority(system):
    center = ConnectionCenter(system.adapter.db_path)
    center.seed_sources()  # controlled init; list_sources is read-only
    sources = center.list_sources()
    ids = [s["source_id"] for s in sources]
    assert ids[:2] == ["tiktok", "facebook"]
    assert {"google_trends", "youtube", "gdelt", "world_bank",
            "openalex"} <= set(ids)
    for s in sources:
        assert s["access_method"] and s["terms"] and s["retention"]
        assert s["status"] in ("planned", "pending_access", "implemented", "compatibility_alias")
        assert s["provenance_label"] and s["metric_kind"]


def test_export_bundle_share_app_only(system):
    system.start_from_keyword("Bundle")
    bundle = ExportService(system.adapter.db_path).export_bundle()
    zf = zipfile.ZipFile(io.BytesIO(bundle))
    names = set(zf.namelist())
    assert {"manifest.json", "README-HANDOFF.md", "data/app.sqlite3",
            "exports/ars-export.json", "exports/ars-export.xlsx"} <= names
    manifest = json.loads(zf.read("manifest.json"))
    assert manifest["secrets"].startswith("none")
    assert b"sk-ant" not in bundle


def test_ui_authorize_requires_login_and_csrf(tmp_path, monkeypatch):
    monkeypatch.setenv("ARS_DATA_DIR", str(tmp_path / "ui"))
    import importlib
    import app.main as main
    importlib.reload(main)
    client = TestClient(main.app)
    for path in ("/connections", "/sources", "/login"):
        assert client.get(path).status_code == 200, path
    assert "TikTok" in client.get("/sources").text
    policy = main.policies.create_policy(
        "series", {"min_score": 0}, auto_approve=True)
    url = f"/automation/policy/{policy['policy_id']}/authorize"
    # Anonymous impersonation attempt: refused, policy stays shadow.
    resp = client.post(url, data={"scope_auto_approve": "1"})
    assert "Đăng nhập" in resp.text or "login" in resp.text.lower()
    assert main.policies.get_policy(policy["policy_id"])["mode"] == "shadow"
    # Setup + login, then authorize with CSRF succeeds as the owner.
    csrf = _owner_login(client)
    resp = client.post(url, data={"scope_auto_approve": "1",
                                  "csrf_token": csrf},
                       follow_redirects=False)
    assert resp.status_code == 303
    granted = main.policies.get_policy(policy["policy_id"])
    assert granted["mode"] == "live" and granted["approved_by"] == "kao"
    assert client.get("/export/bundle").status_code == 200
