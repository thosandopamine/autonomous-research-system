"""Nong round-2 findings + new requirements: every POST owner+CSRF,
Mu-confirmed evidence set, sanitized portable bundle, restore rollback,
scheduler lifecycle, Principal authorization, connection status flags,
pre-integrated public GitHub repo, aggregator Source Registry."""
import io
import json
import os
import sqlite3
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.auth import OwnerAuth, Principal
from app.automation import PolicyEngine
from app.backup import BackupError, BackupService
from app.connections import ConnectionCenter
from app.engine import ResearchSystem
from app.export_service import ExportService
from app.github_integration import PINNED_COMMIT, REPO_URL, GitHubIntegration
from app.models import DataLayer, EntityType, ResearchLog


@pytest.fixture()
def system(tmp_path):
    return ResearchSystem.from_data_dir(tmp_path / "data")


def _principal(system, username="kao"):
    auth = OwnerAuth(system.adapter.db_path)
    if not auth.is_setup():
        auth.setup_owner(username, "mat-khau-dai")
    session = auth.login(username, "mat-khau-dai")
    return auth.authenticate_principal(
        session["session_token"], session["csrf_token"], require_csrf=True)


def _reload_main(tmp_path, monkeypatch):
    monkeypatch.setenv("ARS_DATA_DIR", str(tmp_path / "ui"))
    monkeypatch.setenv("ARS_ALLOW_INSECURE_HTTP_LOCAL", "1")
    import importlib
    import app.main as main
    importlib.reload(main)
    return main


def _owner_login(client):
    client.get("/login")
    client.post("/setup-owner", data={
        "username": "kao", "password": "mat-khau-dai",
        "csrf_token": client.cookies.get("ars_preauth_csrf")})
    client.get("/login")
    client.post("/login", data={
        "username": "kao", "password": "mat-khau-dai",
        "csrf_token": client.cookies.get("ars_preauth_csrf")})
    return client.cookies.get("ars_csrf")


WRITE_ROUTES = [
    ("/keyword", {"keyword": "x"}),
    ("/run/series/ser_x", {}),
    ("/decide/series/ser_x", {"decision": "approved"}),
    ("/automation/policy", {"entity_type": "series"}),
    ("/automation/policy/pol_x/authorize", {"scope_auto_approve": "1"}),
    ("/automation/policy/pol_x/disable", {}),
    ("/automation/kill-switch", {"scope": "global", "on": "1"}),
    ("/automation/evaluate/series/ser_x", {}),
    ("/connections", {"mode": "mock"}),
    ("/connections/test", {}),
    ("/github/configure", {"secret_ref": "env:GITHUB_TOKEN"}),
    ("/github/issues", {"title": "x"}),
    ("/backup", {}),
    ("/restore", {"path": "/nonexistent"}),
    ("/logout", {}),
]


def test_every_write_post_requires_owner_and_csrf(tmp_path, monkeypatch):
    main = _reload_main(tmp_path, monkeypatch)
    client = TestClient(main.app)
    # Anonymous: every write route refused.
    for path, data in WRITE_ROUTES:
        resp = client.post(path, data=data, follow_redirects=False)
        assert resp.status_code == 200 and "Đăng nhập" in resp.text, path
    # Pre-auth CSRF: setup/login without token refused.
    assert "CSRF" in client.post(
        "/setup-owner", data={"username": "kao",
                              "password": "mat-khau-dai"}).text
    assert "CSRF" in client.post(
        "/login", data={"username": "kao",
                        "password": "mat-khau-dai"}).text
    assert not main.owner_auth.is_setup()
    csrf = _owner_login(client)
    assert csrf
    # Logged in but forged CSRF: every write route refused.
    for path, data in WRITE_ROUTES:
        resp = client.post(path, data={**data, "csrf_token": "gia"},
                           follow_redirects=False)
        assert resp.status_code == 200 and "Đăng nhập" in resp.text, path
    # Valid owner+CSRF works.
    assert client.post("/keyword", data={"keyword": "Tết",
                                         "csrf_token": csrf},
                       follow_redirects=False).status_code == 303
    assert client.post("/logout", data={"csrf_token": csrf},
                       follow_redirects=False).status_code == 303


