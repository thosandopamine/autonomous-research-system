"""Nong review fix pack (commit cd5297e): session vault, mock guard,
trend hard cap/gambling block, full episode entities, product candidate
approval, durable trend evidence."""
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app import flow
from app.auth import OwnerAuth
from app.automation import PolicyEngine
from app.engine import ResearchSystem
from app.models import DataLayer, EntityType, ResearchLog
from app.session_vault import OFFICIAL_MECHANISM, ProviderSessionManager

RSS_MANY = """<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
""" + "".join(
    f"<item><title>Quà tặng đẹp {i}</title>"
    f"<ht:approx_traffic>{i}0K+</ht:approx_traffic></item>"
    for i in range(10)) + "</channel></rss>"


def _principal(system, username="kao"):
    owner = OwnerAuth(system.adapter.db_path)
    if not owner.is_setup():
        owner.setup_owner(username, "mat-khau-dai")
    session = owner.login(username, "mat-khau-dai")
    return owner.authenticate_principal(
        session["session_token"], session["csrf_token"], require_csrf=True)


# -- P1 trends ---------------------------------------------------------------
def test_fetch_trends_hard_cap_3():
    result = flow.fetch_trends(opener=lambda url: RSS_MANY, limit=10)
    assert len(result["trends"]) == 3


@pytest.mark.parametrize("kw", ["Tết cá cược", "Xổ số Tết", "Kèo nhà cái Tết",
                                "Soi cầu tết cổ truyền"])
def test_gambling_hard_block_before_cultural_exception(kw):
    verdict = flow.classify_trend(kw)
    assert verdict["keep"] is False
    assert verdict["filter_reason"] == "excluded:gambling_hard_block"
    assert flow.classify_trend("Tết cổ truyền")["keep"] is True


def test_trend_evidence_durable(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    result = system.fetch_and_record_trends(opener=lambda url: RSS_MANY)
    assert result["evidence_id"]
    conn = sqlite3.connect(system.adapter.db_path)
    row = conn.execute("SELECT source_url, content_hash, trends_json "
                       "FROM trend_evidence").fetchone()
    conn.close()
    assert row[0] and row[1] and "Quà tặng" in row[2]
    # Main-table rows still carry no source link.
    assert all("source_url" not in t
               for t in flow.public_trend_rows(result))


# -- P0 mock guard -------------------------------------------------------------
def test_mock_product_unverified_incomplete():
    for cand in flow.propose_products("Tập 1"):
        assert cand["data_origin"] == "mock"
        assert cand["evidence_status"] == "UNVERIFIED"
        assert cand["win_score"] is None
        assert cand["win_score_status"] == "INCOMPLETE"
        assert cand["auto_filter_eligible"] is False


def test_mock_blocks_auto_approve_and_auto_execute(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    series = system.start_from_keyword("Tết")
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        "series", {"min_score": 0, "min_evidence_count": 1},
        auto_approve=True, auto_run=True)
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_approve", "auto_run"], mode="live")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert result["snapshot"]["approval_status"] == "pending"
    assert "mock_data_blocked" in result["evaluations"][0]["reason"]
    assert not system.store.list_snapshots(EntityType.EPISODE)
    # Even after human approval, auto-execute stays blocked on mock.
    system.decide("user", EntityType.SERIES, series["id"], "approved")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series["id"])
    assert "auto_run" not in result["evaluations"][0]["action"]
    assert not system.store.list_snapshots(EntityType.EPISODE)


def test_real_data_still_auto_approves(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    series_id = system.create_series("Real series")
    system.store.commit_log_and_snapshot(ResearchLog(
        entity_type=EntityType.SERIES, entity_id=series_id,
        data_layer=DataLayer.RAW_SOURCE, record_type="claude_research_result",
        payload={"snapshot": {"score": 90, "evidence_count": 3,
                              "workflow_status": "waiting_approval"}},
        dedupe_key=f"real:{series_id}", module="claude",
        source="official_api", data_origin="official_api"))
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        "series", {"min_score": 0, "min_evidence_count": 1},
        auto_approve=True)
    engine.authorize(policy["policy_id"], principal=_principal(system),
                     scopes=["auto_approve"], mode="live")
    result = engine.evaluate_and_act(system, EntityType.SERIES, series_id)
    assert result["snapshot"]["approval_status"] == "approved"


