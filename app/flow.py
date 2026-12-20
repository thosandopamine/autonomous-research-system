"""Káo flow + Nong P0: trends -> keyword -> Series -> Episodes ->
Character -> winning Products (Sheet) -> Content. Minimal, sheet-like,
no source links in main tables (provenance internal), never fabricate:
missing data is INSUFFICIENT_DATA / INCOMPLETE, never invented.
Research proposals are MOCK until Phase 3/4, except Google Trends RSS
(public, no login)."""
from __future__ import annotations

import hashlib
import math
import re
import socket
import unicodedata
import urllib.error
import urllib.request
from datetime import datetime, timezone
import xml.etree.ElementTree as ET

from .models import canonical_hash, new_id, now_iso

INSUFFICIENT = "INSUFFICIENT_DATA"
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=VN"
TRENDS_SOURCE_ID = "google_trends_rss"
TRENDS_SOURCE_ALIAS = "google_trends"
TRENDS_SOURCE_IDS = (TRENDS_SOURCE_ID, TRENDS_SOURCE_ALIAS)
# Shared write canonicalization: the legacy family/alias ID is readable
# in historical evidence, but every new evidence write uses canonical.
TRENDS_SOURCE_ID_MAP = {
    TRENDS_SOURCE_ID: TRENDS_SOURCE_ID,
    TRENDS_SOURCE_ALIAS: TRENDS_SOURCE_ID,
}


def canonical_trends_source_id(source_id: str | None) -> str | None:
    return TRENDS_SOURCE_ID_MAP.get(source_id or "")
TRENDS_TTL_SECONDS = 30 * 60
WIN_SCORE_VERSION = "win-score-v1"
WIN_WEIGHTS = {"commercial_performance": 30, "rating_reviews": 20,
               "episode_fit": 25, "commission_potential": 15,
               "data_reliability": 10}
AUTO_MODES = ("AUTO_APPROVE", "AUTO_EXECUTE", "MANUAL_REVIEW")
# Viewer-pain analysis: every Episode carries ONE main pain, the viewer's
# desire, and the resolution angle. A winning product must match that
# pain (pain_fit >= threshold) or it can never be auto-eligible.
PAIN_FIELDS = ("main_pain", "viewer_desire", "resolution_angle")
PAIN_FIT_THRESHOLD = 70


def normalize_audience_pain(raw: dict | None,
                            data_origin: str = "mock") -> dict:
    """Normalize viewer-pain analysis without inventing fields.

    Missing pain/desire/angle stay None (UI shows "— thiếu") and are
    listed in missing_fields; mock pain is UNVERIFIED, never VERIFIED.
    """
    raw = raw or {}
    origin = raw.get("data_origin", data_origin)
    out = {f: (raw.get(f) or None) for f in PAIN_FIELDS}
    missing = [f for f in PAIN_FIELDS if out[f] is None]
    out.update({
        "missing_fields": missing,
        "pain_status": INSUFFICIENT if missing else "COMPLETE",
        "pain_evidence_status": (
            "UNVERIFIED" if origin == "mock"
            else raw.get("pain_evidence_status", INSUFFICIENT)),
        "data_origin": origin,
    })
    return out


def valid_pain_fit(pain_fit) -> float | None:
    """pain_fit domain: finite int/float in [0, 100], never bool/str."""
    if isinstance(pain_fit, bool) or not isinstance(pain_fit, (int, float)):
        return None
    try:
        value = float(pain_fit)
    except OverflowError:
        # Huge int (e.g. 10**10000): invalid domain value, not a crash.
        return None
    if not math.isfinite(value) or not 0 <= value <= 100:
        return None
    return value


def pain_match_status(pain_fit) -> str:
    if pain_fit is None:
        return INSUFFICIENT
    value = valid_pain_fit(pain_fit)
    if value is None:
        return "UNKNOWN"
    return "MATCH" if value >= PAIN_FIT_THRESHOLD else "MISMATCH"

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
    # Hard block gambling/betting BEFORE any cultural exception:
    # "Tết cá cược" / "xổ số Tết" must never slip through as cultural.
    if any(w in kw for w in _BLOCK["gambling"]):
        return {"keep": False, "filter_reason": "excluded:gambling_hard_block",
                "commercial_relevance": 0}
    cultural = any(c in kw for c in _CULTURAL)
    if not cultural:
        for reason, words in _BLOCK.items():
            if reason == "gambling":
                continue
            if any(w in kw for w in words):
                return {"keep": False, "filter_reason": f"excluded:{reason}",
                        "commercial_relevance": 0}
    relevance = 80 if cultural else 60 if any(
        c in kw for c in _COMMERCIAL) else 40
    return {"keep": True,
            "filter_reason": "cultural_exception" if cultural else "kept",
            "commercial_relevance": relevance}