def test_cookie_secure_on_https(tmp_path, monkeypatch):
    main = _reload_main(tmp_path, monkeypatch)
    monkeypatch.delenv("ARS_ALLOW_INSECURE_HTTP_LOCAL", raising=False)
    client = TestClient(main.app, base_url="https://testserver")
    client.get("/login")
    client.post("/setup-owner", data={
        "username": "kao", "password": "mat-khau-dai",
        "csrf_token": client.cookies.get("ars_preauth_csrf")})
    client.get("/login")
    resp = client.post("/login", data={
        "username": "kao", "password": "mat-khau-dai",
        "csrf_token": client.cookies.get("ars_preauth_csrf")},
        follow_redirects=False)
    cookies = resp.headers.get_list("set-cookie")
    session_cookie = [c for c in cookies if c.startswith("ars_session=")][0]
    assert "Secure" in session_cookie and "HttpOnly" in session_cookie


def test_mu_confirmed_evidence_set_explicit(system):
    series_id = system.create_series("Evidence")
    def log(record_type, layer, payload, parent="", dedupe=""):
        entry = ResearchLog(
            entity_type=EntityType.SERIES, entity_id=series_id,
            data_layer=layer, record_type=record_type, payload=payload,
            dedupe_key=dedupe or f"{record_type}-{parent}-{len(payload)}",
            module="test", source="test", parent_log_id=parent)
        system.store.commit_log_and_snapshot(entry)
        return entry.log_id
    raw_bad = log("claude_research_result", DataLayer.RAW_SOURCE,
                  {"snapshot": {}}, dedupe="raw-bad")
    log("mu_validation", DataLayer.ANALYSIS,
        {"validation": {"accepted": False},
         "confirmed_evidence_log_ids": [raw_bad], "snapshot": {}},
        parent=raw_bad, dedupe="val-bad")
    # Rejected round: nothing confirmed, raw does NOT enter by type alone.
    assert system.store.verified_evidence_log_ids(
        EntityType.SERIES, series_id) == []
    raw_good = log("claude_research_result", DataLayer.RAW_SOURCE,
                   {"snapshot": {}}, dedupe="raw-good")
    val_good = log("mu_validation", DataLayer.ANALYSIS,
                   {"validation": {"accepted": True},
                    "confirmed_evidence_log_ids": [raw_good],
                    "snapshot": {}},
                   parent=raw_good, dedupe="val-good")
    norm = log("mu_normalize", DataLayer.NORMALIZED, {"snapshot": {}},
               parent=raw_good, dedupe="norm-good")
    orphan = log("mu_evaluate", DataLayer.ANALYSIS, {"snapshot": {}},
                 parent=raw_bad, dedupe="eval-orphan")
    confirmed = system.store.verified_evidence_log_ids(
        EntityType.SERIES, series_id)
    assert confirmed == [raw_good, val_good, norm]
    assert raw_bad not in confirmed and orphan not in confirmed
    # DECISION may cite only the confirmed set.
    with pytest.raises(ValueError, match="Mu-confirmed"):
        system.approvals.decide_automation(
            EntityType.SERIES, series_id, "approved", policy_id="p",
            policy_version=1, policy_hash="h", authorization_id="a",
            rule_results={}, evidence_log_ids=[raw_bad])
    decided = system.approvals.decide_automation(
        EntityType.SERIES, series_id, "approved", policy_id="p",
        policy_version=1, policy_hash="h", authorization_id="a",
        rule_results={}, evidence_log_ids=confirmed)
    assert decided["approval_status"] == "approved"


def test_bundle_sanitized_portable_and_import(system, tmp_path):
    series = system.start_from_keyword("Bundle portable")
    principal = _principal(system)
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy("series", {"min_score": 0},
                                  auto_approve=True)
    engine.authorize(policy["policy_id"], principal=principal,
                     scopes=["auto_approve"])
    bundle = ExportService(system.adapter.db_path).export_bundle()
    zf = zipfile.ZipFile(io.BytesIO(bundle))
    names = set(zf.namelist())
    # Complete portable app: code, lock, runners, data, exports.
    assert {"app/main.py", "app/github_integration.py",
            "requirements.lock", "run.sh", "run.bat",
            "data/app.sqlite3", "manifest.json",
            "README-HANDOFF.md"} <= names
    manifest = json.loads(zf.read("manifest.json"))
    assert set(manifest["sanitized_tables"]) == {
        "owner_credentials", "owner_sessions", "automation_authorizations",
        "owner_login_throttle", "provider_sessions"}
    assert {f["path"] for f in manifest["files"]} == names - {"manifest.json"}
    # No credentials/sessions/grants anywhere in exports either.
    exported = json.loads(zf.read("exports/ars-export.json"))
    assert "automation_authorizations" not in exported["tables"]
    assert "connection_settings" not in exported["tables"]
    # Import into a fresh home; recipient sets up a NEW owner.
    installed = ExportService.import_bundle(bundle, tmp_path / "new-home")
    assert installed["owner_setup_required"]
    new_db = tmp_path / "new-home" / "data" / "app.sqlite3"
    conn = sqlite3.connect(new_db)
    for table in ExportService.SENSITIVE_TABLES:
        assert conn.execute(
            f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0, table
    pol = conn.execute("SELECT enabled, mode, authorization_id FROM "
                       "automation_policies").fetchone()
    assert pol == (0, "shadow", "")  # grants revoked, fail closed
    conn.close()
    recipient = ResearchSystem.from_data_dir(tmp_path / "new-home" / "data")
    assert recipient.store.get_snapshot(
        EntityType.SERIES, series["id"])["title"] == "Bundle portable"
    auth = OwnerAuth(new_db)
    assert not auth.is_setup()  # old owner gone, setup fresh
    auth.setup_owner("nguoi-nhan", "mat-khau-moi")
    assert auth.login("nguoi-nhan", "mat-khau-moi")["username"] == "nguoi-nhan"
    # Tampered bundle rejected by manifest verification.
    bad = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(bundle)) as zin, \
            zipfile.ZipFile(bad, "w") as zout:
        for name in zin.namelist():
            data = zin.read(name)
            zout.writestr(name, data + b"x" if name == "run.sh" else data)
    with pytest.raises(ValueError, match="manifest"):
        ExportService.import_bundle(bad.getvalue(), tmp_path / "bad-home")