# -- P1 episode entities + product candidate approval -------------------------
def test_full_episode_plan_and_product_candidates(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    series = system.start_from_keyword("Tết")
    system.decide("user", EntityType.SERIES, series["id"], "approved")
    out = system.continue_after_series_approval(series["id"])
    assert len(out["episodes"]) == 5
    assert len(system.store.list_snapshots(EntityType.EPISODE)) == 5
    assert len(out["products"]) == 2
    # Idempotent rerun: no duplicates.
    system.continue_after_series_approval(series["id"])
    assert len(system.store.list_snapshots(EntityType.EPISODE)) == 5
    assert len(system.store.list_snapshots(EntityType.PRODUCT)) == 2
    # Candidate approval attaches a DECISION.
    product_id = out["products"][0]["id"]
    system.decide("user", EntityType.PRODUCT, product_id, "approved")
    decisions = system.adapter.list_decisions("product", product_id)
    assert decisions and decisions[-1]["decision"] == "approved"
    cand_logs = [r for r in system.store.list_logs(
        EntityType.PRODUCT, product_id)
        if r["record_type"] == "product_candidate"]
    assert cand_logs and cand_logs[0]["data_origin"] == "mock"


# -- P0 session vault -----------------------------------------------------------
def _manager(tmp_path, **kw):
    system = ResearchSystem.from_data_dir(tmp_path)
    return system, ProviderSessionManager(system.adapter.db_path, **kw)


def test_session_vault_encrypted_persistent_isolated(tmp_path):
    system, mgr = _manager(tmp_path)
    mgr.complete_official_auth("kao", "claude", verifier=lambda: {"access_token": "tok-secret-123", "refresh_token": "ref-456"})
    mgr.complete_official_auth("guest", "claude", verifier=lambda: {"access_token": "tok-guest-789"})
    raw = sqlite3.connect(system.adapter.db_path).execute(
        "SELECT access_token_enc FROM provider_sessions "
        "WHERE user_id='kao'").fetchone()[0]
    assert "tok-secret-123" not in raw and raw.startswith("v2:")
    # Persistence: a fresh manager instance reads the same session.
    mgr2 = ProviderSessionManager(system.adapter.db_path)
    assert mgr2.get_access_token("kao", "claude") == "tok-secret-123"
    assert mgr2.status("kao", "claude")["status"] == "CONNECTED"
    assert "tok" not in str(mgr2.status("kao", "claude"))
    # Isolation: logout one user/provider leaves the other untouched.
    mgr2.logout("kao", "claude")
    assert mgr2.get_access_token("kao", "claude") is None
    assert mgr2.get_access_token("guest", "claude") == "tok-guest-789"


def test_session_refresh_revoke_expiry(tmp_path):
    past = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    calls = []
    system, mgr = _manager(
        tmp_path,
        refresher=lambda rt: {"access_token": "tok-fresh",
                              "expires_at": (datetime.now(timezone.utc)
                                             + timedelta(hours=1)).isoformat()},
        revoker=lambda tok: calls.append(tok))
    mgr.complete_official_auth("kao", "claude", verifier=lambda: {"access_token": "tok-old", "refresh_token": "ref-old", "expires_at": past})
    assert mgr.get_access_token("kao", "claude") == "tok-fresh"
    mgr.revoke("kao", "claude")
    assert calls == ["tok-fresh"]
    assert mgr.status("kao", "claude")["status"] == "REVOKED"
    assert mgr.get_access_token("kao", "claude") is None
    # Expired with no official refresher: honest REAUTH_REQUIRED.
    mgr2 = ProviderSessionManager(system.adapter.db_path)
    mgr2.complete_official_auth("kao", "muse", verifier=lambda: {"access_token": "tok-muse-x", "expires_at": past})
    assert mgr2.status("kao", "muse")["status"] == "REAUTH_REQUIRED"
    assert mgr2.get_access_token("kao", "muse") is None


def test_official_mechanism_limitation_documented():
    for provider in ("muse", "claude"):
        mech = OFFICIAL_MECHANISM[provider]
        assert mech["app_managed_web_session"] is False
        assert "không" in mech["limitation"]
