"""Viewer-pain analysis: one main pain per Episode, desire, resolution
angle; winning product must match the Episode pain. Mock labelled,
missing stays missing."""
from app import flow
from app.engine import ResearchSystem
from app.models import EntityType


def test_series_and_episode_pain_mock_labelled():
    series = flow.propose_series("Tết")[0]
    pain = series["audience_pain"]
    assert pain["main_pain"].startswith("[MOCK]")
    assert pain["pain_evidence_status"] == "UNVERIFIED"
    episodes = flow.propose_episodes(series["title"])
    pains = [e["audience_pain"]["main_pain"] for e in episodes]
    assert len(set(pains)) == len(episodes)  # one distinct pain per episode
    for e in episodes:
        p = e["audience_pain"]
        assert p["viewer_desire"] and p["resolution_angle"]
        assert p["pain_status"] == "COMPLETE"
        assert p["pain_evidence_status"] == "UNVERIFIED"
        assert e["data_origin"] == "mock"


def test_missing_pain_stays_missing():
    pain = flow.normalize_audience_pain(None)
    assert pain["main_pain"] is None
    assert pain["viewer_desire"] is None
    assert pain["resolution_angle"] is None
    assert pain["pain_status"] == "INSUFFICIENT_DATA"
    assert set(pain["missing_fields"]) == set(flow.PAIN_FIELDS)


def test_product_must_match_episode_pain():
    episode = flow.propose_episodes("Tết cổ truyền")[0]
    cand = flow.propose_products(episode["title"], episode=episode)[0]
    assert cand["addressed_pain"] == episode["audience_pain"]["main_pain"]
    assert cand["pain_fit"] >= flow.PAIN_FIT_THRESHOLD
    assert cand["pain_match_status"] == "MATCH"
    # Mock still never auto-eligible despite pain match.
    assert cand["win_score"] is None and not cand["auto_filter_eligible"]
    # Without episode pain data, pain_fit is not invented.
    no_pain = flow.propose_products(episode["title"])[0]
    assert no_pain["pain_fit"] is None
    assert no_pain["pain_match_status"] == "INSUFFICIENT_DATA"
    assert "pain_fit" in no_pain["missing_fields"]


def test_real_product_pain_gate_blocks_win():
    base = {"name": "x", "price": 100000, "commission_rate": 15,
            "purchase_count": 9000, "rating": 4.9, "review_count": 900,
            "shop": "S", "episode_fit": 90, "data_origin": "real",
            "evidence_status": "VERIFIED"}
    ok = flow.score_product(flow.product_metrics({**base, "pain_fit": 85}))
    assert ok["win_score"] is not None and ok["auto_filter_eligible"]
    assert ok["pain_match_status"] == "MATCH"
    for pain_fit, status in ((None, "INSUFFICIENT_DATA"), (40, "MISMATCH")):
        scored = flow.score_product(
            flow.product_metrics({**base, "pain_fit": pain_fit}))
        assert scored["win_score"] is None
        assert scored["win_score_status"] == "INCOMPLETE"
        assert not scored["auto_filter_eligible"]
        assert scored["pain_match_status"] == status


def test_content_package_carries_pain(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    result = system.start_from_keyword("Tết")
    series_id = result["id"]
    system.decide("user", EntityType.SERIES, series_id, "approved")
    out = system.continue_after_series_approval(series_id)
    ep = out["episode"]["id"]
    system.decide("user", EntityType.EPISODE, ep, "approved")
    package = system.build_content(series_id, ep)
    assert package["main_pain"].startswith("[MOCK]")
    assert package["viewer_desire"] and package["resolution_angle"]
    assert package["pain_evidence_status"] == "UNVERIFIED"
    # Direct call without pain data: missing, not fabricated.
    bare = flow.build_content_package(
        {"title": "S", "approval_status": "approved"},
        {"title": "E", "approval_status": "approved"}, None)
    assert bare["main_pain"] is None
    assert bare["audience_pain"]["pain_status"] == "INSUFFICIENT_DATA"
