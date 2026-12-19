"""Káo flow + Nong P0: trends -> keyword -> Series -> Episodes ->
Character -> winning Products (Sheet) -> Content. Minimal, sheet-like,
no source links in main tables (provenance internal), never fabricate:
missing data is INSUFFICIENT_DATA / INCOMPLETE, never invented.
Research proposals are MOCK until Phase 3/4, except Google Trends RSS
(public, no login)."""
from __future__ import annotations

import re
import unicodedata
import urllib.request
import xml.etree.ElementTree as ET

from .models import canonical_hash, new_id, now_iso

INSUFFICIENT = "INSUFFICIENT_DATA"
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=VN"
WIN_SCORE_VERSION = "win-score-v1"
WIN_WEIGHTS = {"commercial_performance": 30, "rating_reviews": 20,
               "episode_fit": 25, "commission_potential": 15,
               "data_reliability": 10}
AUTO_MODES = ("AUTO_APPROVE", "AUTO_EXECUTE", "MANUAL_REVIEW")

_CULTURAL = ("tết", "tet", "trung thu", "noel", "giáng sinh", "lễ hội",
             "phong tục", "văn hóa", "truyền thống", "rằm", "giỗ tổ")
_BLOCK = {
    "sports": ("bóng đá", "v-league", "ngoại hạng", "champions league",
               "world cup", "u23", "u19", "đội tuyển", "trận đấu",
               "tỷ số", "lịch thi đấu", "tennis", "f1"),
    "gambling": ("xổ số", "xsmb", "xsmn", "xsmt", "kết quả xổ", "lô đề",
                 "cá cược", "kèo nhà cái", "soi cầu"),
    "event_news": ("tai nạn", "cháy", "sạt lở", "bão số", "động đất",
                   "bắt giữ", "khởi tố", "vụ án", "tử vong"),
    "politics": ("bầu cử", "quốc hội", "chính trị", "đảng", "nghị quyết"),
}
_COMMERCIAL = ("mua", "giá", "sale", "khuyến mãi", "quà", "trang trí",
               "thời trang", "làm đẹp", "skincare", "đồ gia dụng",
               "ẩm thực", "món", "du lịch", "check-in", "phụ kiện")


def normalize_keyword(keyword: str) -> str:
    text = unicodedata.normalize("NFC", (keyword or "").strip().lower())
    return re.sub(r"\s+", " ", text)


def classify_trend(keyword: str) -> dict:
    """Filter non-commercial noise; cultural events (Tết...) exempt."""
    kw = normalize_keyword(keyword)
    cultural = any(c in kw for c in _CULTURAL)
    if not cultural:
        for reason, words in _BLOCK.items():
            if any(w in kw for w in words):
                return {"keep": False, "filter_reason": f"excluded:{reason}",
                        "commercial_relevance": 0}
    relevance = 80 if cultural else 60 if any(
        c in kw for c in _COMMERCIAL) else 40
    return {"keep": True,
            "filter_reason": "cultural_exception" if cultural else "kept",
            "commercial_relevance": relevance}


