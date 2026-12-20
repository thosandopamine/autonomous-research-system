"""Fix Pack 2 (Nong review 4cb0f94): Fernet vault + official-only
tokens, pain enforcement in PolicyEngine, per-proposal Series
selection with DECISION, RSS content integrity."""
import hashlib
import os
import sqlite3
import stat

import pytest

from app import flow
from app.auth import OwnerAuth
from app.automation import PolicyEngine
from app.connections import ConnectionCenter
from app.engine import ResearchSystem
from app.models import DataLayer, EntityType, ResearchLog
from app.session_vault import ProviderSessionManager, VaultError


# -- 1. Session Vault ---------------------------------------------------------
def test_vault_fernet_key_perms_and_official_only(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    mgr = ProviderSessionManager(system.adapter.db_path)
    key_path = system.adapter.db_path.parent / ".vault_key"
    assert stat.S_IMODE(key_path.stat().st_mode) == 0o600
    # Arbitrary token storage is refused: no self-marked CONNECTED.
    with pytest.raises(VaultError):
        mgr.store_session("kao", "claude", access_token="tok-x")
    with pytest.raises(VaultError):
        mgr.complete_official_auth("kao", "claude", verifier=None)
    with pytest.raises(VaultError):
        mgr.complete_official_auth("kao", "claude", verifier=lambda: {})
    with pytest.raises(VaultError):
        mgr.provision_api_key("kao", "claude", api_key="k",
                              validator=lambda k: False)
    assert mgr.status("kao", "claude")["status"] == "NOT_CONNECTED"
    # Officially validated API key stores as Fernet v2, decrypts back.
    mgr.provision_api_key("kao", "claude", api_key="sk-test-1",
                          validator=lambda k: k == "sk-test-1")
    raw = sqlite3.connect(system.adapter.db_path).execute(
        "SELECT access_token_enc FROM provider_sessions").fetchone()[0]
    assert raw.startswith("v2:") and "sk-test-1" not in raw
    assert ProviderSessionManager(
        system.adapter.db_path).get_access_token("kao", "claude") == "sk-test-1"
    # Tampered blob fails closed.
    conn = sqlite3.connect(system.adapter.db_path)
    conn.execute("UPDATE provider_sessions SET access_token_enc=?",
                 ("v2:" + raw[3:-4] + "AAAA",))
    conn.commit(); conn.close()
    with pytest.raises(VaultError):
        mgr.get_access_token("kao", "claude")


def test_connection_center_no_checkbox_and_vault_status(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    center = ConnectionCenter(system.adapter.db_path)
    status = center.configure("browser", "Claude")
    assert status["status"] == "needs_login"
    assert not status["credential_present"]
    assert "OAuth" in status["oauth_limitation"]
    sessions = center.provider_session_status("kao")
    assert sessions["claude"]["status"] == "NOT_CONNECTED"
    assert sessions["muse"]["official_mechanism"][
        "app_managed_web_session"] is False


# -- 2. Pain enforcement ------------------------------------------------------
def _product_with_candidate(system, candidate):
    pid = system.create_product(candidate.get("name", "P"))
    system.store.commit_log_and_snapshot(ResearchLog(
        entity_type=EntityType.PRODUCT, entity_id=pid,
        data_layer=DataLayer.ANALYSIS, record_type="product_candidate",
        payload={"candidate": {**candidate, "product_id": pid},
                 "data_origin": candidate.get("data_origin", "real"),
                 "snapshot": {}},
        dedupe_key=f"product-candidate:{pid}", module="flow",
        source="test"))
    system.run_product(pid)
    return pid


def _live_policy(system, tmp_path):
    auth = OwnerAuth(system.adapter.db_path)
    auth.setup_owner("kao", "mat-khau-du-dai-123")
    session = auth.login("kao", "mat-khau-du-dai-123")
    principal = auth.authenticate_principal(
        session["session_token"], session["csrf_token"], require_csrf=True)
    engine = PolicyEngine(system.adapter.db_path)
    policy = engine.create_policy(
        "product", {"min_score": 0}, auto_approve=True, auto_run=True)
    engine.authorize(policy["policy_id"], principal=principal,
                     scopes=["auto_approve", "auto_run"])
    return engine


@pytest.mark.parametrize("candidate,reason_part", [
    ({"name": "NoPain", "data_origin": "real"}, "pain_data_missing"),
    ({"name": "LowPain", "data_origin": "real", "pain_fit": 40,
      "pain_match_status": "MISMATCH"}, "pain_mismatch"),
    ({"name": "Inconsistent", "data_origin": "real", "pain_fit": 90,
      "pain_match_status": "MISMATCH"}, "pain_status_inconsistent"),
])
def test_pain_gate_blocks_auto(tmp_path, candidate, reason_part):
    system = ResearchSystem.from_data_dir(tmp_path)
    pid = _product_with_candidate(system, candidate)
    engine = _live_policy(system, tmp_path)
    result = engine.evaluate_and_act(system, EntityType.PRODUCT, pid)
    ev = result["evaluations"][0]
    assert ev["action"] == "none"
    assert reason_part in ev["reason"]
    assert result["snapshot"]["approval_status"] == "pending"


def test_pain_match_passes_pain_gate_mock_research_still_blocks(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    pid = _product_with_candidate(system, {
        "name": "PainMatch", "data_origin": "real", "pain_fit": 85,
        "pain_match_status": "MATCH"})
    engine = _live_policy(system, tmp_path)
    result = engine.evaluate_and_act(system, EntityType.PRODUCT, pid)
    ev = result["evaluations"][0]
    assert ev["pain_gate"]["pain_fit"] == 85
    # Pain gate itself passes; the separate mock-research guard still
    # blocks automation until Phase 3/4 real research lands.
    assert "pain" not in ev["reason"]
    assert ev["reason"].startswith("mock_data_blocked")


# -- 3. Series proposal selection ---------------------------------------------
def test_series_proposal_stable_id_select_decision_episodes(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    result = system.start_from_keyword("Tết")
    series_id = result["id"]
    proposals = system.list_series_proposals(series_id)
    assert len(proposals) == 3
    ids = [p["proposal_id"] for p in proposals]
    assert len(set(ids)) == 3
    # Stable: regenerating proposals for same keyword gives same IDs.
    assert [p["proposal_id"] for p in flow.propose_series("Tết")] == ids
    chosen = proposals[1]
    snap = system.select_series_proposal(series_id, chosen["proposal_id"])
    assert snap["title"] == chosen["title"]
    assert snap["approval_status"] == "approved"
    decisions = system.adapter.list_decisions("series", series_id)
    assert decisions and decisions[-1]["decision"] == "approved"
    assert system.selected_series_proposal(series_id)[
        "proposal_id"] == chosen["proposal_id"]
    # Idempotent re-select: no extra DECISION.
    system.select_series_proposal(series_id, chosen["proposal_id"])
    assert len(system.adapter.list_decisions("series", series_id)) == \
        len(decisions)
    # Episodes develop from the chosen proposal title.
    out = system.continue_after_series_approval(series_id)
    assert out["episodes"]
    assert all(e["title"].startswith(chosen["title"])
               for e in out["episodes"])
    with pytest.raises(KeyError):
        system.select_series_proposal(series_id, "prop_khong_ton_tai")


# -- 4. RSS integrity -----------------------------------------------------------
RSS = """<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>Quà Tết đẹp</title><ht:approx_traffic>10K+</ht:approx_traffic>
<pubDate>Sat, 19 Dec 2026</pubDate><link>https://example.com/a</link>
<ht:news_item><ht:news_item_title>Tin quà Tết</ht:news_item_title>
<ht:news_item_url>https://example.com/n</ht:news_item_url>
<ht:news_item_source>Báo X</ht:news_item_source></ht:news_item></item>
<item><title>Xổ số Tết</title><ht:approx_traffic>50K+</ht:approx_traffic></item>
</channel></rss>"""


def test_rss_hash_actual_content_and_normalized():
    result = flow.fetch_trends(opener=lambda url: RSS)
    prov = result["_provenance"]
    assert result["fetch_status"] == "OK"
    assert prov["content_hash"] == hashlib.sha256(
        RSS.encode()).hexdigest()
    assert prov["raw_item_count"] == 2
    assert prov["kept_count"] == 1 and prov["filtered_count"] == 1
    assert result["_raw_items"][0]["news"][0]["source"] == "Báo X"
    # Changing a filtered-out item still changes both hashes.
    changed = flow.fetch_trends(
        opener=lambda url: RSS.replace("50K+", "60K+"))
    assert changed["_provenance"]["content_hash"] != prov["content_hash"]
    assert changed["_provenance"]["normalized_hash"] != \
        prov["normalized_hash"]


def test_rss_fetch_error_status_exact():
    def boom(url):
        raise TimeoutError("slow")
    result = flow.fetch_trends(opener=boom)
    assert result["status"] == "SOURCE_UNAVAILABLE"
    assert result["fetch_status"] == "ERROR"
    assert result["error_type"] == "TimeoutError"
    assert result["trends"] == []
    assert result["_provenance"]["fetch_status"] == "ERROR"
