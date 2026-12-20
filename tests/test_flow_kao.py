import pytest
from app import flow
from app.automation import PolicyEngine
from app.connections import muse_login_entry
from app.engine import ResearchSystem
from app.models import EntityType

RSS = """<rss xmlns:ht="https://trends.google.com/trending/rss"><channel>
<item><title>Bóng đá Việt Nam</title><ht:approx_traffic>200K+</ht:approx_traffic></item>
<item><title>Xổ số miền Bắc</title><ht:approx_traffic>100K+</ht:approx_traffic></item>
<item><title>Tết cổ truyền</title><ht:approx_traffic>50K+</ht:approx_traffic></item>
<item><title>Quà tặng làm đẹp</title><ht:approx_traffic>20K+</ht:approx_traffic></item>
</channel></rss>"""

def test_trends_filtered_max3_no_fake():
    r = flow.fetch_trends(opener=lambda url: RSS)
    kws = [t["keyword"] for t in r["trends"]]
    assert kws == ["Tết cổ truyền", "Quà tặng làm đẹp"]
    assert all("source_url" not in t for t in flow.public_trend_rows(r))
    assert r["_provenance"]["source_url"]  # internal only

def test_trends_failure_insufficient():
    def boom(url): raise OSError("down")
    r = flow.fetch_trends(opener=boom)
    assert r["status"] == "SOURCE_UNAVAILABLE" and r["data_status"] == "SOURCE_UNAVAILABLE" and r["trends"] == []

def test_win_score_incomplete_not_zero():
    s = flow.compute_win_score({"commercial_performance": 50})
    assert s["win_score"] is None and s["win_score_status"] == "INCOMPLETE"
    assert not s["auto_filter_eligible"]
    full = flow.compute_win_score({k: 100 for k in flow.WIN_WEIGHTS})
    assert full["win_score"] == 100 and full["auto_filter_eligible"]

def test_product_missing_stays_missing():
    m = flow.product_metrics({"name": "x", "price": 100, "commission_rate": 10})
    assert m["purchase_count"] is None and m["rating"] is None
    assert m["commission_amount_expected"] == 10
    assert m["data_completeness"] < 100

def test_keyword_flow_and_content_gate(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    result = system.start_from_keyword("Tết")
    assert result["keyword_original"] == "Tết"
    assert result["keyword_normalized"] == "tết"
    assert result["series_proposals"][0]["cultural_claims"][0]["verification_status"] == "UNVERIFIED"
    series_id = result["id"]
    with pytest.raises(Exception):
        system.continue_after_series_approval(series_id)
    system.decide("user", EntityType.SERIES, series_id, "approved")
    out = system.continue_after_series_approval(series_id)
    ep, prod = out["episode"]["id"], out["product"]["id"]
    with pytest.raises(ValueError):
        system.build_content(series_id, ep)  # episode not approved
    system.decide("user", EntityType.EPISODE, ep, "approved")
    package = system.build_content(series_id, ep)  # product optional
    assert package["schedule"]["status"] == "PROPOSED_SCHEDULE"

def test_automation_fail_closed_incomplete(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    result = system.start_from_keyword("Tết")
    engine = PolicyEngine(tmp_path / "app.sqlite3")
    policy = engine.create_policy("product", {"min_win_score": 75,
        "min_rating": 4.5, "required_evidence_status": "VERIFIED"},
        auto_approve=True)
    ev = engine.evaluate(policy, {"win_score": None, "rating": None,
                                  "evidence_status": "INSUFFICIENT_DATA"})
    assert ev["outcome"] in ("UNKNOWN", "FAIL")

def test_muse_login_once_no_password():
    entry = muse_login_entry()
    assert entry["collects_password"] is False
    assert entry["persistent_session"] is True
    assert "cache_cleared" in entry["relogin_triggers"]

def test_sheet_rows_filter_sort():
    rows = [{"name": "a", "win_score": 80}, {"name": "b", "win_score": None},
            {"name": "c", "win_score": 90}]
    out = flow.sheet_rows(rows, sort_by="win_score", filters={"win_score": 75})
    assert [r["name"] for r in out] == ["c", "a"]
