"""Fix Pack 4 (Nong): huge-int pain_fit overflow must normalize to
invalid (UNKNOWN / INCOMPLETE / BLOCKED), never raise OverflowError."""
import pytest

from app import flow
from app.automation import PolicyEngine

HUGE = 10 ** 10000


@pytest.mark.parametrize("pain_fit", [HUGE, -HUGE], ids=["huge", "neg_huge"])
def test_huge_int_pain_fit_flow_no_overflow(pain_fit):
    assert flow.valid_pain_fit(pain_fit) is None
    assert flow.pain_match_status(pain_fit) == "UNKNOWN"
    metrics = flow.product_metrics({
        "name": "x", "price": 100000, "commission_rate": 15,
        "purchase_count": 9000, "rating": 4.9, "review_count": 900,
        "shop": "S", "episode_fit": 90, "pain_fit": pain_fit,
        "data_origin": "real", "evidence_status": "VERIFIED"})
    assert metrics["pain_fit"] is None
    assert metrics["pain_match_status"] == "UNKNOWN"
    assert "pain_fit" in metrics["missing_fields"]
    scored = flow.score_product(metrics)
    assert scored["win_score"] is None
    assert scored["win_score_status"] == "INCOMPLETE"
    assert not scored["auto_filter_eligible"]
    assert scored["pain_guard"] == "pain_fit_invalid:UNKNOWN_blocked"


@pytest.mark.parametrize("pain_fit", [HUGE, -HUGE], ids=["huge", "neg_huge"])
def test_huge_int_pain_fit_automation_gate_blocked(pain_fit):
    snapshot = {"pain_fit": pain_fit, "pain_match_status": "MATCH"}
    blocked, reason, detail = PolicyEngine._pain_gate(snapshot, [])
    assert blocked
    assert reason == "pain_fit_invalid:UNKNOWN_blocked"
    assert detail["pain_fit"] == "overflow"


def test_huge_int_pain_fit_candidate_log_blocked():
    logs = [{"record_type": "product_candidate",
             "payload": {"candidate": {"pain_fit": HUGE,
                                       "pain_match_status": "MATCH"}}}]
    blocked, reason, _ = PolicyEngine._pain_gate({}, logs)
    assert blocked
    assert reason == "pain_fit_invalid:UNKNOWN_blocked"