def test_restore_rollback_on_health_and_reload_failure(system, tmp_path):
    series = system.start_from_keyword("Restore rollback")
    svc = BackupService(system.adapter.db_path, tmp_path / "backups")
    info = svc.backup()
    system.decide("user", EntityType.SERIES, series["id"], "rejected")
    # Health check fails after swap -> automatic rollback to rejected DB.
    with pytest.raises(BackupError, match="rolled back"):
        svc.restore(info["path"], before_swap=system.close_storage,
                    on_restored=system.reload_from_disk,
                    health_check=lambda: {"ok": False})
    assert system.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "rejected"
    # Reload fails once (after swap), succeeds on rollback reload.
    calls = {"n": 0}
    def flaky_reload():
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated reload failure")
        system.reload_from_disk()
    with pytest.raises(BackupError, match="rolled back"):
        svc.restore(info["path"], before_swap=system.close_storage,
                    on_restored=flaky_reload)
    assert system.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "rejected"
    # Clean restore still works afterwards.
    svc.restore(info["path"], before_swap=system.close_storage,
                on_restored=system.reload_from_disk,
                health_check=lambda: system.adapter.health_check())
    assert system.store.get_snapshot(
        EntityType.SERIES, series["id"])["approval_status"] == "pending"


def test_scheduler_lifecycle_and_overdue(system, tmp_path, monkeypatch):
    svc = BackupService(system.adapter.db_path, tmp_path / "backups")
    assert svc.backup_if_overdue(86400) is not None  # none yet -> backup
    assert svc.backup_if_overdue(86400) is None      # fresh -> skip
    assert svc.start_scheduler(3600) is True
    assert svc.start_scheduler(3600) is False        # no duplicate thread
    status = svc.scheduler_status()
    assert status["running"] and status["backup_count"] >= 1
    assert status["last_backup_at"]
    svc.stop_scheduler()
    assert not svc.scheduler_status()["running"]
    # App lifespan starts/stops the scheduler and shows status.
    main = _reload_main(tmp_path, monkeypatch)
    with TestClient(main.app) as client:
        assert main.backups.scheduler_running
        assert "Backup scheduler" in client.get("/monitor").text
    assert not main.backups.scheduler_running


def test_authorize_requires_real_principal(system):
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy("series", {"min_score": 0},
                                  auto_approve=True)
    with pytest.raises(ValueError):  # forged principal, no session
        engine.authorize(policy["policy_id"],
                         principal=Principal("kao", "0" * 64),
                         scopes=["auto_approve"])
    principal = _principal(system)
    granted = engine.authorize(policy["policy_id"], principal=principal,
                               scopes=["auto_approve"])
    assert granted["approved_by"] == "kao"
    # Revoked session can no longer authorize.
    OwnerAuth(system.adapter.db_path).revoke_all_sessions()
    policy2 = engine.create_policy("series", {"min_score": 0},
                                   auto_approve=True)
    with pytest.raises(ValueError):
        engine.authorize(policy2["policy_id"], principal=principal,
                         scopes=["auto_approve"])