def parse_trends_rss(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        traffic = item.findtext("ht:approx_traffic", "", ns).strip()
        items.append({"keyword": title, "trend_metric": traffic or None,
                      "trend_direction": "rising",
                      "published_at": (item.findtext("pubDate") or "").strip()})
    return items


def fetch_trends(opener=None, limit: int = 3) -> dict:
    """At most `limit` filtered trends; fewer is fine, never padded.
    Provenance (URL/hash/time) internal only, not for main tables."""
    try:
        if opener is None:
            req = urllib.request.Request(
                TRENDS_RSS_URL, headers={"User-Agent": "ARS/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                xml_text = resp.read().decode("utf-8", "replace")
        else:
            xml_text = opener(TRENDS_RSS_URL)
        raw = parse_trends_rss(xml_text)
    except Exception as exc:
        return {"status": INSUFFICIENT, "trends": [],
                "reason": f"source_unavailable:{type(exc).__name__}",
                "fetched_at": now_iso()}
    trends, seen = [], set()
    for item in raw:
        norm = normalize_keyword(item["keyword"])
        if norm in seen:
            continue
        seen.add(norm)
        verdict = classify_trend(item["keyword"])
        if not verdict["keep"]:
            continue
        trends.append({
            "trend_id": new_id("trend"), "keyword": item["keyword"],
            "keyword_normalized": norm,
            "trend_metric": item["trend_metric"],
            "trend_direction": item["trend_direction"],
            "commercial_relevance": verdict["commercial_relevance"],
            "evidence_status": "VERIFIED" if item["trend_metric"]
            else INSUFFICIENT,
            "filter_reason": verdict["filter_reason"],
            "data_origin": "google_trends_rss"})
        if len(trends) >= limit:
            break
    return {"status": "ok" if trends else INSUFFICIENT, "trends": trends,
            "reason": "" if trends else "no_commercial_trends_after_filter",
            "fetched_at": now_iso(),
            "_provenance": {"source_id": "google_trends_rss",
                            "source_url": TRENDS_RSS_URL,
                            "content_hash": canonical_hash(
                                [t["keyword"] for t in trends])}}


def public_trend_rows(result: dict) -> list[dict]:
    """Main-table rows: no source links."""
    return [{k: v for k, v in t.items() if k != "source_url"}
            for t in result.get("trends", [])]


# -- Win Score (P0: formula/version, missing != 0/average) ------------------
def compute_win_score(components: dict) -> dict:
    """components: name -> 0..100 or None when source lacks the data."""
    present, missing, total = {}, [], 0.0
    for name, weight in WIN_WEIGHTS.items():
        value = components.get(name)
        if value is None:
            missing.append(name)
        else:
            present[name] = max(0.0, min(100.0, float(value)))
            total += present[name] * weight / 100
    complete = not missing
    return {"win_score": round(total, 1) if complete else None,
            "win_score_status": "COMPLETE" if complete else "INCOMPLETE",
            "win_score_provisional": round(total, 1),
            "score_version": WIN_SCORE_VERSION,
            "score_components": present, "missing_components": missing,
            "weights": dict(WIN_WEIGHTS),
            "auto_filter_eligible": complete}


def product_metrics(raw: dict) -> dict:
    """Normalize affiliate product data without inventing fields."""
    price, rate = raw.get("price"), raw.get("commission_rate")
    fields = ["price", "commission_rate", "purchase_count", "rating",
              "review_count", "shop", "episode_fit"]
    present = [f for f in fields if raw.get(f) is not None]
    return {
        "name": raw.get("name", ""), "image": raw.get("image"),
        "price": price, "currency": raw.get("currency", "VND"),
        "commission_rate": rate,
        "commission_amount_expected": (
            round(price * rate / 100) if price is not None
            and rate is not None else None),
        "purchase_count": raw.get("purchase_count"),
        "rating": raw.get("rating"), "review_count": raw.get("review_count"),
        "shop": raw.get("shop"), "episode_fit": raw.get("episode_fit"),
        "data_completeness": round(100 * len(present) / len(fields)),
        "missing_fields": [f for f in fields if f not in present],
        "evidence_status": raw.get("evidence_status", INSUFFICIENT),
        "data_origin": raw.get("data_origin", "mock"),
    }


def score_product(metrics: dict) -> dict:
    def scaled(value, cap):
        return None if value is None else min(100.0, 100 * value / cap)
    rating = metrics.get("rating")
    reviews = metrics.get("review_count")
    return compute_win_score({
        "commercial_performance": scaled(metrics.get("purchase_count"), 10000),
        "rating_reviews": (None if rating is None or reviews is None
                           else rating / 5 * 70 + scaled(reviews, 1000) * .3),
        "episode_fit": metrics.get("episode_fit"),
        "commission_potential": scaled(metrics.get("commission_rate"), 20),
        "data_reliability": (metrics["data_completeness"]
                             if metrics["evidence_status"] == "VERIFIED"
                             else None),
    })


# -- Mock proposals (labelled MOCK; fact/idea/claim separated) --------------
def propose_series(keyword: str) -> list[dict]:
    kw = normalize_keyword(keyword)
    titles = ([f"{keyword} cổ truyền", f"{keyword} xưa",
               f"{keyword} nhà mình"] if "tết" in kw else
              [f"{keyword} từ A đến Z", f"{keyword} xưa và nay",
               f"{keyword} nhà mình"])
    return [{
        "title": t, "target_audience": "[MOCK] khán giả quan tâm văn hóa/đời sống",
        "editorial_angle": "[MOCK] kể chuyện gần gũi, thông tin hữu ích",
        "editorial_score_components": {"culture": 80, "storytelling": 75,
                                       "information": 70},
        "editorial_score": 75, "cultural_risk": "cần kiểm chứng phong tục",
        "commercial_fit": 60, "decision_status": "pending",
        "research_facts": [], "creative_ideas": [f"[MOCK] ý tưởng {t}"],
        "cultural_claims": [{"claim": "[MOCK] phong tục liên quan",
                             "verification_status": "UNVERIFIED"}],
        "data_origin": "mock"} for t in titles]


def propose_episodes(series_title: str) -> list[dict]:
    topics = ["Phong tục nổi bật", "Hoạt động ngày lễ",
              "Câu chuyện gia đình", "Món ngon truyền thống",
              "Chuẩn bị và trang trí"]
    return [{"episode_no": i + 1, "title": f"{series_title} — {topic}",
             "topic": topic, "editorial_score": 70 + i,
             "cultural_claims": [{"claim": f"[MOCK] {topic}",
                                  "verification_status": "UNVERIFIED"}],
             "data_origin": "mock"} for i, topic in enumerate(topics)]


def propose_character(series_title: str) -> dict:
    return {"name": "[MOCK] Bé Vịt Cạp Cạp", "series": series_title,
            "personality": "tò mò, dễ thương, hỏi thay khán giả",
            "role": "dẫn chuyện xuyên suốt, gắn sản phẩm tự nhiên",
            "visual_notes": "[MOCK] vịt vàng pastel", "data_origin": "mock"}


def propose_products(episode_title: str) -> list[dict]:
    """Mock candidates; missing metrics stay missing (no fabrication)."""
    raws = [
        {"name": f"[MOCK] Sản phẩm gắn {episode_title}", "price": 199000,
         "commission_rate": 12, "purchase_count": 5200, "rating": 4.8,
         "review_count": 860, "shop": "[MOCK] Shop A", "episode_fit": 85,
         "evidence_status": "VERIFIED"},
        {"name": "[MOCK] Sản phẩm thiếu dữ liệu", "price": 99000,
         "commission_rate": 20, "episode_fit": 70},
    ]
    out = []
    for raw in raws:
        metrics = product_metrics(raw)
        out.append({**metrics, **score_product(metrics),
                    "episode_title": episode_title,
                    "reason": "[MOCK] khớp nội dung tập",
                    "decision_status": "pending"})
    return out


def build_content_package(series: dict, episode: dict,
                          product: dict | None) -> dict:
    """Only from approved inputs; schedule is a proposal."""
    for label, item in (("series", series), ("episode", episode),
                        ("product", product)):
        if item is not None and item.get("approval_status") != "approved":
            raise ValueError(f"content requires approved {label}")
    return {
        "series_title": series.get("title"), "episode_title": episode.get("title"),
        "product_name": product.get("name") if product else None,
        "outline": ["Hook 3 giây", "Câu chuyện chính",
                    "Sản phẩm (nếu có) giữa nội dung", "Kết + CTA"],
        "hook": f"[MOCK] Bạn có biết về {episode.get('title')}?",
        "caption": f"[MOCK] {episode.get('title')} #capcap",
        "hashtags": ["#capcap", "#affiliate"],
        "schedule": {"status": "PROPOSED_SCHEDULE",
                     "suggested": "19:30, 2 ngày sau khi duyệt"},
        "data_origin": "mock"}


def sheet_rows(rows: list[dict], *, sort_by: str = "", descending=True,
               filters: dict | None = None) -> list[dict]:
    """Sheet-like filter/sort for the 7 tables."""
    out = list(rows)
    for field, minimum in (filters or {}).items():
        out = [r for r in out if isinstance(r.get(field), (int, float))
               and r[field] >= minimum]
    if sort_by:
        out.sort(key=lambda r: (r.get(sort_by) is not None,
                                r.get(sort_by) or 0), reverse=descending)
    return out