def parse_iso_datetime(value) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed


def trend_freshness(fetched_at, now=None) -> str:
    fetched = parse_iso_datetime(fetched_at)
    if fetched is None:
        return "UNKNOWN"
    current = parse_iso_datetime(now) if now is not None else datetime.now(timezone.utc)
    if current is None:
        return "UNKNOWN"
    age = (current - fetched).total_seconds()
    return "FRESH" if 0 <= age <= TRENDS_TTL_SECONDS else "STALE"


def _fetch_error_category(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return "http"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, ET.ParseError):
        return "xml"
    if isinstance(exc, urllib.error.URLError):
        return "timeout" if isinstance(getattr(exc, "reason", None), (TimeoutError, socket.timeout)) else "network"
    return "network"


def parse_trends_rss(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    ns = {"ht": "https://trends.google.com/trending/rss"}
    items = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        if not title:
            continue
        traffic = item.findtext("ht:approx_traffic", "", ns).strip()
        items.append({
            "keyword": title, "trend_metric": traffic or None,
            "trend_direction": "rising",
            "published_at": (item.findtext("pubDate") or "").strip(),
            "link": (item.findtext("link") or "").strip(),
            "description": (item.findtext("description") or "").strip(),
            "picture": (item.findtext("ht:picture") or "").strip(),
            "picture_source": (item.findtext(
                "ht:picture_source", "", ns) or "").strip(),
            "news": [{
                "title": (n.findtext("ht:news_item_title", "", ns) or "").strip(),
                "url": (n.findtext("ht:news_item_url", "", ns) or "").strip(),
                "source": (n.findtext(
                    "ht:news_item_source", "", ns) or "").strip(),
            } for n in item.findall("ht:news_item", ns)],
        })
    return items


MAX_TRENDS = 3


def fetch_trends(opener=None, limit: int = 3, fetched_at: str | None = None) -> dict:
    """Fetch/filter Google Trends RSS, hard-capped at MAX_TRENDS.

    Status contract: fetch_status OK/ERROR; data_status
    OK/NO_MATCHING_TRENDS/SOURCE_UNAVAILABLE. Provenance and hashes
    are internal. Failures never fabricate trends or success.
    """
    limit = max(0, min(int(limit), MAX_TRENDS))
    fetched_at = fetched_at or now_iso()
    try:
        if opener is None:
            req = urllib.request.Request(
                TRENDS_RSS_URL, headers={"User-Agent": "ARS/1.0"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw_bytes = resp.read()
        else:
            opened = opener(TRENDS_RSS_URL)
            raw_bytes = opened if isinstance(opened, bytes) \
                else str(opened).encode("utf-8")
        raw = parse_trends_rss(raw_bytes.decode("utf-8", "replace"))
    except Exception as exc:
        category = _fetch_error_category(exc)
        provenance = {
            "source_id": TRENDS_SOURCE_ID,
            "canonical_source_id": TRENDS_SOURCE_ID,
            "source_alias": TRENDS_SOURCE_ALIAS,
            "source_url": TRENDS_RSS_URL,
            "implementation_status": "IMPLEMENTED",
            "access_status": "PUBLIC_NO_LOGIN",
            "runtime_status": "SOURCE_UNAVAILABLE",
            "fetch_status": "ERROR", "data_status": "SOURCE_UNAVAILABLE",
            "freshness": "UNKNOWN", "error_category": category,
            "error_type": type(exc).__name__, "fetched_at": fetched_at,
            "content_hash": hashlib.sha256(b"").hexdigest(),
            "normalized_hash": canonical_hash([]),
            "raw_item_count": 0, "kept_count": 0, "filtered_count": 0}
        return {"status": "SOURCE_UNAVAILABLE", "trends": [],
                "fetch_status": "ERROR",
                "data_status": "SOURCE_UNAVAILABLE",
                "runtime_status": "SOURCE_UNAVAILABLE",
                "freshness": "UNKNOWN",
                "reason": f"source_unavailable:{category}",
                "error_category": category,
                "error_type": type(exc).__name__,
                "fetched_at": fetched_at, "_provenance": provenance}
    trends, seen, filtered = [], set(), 0
    for item in raw:
        norm = normalize_keyword(item["keyword"])
        if norm in seen:
            filtered += 1
            continue
        seen.add(norm)
        verdict = classify_trend(item["keyword"])
        if not verdict["keep"] or len(trends) >= limit:
            filtered += 1
            continue
        trends.append({
            "trend_id": new_id("trend"), "keyword": item["keyword"],
            "keyword_normalized": norm,
            "trend_metric": item["trend_metric"],
            "trend_direction": item["trend_direction"],
            "published_at": item.get("published_at", ""),
            "commercial_relevance": verdict["commercial_relevance"],
            # A fetched metric is recorded, not content/market verified.
            # VERIFIED is reserved for DB evidence-record integrity.
            "evidence_status": "RECORDED" if item["trend_metric"] else INSUFFICIENT,
            "filter_reason": verdict["filter_reason"],
            "data_origin": TRENDS_SOURCE_ID})
    data_status = "OK" if trends else "NO_MATCHING_TRENDS"
    provenance = {
        "source_id": TRENDS_SOURCE_ID,
        "canonical_source_id": TRENDS_SOURCE_ID,
        "source_alias": TRENDS_SOURCE_ALIAS,
        "source_url": TRENDS_RSS_URL,
        "implementation_status": "IMPLEMENTED",
        "access_status": "PUBLIC_NO_LOGIN", "runtime_status": "OK",
        "fetch_status": "OK", "data_status": data_status,
        "freshness": trend_freshness(fetched_at),
        "content_hash": hashlib.sha256(raw_bytes).hexdigest(),
        "normalized_hash": canonical_hash(raw),
        "raw_item_count": len(raw), "kept_count": len(trends),
        "filtered_count": filtered, "fetched_at": fetched_at}
    return {"status": data_status, "trends": trends,
            "fetch_status": "OK", "data_status": data_status,
            "runtime_status": "OK",
            "freshness": provenance["freshness"],
            "reason": "" if trends else "no_commercial_trends_after_filter",
            "fetched_at": fetched_at, "_raw_items": raw,
            "_provenance": provenance}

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
              "review_count", "shop", "episode_fit", "pain_fit"]
    pain_fit = valid_pain_fit(raw.get("pain_fit"))
    present = [f for f in fields if raw.get(f) is not None
               and (f != "pain_fit" or pain_fit is not None)]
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
        # Winning product must match the Episode's main viewer pain.
        "pain_fit": pain_fit,
        "addressed_pain": raw.get("addressed_pain"),
        "pain_match_status": pain_match_status(raw.get("pain_fit")),
        "pain_match_reason": raw.get("pain_match_reason"),
        "data_completeness": round(100 * len(present) / len(fields)),
        "missing_fields": [f for f in fields if f not in present],
        # Mock data can never claim VERIFIED evidence.
        "evidence_status": ("UNVERIFIED" if raw.get("data_origin", "mock") == "mock"
                            else raw.get("evidence_status", INSUFFICIENT)),
        "data_origin": raw.get("data_origin", "mock"),
    }


def score_product(metrics: dict) -> dict:
    if metrics.get("data_origin") == "mock":
        # Mock Win Score is always INCOMPLETE and never auto-eligible,
        # however complete the invented numbers look.
        scored = compute_win_score({})
        scored["missing_components"] = list(WIN_WEIGHTS)
        scored["mock_guard"] = "mock_data_never_auto_eligible"
        scored["pain_match_status"] = (
            "UNKNOWN" if metrics.get("pain_match_status") == "UNKNOWN"
            else pain_match_status(metrics.get("pain_fit")))
        return scored
    def scaled(value, cap):
        return None if value is None else min(100.0, 100 * value / cap)
    rating = metrics.get("rating")
    reviews = metrics.get("review_count")
    scored = compute_win_score({
        "commercial_performance": scaled(metrics.get("purchase_count"), 10000),
        "rating_reviews": (None if rating is None or reviews is None
                           else rating / 5 * 70 + scaled(reviews, 1000) * .3),
        "episode_fit": metrics.get("episode_fit"),
        "commission_potential": scaled(metrics.get("commission_rate"), 20),
        "data_reliability": (metrics["data_completeness"]
                             if metrics["evidence_status"] == "VERIFIED"
                             else None),
    })
    # Pain gate: no pain_fit data, or product does not solve the
    # Episode's main viewer pain -> never a winning/auto product.
    status = pain_match_status(metrics.get("pain_fit"))
    if status == INSUFFICIENT and metrics.get("pain_match_status") == "UNKNOWN":
        status = "UNKNOWN"  # invalid value was normalized to None upstream
    scored["pain_match_status"] = status
    if status != "MATCH":
        scored["win_score"] = None
        scored["win_score_status"] = "INCOMPLETE"
        scored["auto_filter_eligible"] = False
        if "pain_fit" not in scored["missing_components"]:
            scored["missing_components"] = [
                *scored["missing_components"], "pain_fit"]
        scored["pain_guard"] = (
            "pain_fit_missing" if status == INSUFFICIENT
            else "pain_fit_invalid:UNKNOWN_blocked" if status == "UNKNOWN"
            else "pain_mismatch_below_threshold")
    return scored


# -- Mock proposals (labelled MOCK; fact/idea/claim separated) --------------
def propose_series(keyword: str) -> list[dict]:
    kw = normalize_keyword(keyword)
    titles = ([f"{keyword} cổ truyền", f"{keyword} xưa",
               f"{keyword} nhà mình"] if "tết" in kw else
              [f"{keyword} từ A đến Z", f"{keyword} xưa và nay",
               f"{keyword} nhà mình"])
    return [{
        # Stable deterministic ID per (keyword, title): re-proposing
        # the same keyword yields the same proposal IDs.
        "proposal_id": "prop_" + canonical_hash(
            {"keyword": kw, "title": t})[:16],
        "keyword_original": keyword, "keyword_normalized": kw,
        "title": t, "target_audience": "[MOCK] khán giả quan tâm văn hóa/đời sống",
        # Series-level viewer pain; each Episode narrows it to one pain.
        "audience_pain": normalize_audience_pain({
            "main_pain": "[MOCK] không biết bắt đầu chuẩn bị từ đâu, sợ thiếu sót",
            "viewer_desire": "[MOCK] có lộ trình rõ ràng, làm đúng mà không tốn kém",
            "resolution_angle": "[MOCK] chia nhỏ theo từng tập, mỗi tập giải quyết một nỗi đau"}),
        "editorial_angle": "[MOCK] kể chuyện gần gũi, thông tin hữu ích",
        "editorial_score_components": {"culture": 80, "storytelling": 75,
                                       "information": 70},
        "editorial_score": 75, "cultural_risk": "cần kiểm chứng phong tục",
        "commercial_fit": 60, "decision_status": "pending",
        "research_facts": [], "creative_ideas": [f"[MOCK] ý tưởng {t}"],
        "cultural_claims": [{"claim": "[MOCK] phong tục liên quan",
                             "verification_status": "UNVERIFIED"}],
        "data_origin": "mock"} for t in titles]


_EPISODE_PAIN = [
    ("sợ làm sai phong tục, bị người lớn nhắc",
     "hiểu đúng ý nghĩa và cách làm gọn nhẹ",
     "giải thích nguồn gốc + checklist làm đúng"),
    ("không biết tổ chức hoạt động sao cho cả nhà cùng vui",
     "có lịch trình đơn giản, ai cũng tham gia được",
     "gợi ý hoạt động theo độ tuổi/ngân sách"),
    ("xa nhà, nhớ không khí sum họp",
     "cảm thấy gần gũi, có cách kết nối từ xa",
     "câu chuyện thật + cách tạo khoảnh khắc chung"),
    ("nấu món truyền thống hay hỏng, tốn thời gian",
     "nấu ngon lần đầu, nguyên liệu dễ kiếm",
     "công thức rút gọn, lỗi thường gặp và cách cứu"),
    ("chuẩn bị/trang trí tốn kém mà vẫn rối",
     "nhà đẹp gọn với ngân sách rõ ràng",
     "phân bổ ngân sách + món ưu tiên đáng mua"),
]


def propose_episodes(series_title: str) -> list[dict]:
    topics = ["Phong tục nổi bật", "Hoạt động ngày lễ",
              "Câu chuyện gia đình", "Món ngon truyền thống",
              "Chuẩn bị và trang trí"]
    out = []
    for i, topic in enumerate(topics):
        pain, desire, angle = _EPISODE_PAIN[i]
        out.append({
            "episode_no": i + 1, "title": f"{series_title} — {topic}",
            "topic": topic, "editorial_score": 70 + i,
            # ONE main viewer pain per episode (mock, unverified).
            "audience_pain": normalize_audience_pain({
                "main_pain": f"[MOCK] {pain}",
                "viewer_desire": f"[MOCK] {desire}",
                "resolution_angle": f"[MOCK] {angle}"}),
            "cultural_claims": [{"claim": f"[MOCK] {topic}",
                                 "verification_status": "UNVERIFIED"}],
            "data_origin": "mock"})
    return out


def propose_character(series_title: str) -> dict:
    return {"name": "[MOCK] Bé Vịt Cạp Cạp", "series": series_title,
            "personality": "tò mò, dễ thương, hỏi thay khán giả",
            "role": "dẫn chuyện xuyên suốt, gắn sản phẩm tự nhiên",
            "visual_notes": "[MOCK] vịt vàng pastel", "data_origin": "mock"}


def propose_products(episode_title: str,
                     episode: dict | None = None) -> list[dict]:
    """Mock candidates; missing metrics stay missing (no fabrication).

    A winning product must match the Episode's main viewer pain:
    candidates carry pain_fit/addressed_pain, and without pain data
    pain_fit stays missing (never invented)."""
    pain = normalize_audience_pain(
        (episode or {}).get("audience_pain"),
        data_origin=(episode or {}).get("data_origin", "mock"))
    has_pain = pain["main_pain"] is not None
    raws = [
        {"name": f"[MOCK] Sản phẩm gắn {episode_title}", "price": 199000,
         "commission_rate": 12, "purchase_count": 5200, "rating": 4.8,
         "review_count": 860, "shop": "[MOCK] Shop A", "episode_fit": 85,
         "pain_fit": 85 if has_pain else None,
         "addressed_pain": pain["main_pain"],
         "pain_match_reason": ("[MOCK] giải quyết trực tiếp nỗi đau tập"
                               if has_pain else None),
         "evidence_status": "UNVERIFIED"},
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
    pain = normalize_audience_pain(
        episode.get("audience_pain"),
        data_origin=episode.get("data_origin", "mock"))
    return {
        "series_title": series.get("title"), "episode_title": episode.get("title"),
        "product_name": product.get("name") if product else None,
        # Content is built around the Episode's viewer pain; missing
        # pain data stays missing instead of being invented.
        "audience_pain": pain,
        "main_pain": pain["main_pain"],
        "viewer_desire": pain["viewer_desire"],
        "resolution_angle": pain["resolution_angle"],
        "pain_evidence_status": pain["pain_evidence_status"],
        "product_pain_fit": product.get("pain_fit") if product else None,
        "product_pain_match_status": (
            product.get("pain_match_status") if product else None),
        "outline": ["Hook 3 giây chạm nỗi đau người xem",
                    "Mong muốn người xem + câu chuyện chính",
                    "Góc giải quyết nỗi đau",
                    "Sản phẩm khớp nỗi đau (nếu có) giữa nội dung",
                    "Kết + CTA"],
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
        if field == "q":
            needle = normalize_keyword(str(minimum))
            out = [r for r in out if needle in normalize_keyword(
                " ".join(str(v) for v in r.values() if v is not None))]
        elif isinstance(minimum, str):
            out = [r for r in out if str(r.get(field)) == minimum]
        else:
            out = [r for r in out if isinstance(r.get(field), (int, float))
                   and not isinstance(r.get(field), bool)
                   and r[field] >= minimum]
    if sort_by:
        out.sort(key=lambda r: (r.get(sort_by) is not None,
                                r.get(sort_by) if isinstance(
                                    r.get(sort_by), (int, float)) else 0,
                                str(r.get(sort_by) or "")),
                 reverse=descending)
    return out