def test_connection_status_flags_never_ready_unverified(system, monkeypatch):
    center = ConnectionCenter(system.adapter.db_path)
    status = center.configure("browser", "Claude")
    assert status["configured"] and not status["credential_present"]
    assert status["status"] == "needs_login"
    assert not status["authenticated"]
    assert not status["connection_test_passed"]
    assert not status["research_enabled"]
    assert status["status"] != "ready"
    tested = center.test_connection()
    assert tested["last_test_result"] == "not_connected_phase4_pending"
    assert not tested["connection_test_passed"]
    assert tested["status"] != "ready"
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-only")
    status = center.configure("api", secret_ref="env:ANTHROPIC_API_KEY")
    assert status["credential_present"] and status["status"] != "ready"
    # Even a forged 'ready' row is never displayed as ready unverified.
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute("UPDATE connection_settings SET status='ready'")
    conn.commit(); conn.close()
    assert center.status()["status"] == "configured_unverified"


def test_github_preintegrated_public_read_and_write_gate(system, monkeypatch):
    calls = []
    def fake_fetch(url, token="", method="GET", payload=None):
        calls.append((url, method, bool(token)))
        if url.endswith("/commits?per_page=5"):
            return [{"sha": PINNED_COMMIT,
                     "commit": {"message": "pinned\n\nbody",
                                "author": {"name": "Cạp Cạp",
                                           "date": "2026-12-19"}},
                     "html_url": f"{REPO_URL}/commit/{PINNED_COMMIT}"}]
        if "/issues/comments" in url:
            return [{"user": {"login": "nong"}, "body": "PASS",
                     "html_url": REPO_URL, "created_at": "2026-12-19"}]
        if "/issues?state=all" in url:
            return [{"number": 1, "title": "Review", "state": "open",
                     "html_url": REPO_URL, "user": {"login": "kao"}}]
        if "/pulls" in url:
            return [{"number": 2, "title": "Fix", "state": "open",
                     "html_url": REPO_URL, "user": {"login": "claude"}}]
        if method == "POST":
            return {"number": 3, "html_url": f"{REPO_URL}/issues/3",
                    "title": payload["title"]}
        return {"description": "ARS", "private": False}
    gh = GitHubIntegration(system.adapter.db_path, fetch=fake_fetch)
    info = gh.overview()
    assert info["repo_url"] == REPO_URL and info["online"]
    assert info["pinned_commit"] == PINNED_COMMIT
    assert info["pinned_is_latest"] and info["commits"][0]["pinned"]
    assert info["issues"][0]["title"] == "Review"
    assert info["pull_requests"][0]["title"] == "Fix"
    assert info["comments"][0]["body"] == "PASS"
    assert all(not has_token for _, _, has_token in calls)  # public read
    # Write without login/token: refused with clear reason.
    with pytest.raises(Exception, match="one-time login"):
        gh.create_issue("Việc cho Nong", "review giúp")
    with pytest.raises(Exception, match="secure-storage"):
        gh.configure_write_auth("ghp_plaintext_token")
    monkeypatch.setenv("GITHUB_TOKEN", "test-only")
    gh.configure_write_auth("env:GITHUB_TOKEN", "kao")
    created = gh.create_issue("Việc cho Nong", "review giúp")
    assert created["number"] == 3
    # Offline degrades to pinned state, never crashes.
    def offline(*a, **k):
        from app.github_integration import GitHubError
        raise GitHubError("offline")
    info = GitHubIntegration(system.adapter.db_path,
                             fetch=offline).overview()
    assert not info["online"] and info["pinned_commit"] == PINNED_COMMIT


def test_aggregator_sources_provenance_and_pending(system):
    center = ConnectionCenter(system.adapter.db_path)
    center.seed_sources()  # controlled init; list_sources is read-only
    sources = {s["source_id"]: s for s in center.list_sources()}
    for source_id in ("tiktok_creative_center", "tiktok_shop_affiliate",
                      "meta_ad_library", "accesstrade", "ecomobi"):
        assert sources[source_id]["status"] == "planned", source_id
        assert sources[source_id]["pricing"] == "free", source_id
    assert sources["tiktok_shop_affiliate"]["provenance_label"] == \
        "PLATFORM_REPORTED"
    assert sources["tiktok_shop_affiliate"]["metric_kind"] == "actual"
    assert sources["accesstrade"]["provenance_label"] == "NETWORK_REPORTED"
    for source_id in ("kalodata", "fastmoss", "socialheat", "kompa",
                      "metric_vn"):
        assert sources[source_id]["status"] == "pending_access", source_id
        assert sources[source_id]["provenance_label"] == "PROVIDER_ESTIMATE"
        assert sources[source_id]["metric_kind"] == "estimate"
