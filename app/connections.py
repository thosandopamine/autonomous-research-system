"""Connection Center + Source Registry (Phase 3/4 preparation).

Claude connection modes chosen by the user: Muse browser automation
(login once, then automatic), Claude API (key only via a secure-storage
reference such as ``env:ANTHROPIC_API_KEY`` or ``vault:claude`` — never
plaintext in DB/log), or mock/manual. Research is still MOCK; nothing
here connects to Claude or scrapes any source yet.

Source Registry prioritizes TikTok/Facebook for affiliate + content,
alongside Google Trends / YouTube / GDELT / World Bank / OpenAlex.
Each source declares access method, API status, terms and retention;
connectors are only built after access rights are confirmed.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
from pathlib import Path

from .flow import TRENDS_SOURCE_ALIAS, TRENDS_SOURCE_ID, trend_freshness
from .models import now_iso
from .session_vault import OFFICIAL_MECHANISM, ProviderSessionManager

CONNECTION_MODES = ("mock", "manual", "browser", "api")
_SECRET_REF_RE = re.compile(r"^(env|vault):[A-Za-z0-9_.\-]{2,64}$")

# priority: lower runs first. TikTok/Facebook lead for affiliate/content.
SOURCE_SEED = [
    dict(source_id="tiktok", name="TikTok", priority=1,
         purpose="affiliate/content trends, product discovery, creator formats",
         access_method="official_api_or_authorized_account",
         api_status="Research API restricted to eligible researchers; "
                    "commercial use via authorized account/partner routes",
         terms="No scraping; respect platform terms and creator rights; "
               "store metadata/excerpts only unless licensed",
         retention="metadata+excerpt; delete on rights change",
         status="planned"),
    dict(source_id="facebook", name="Facebook / Meta", priority=2,
         purpose="affiliate/content, Pages/groups the user manages, ads signals",
         access_method="official_api_or_authorized_account",
         api_status="Graph API for authorized Pages/accounts; Content "
                    "Library is a controlled research program",
         terms="No scraping; only accounts/Pages with granted access",
         retention="metadata+excerpt; delete on rights change",
         status="planned"),
    dict(source_id=TRENDS_SOURCE_ALIAS,
         name="Google Trends (compatibility alias)", priority=3,
         purpose="Legacy family/alias ID for Google Trends RSS evidence; "
                 "implementation is google_trends_rss",
         access_method="compatibility_alias",
         api_status="Compatibility alias only; canonical implemented "
                    "connector is google_trends_rss (public RSS, no login)",
         terms="Index 0-100 is relative, never absolute search volume; "
               "record region/keyword/period/category/fetched_at",
         retention="historical alias evidence remains readable; new writes "
                   "are canonicalized to google_trends_rss",
         status="compatibility_alias"),
    dict(source_id=TRENDS_SOURCE_ID, name="Google Trends RSS (Việt Nam)", priority=3,
         purpose="Trending Now RSS observations for Vietnam; maximum 3 filtered trends",
         access_method="public_rss_no_login",
         api_status="Implemented public RSS connector; runtime health is reported separately",
         terms="Relative search interest only; record source, fetched_at and hashes; no fabricated trends",
         retention="trend evidence history + provenance",
         status="implemented",
         provenance_label="PLATFORM_REPORTED", metric_kind="observation",
         pricing="free"),
    dict(source_id="youtube", name="YouTube Data API v3", priority=4,
         purpose="video/channel metadata, public statistics, comments",
         access_method="official_api",
         api_status="Available with quota; API key via secure reference",
         terms="Respect quota, ToS, creator rights",
         retention="metadata+excerpt",
         status="planned"),
    dict(source_id="gdelt", name="GDELT", priority=5,
         purpose="news/events signals",
         access_method="official_api",
         api_status="JSON API available",
         terms="News proves published events, not consumer demand; "
               "syndicated copies are not independent sources",
         retention="metadata+excerpt+hash",
         status="planned"),
    dict(source_id="world_bank", name="World Bank Open Data", priority=6,
         purpose="official macro/demographic baseline data",
         access_method="official_api",
         api_status="Open Data API available",
         terms="Open data license; cite source",
         retention="observations + parameters",
         status="planned"),
    dict(source_id="openalex", name="OpenAlex", priority=7,
         purpose="scholarly works/concepts baseline",
         access_method="official_api",
         api_status="REST API available",
         terms="Open data; polite pool identification",
         retention="metadata+excerpt",
         status="planned"),
]


_SEED_META = {
    "tiktok": ("PLATFORM_REPORTED", "mixed", "free_or_partner"),
    "facebook": ("PLATFORM_REPORTED", "mixed", "free_or_partner"),
    "google_trends": ("PLATFORM_REPORTED", "observation", "free"),
    TRENDS_SOURCE_ID: ("PLATFORM_REPORTED", "observation", "free"),
    "youtube": ("PLATFORM_REPORTED", "actual", "free_quota"),
    "gdelt": ("PUBLIC_OBSERVATION", "observation", "free"),
    "world_bank": ("PLATFORM_REPORTED", "actual", "free"),
    "openalex": ("PUBLIC_OBSERVATION", "observation", "free"),
}
for _s in SOURCE_SEED:
    _prov, _metric, _pricing = _SEED_META[_s["source_id"]]
    _s.setdefault("provenance_label", _prov)
    _s.setdefault("metric_kind", _metric)
    _s.setdefault("pricing", _pricing)

# Aggregator sources (Nong proposal): free official/network sources first,
# paid third-party estimators stay pending_access — never bought silently.
# GMV estimates (PROVIDER_ESTIMATE) are kept strictly separate from
# platform/network-reported actual revenue.
SOURCE_SEED += [
    dict(source_id="tiktok_creative_center", name="TikTok Creative Center",
         priority=8, purpose="hashtags, sounds, creators, top videos/ads, keyword insight",
         access_method="official_ui_or_business_api",
         api_status="Business API covers some discovery; bulk Creative Center export unverified",
         terms="Official TikTok surface; top products are ad-system highlights, not total best sellers",
         retention="metadata+observation+parameters", status="planned",
         provenance_label="PLATFORM_REPORTED", metric_kind="observation",
         pricing="free"),
    dict(source_id="tiktok_shop_affiliate", name="TikTok Shop Affiliate Center",
         priority=9, purpose="affiliate products, commission, campaigns, own orders",
         access_method="official_api_or_authorized_account",
         api_status="Affiliate APIs need granted access/partner eligibility",
         terms="Own account data only; commission/order as platform records them",
         retention="observations + parameters", status="planned",
         provenance_label="PLATFORM_REPORTED", metric_kind="actual",
         pricing="free"),
    dict(source_id="meta_ad_library", name="Meta Ad Library",
         priority=10, purpose="running Facebook/Instagram ads, Page, creative, run time",
         access_method="official_ui_or_api",
         api_status="API scope narrower than full commercial ad archive; UI download after login/terms",
         terms="Proves an ad ran and how it looked; no revenue/ROAS",
         retention="metadata+excerpt+hash", status="planned",
         provenance_label="PLATFORM_REPORTED", metric_kind="observation",
         pricing="free"),
    dict(source_id="accesstrade", name="ACCESSTRADE",
         priority=11, purpose="affiliate campaigns, clicks, conversions, commission states",
         access_method="publisher_dashboard_or_api",
         api_status="Full publisher API unverified; confirm before connector",
         terms="Separate generated vs approved vs paid commission; network scope only",
         retention="observations + parameters", status="planned",
         provenance_label="NETWORK_REPORTED", metric_kind="actual",
         pricing="free"),
    dict(source_id="ecomobi", name="Ecomobi",
         priority=12, purpose="affiliate offers, tracking links, clicks, conversions, commission",
         access_method="publisher_api",
         api_status="Publisher API published; account terms/pricing to confirm",
         terms="Network-reported conversions/commission only",
         retention="observations + parameters", status="planned",
         provenance_label="NETWORK_REPORTED", metric_kind="actual",
         pricing="free"),
    dict(source_id="kalodata", name="Kalodata",
         priority=20, purpose="TikTok Shop products/shops/creators/videos, estimated sales/GMV",
         access_method="third_party_api",
         api_status="API + trial per vendor docs; Vietnam coverage/price after trial unverified",
         terms="Estimated GMV is PROVIDER_ESTIMATE, never confirmed revenue; verify storage rights",
         retention="per vendor license only", status="pending_access",
         provenance_label="PROVIDER_ESTIMATE", metric_kind="estimate",
         pricing="paid_trial"),
    dict(source_id="fastmoss", name="FastMoss",
         priority=21, purpose="TikTok Shop top products, shops/creators/livestreams, estimated sales",
         access_method="third_party_api",
         api_status="Developer API per-request pricing; Vietnam coverage unverified",
         terms="Estimated sales only; confirm fields and storage rights before buying",
         retention="per vendor license only", status="pending_access",
         provenance_label="PROVIDER_ESTIMATE", metric_kind="estimate",
         pricing="paid_trial"),
    dict(source_id="socialheat", name="YouNet SocialHeat",
         priority=22, purpose="Facebook/TikTok/YouTube discussion, topics, sentiment",
         access_method="third_party_dashboard_export",
         api_status="Self-serve API unverified; quote-based",
         terms="Social listening sample, not whole market; confirm TikTok/Facebook scope",
         retention="per contract only", status="pending_access",
         provenance_label="PROVIDER_ESTIMATE", metric_kind="estimate",
         pricing="paid_quote"),
    dict(source_id="kompa", name="Kompa",
         priority=23, purpose="social listening topics/sentiment/share across platforms",
         access_method="third_party_dashboard_webhook",
         api_status="Full query API/export unverified; quote-based",
         terms="Benchmark with real keywords before contract; not revenue data",
         retention="per contract only", status="pending_access",
         provenance_label="PROVIDER_ESTIMATE", metric_kind="estimate",
         pricing="paid_quote"),
    dict(source_id="metric_vn", name="Metric.vn",
         priority=24, purpose="Vietnam e-commerce GMV, products, shops, market share",
         access_method="third_party_api_enterprise",
         api_status="Big Data APIs on enterprise plans; confirm TikTok Shop coverage",
         terms="Platform GMV estimates; confirm scope before buying",
         retention="per contract only", status="pending_access",
         provenance_label="PROVIDER_ESTIMATE", metric_kind="estimate",
         pricing="paid_quote"),
]


class ConnectionError_(Exception):
    pass


class ConnectionCenter:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def seed_sources(self) -> None:
        conn = self._conn()
        try:
            for s in SOURCE_SEED:
                conn.execute(
                    """INSERT INTO source_registry (source_id, name, priority,
                       purpose, access_method, api_status, terms, retention,
                       status, provenance_label, metric_kind, pricing,
                       updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source_id) DO NOTHING""",
                    (s["source_id"], s["name"], s["priority"], s["purpose"],
                     s["access_method"], s["api_status"], s["terms"],
                     s["retention"], s["status"],
                     s.get("provenance_label", "PUBLIC_OBSERVATION"),
                     s.get("metric_kind", "observation"),
                     s.get("pricing", "free"), now_iso()))
            conn.commit()
        finally:
            conn.close()

    def list_sources(self) -> list[dict]:
        """Read-only registry view.

        Seeding is a controlled startup/init operation (see
        ``seed_sources`` callers); listing sources, including GET
        /sources, must not write to the database.
        """
        conn = self._conn()
        try:
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM source_registry ORDER BY priority, source_id")]
            latest_attempt = latest_success = None
            try:
                attempts = [dict(r) for r in conn.execute(
                    """SELECT source_id, fetched_at, status, provenance_json
                       FROM trend_evidence WHERE source_id IN (?,?)
                       ORDER BY fetched_at DESC, evidence_id DESC""",
                    (TRENDS_SOURCE_ID, TRENDS_SOURCE_ALIAS))]
            except sqlite3.Error:
                attempts = []
            for row in attempts:
                try:
                    prov = json.loads(row.get("provenance_json") or "{}")
                except ValueError:
                    prov = {}
                fetch_status = str(prov.get("fetch_status") or "").upper()
                if fetch_status not in ("OK", "ERROR"):
                    fetch_status = "OK" if row.get("status") in (
                        "ok", "OK", "NO_MATCHING_TRENDS") else "ERROR"
                if latest_attempt is None:
                    latest_attempt = (row, fetch_status)
                if fetch_status == "OK":
                    latest_success = row
                    break
            for row in rows:
                sid = row["source_id"]
                row["stored_status"] = row.get("status", "")
                row["canonical_source_id"] = TRENDS_SOURCE_ID if sid in (TRENDS_SOURCE_ID, TRENDS_SOURCE_ALIAS) else sid
                row["source_alias"] = TRENDS_SOURCE_ALIAS if sid == TRENDS_SOURCE_ID else TRENDS_SOURCE_ID if sid == TRENDS_SOURCE_ALIAS else ""
                row["is_alias"] = sid == TRENDS_SOURCE_ALIAS
                row["alias_of"] = TRENDS_SOURCE_ID if sid == TRENDS_SOURCE_ALIAS else ""
                row["compatibility_alias"] = sid == TRENDS_SOURCE_ALIAS
                if sid in (TRENDS_SOURCE_ID, TRENDS_SOURCE_ALIAS):
                    # Alias references the canonical implementation.  Its
                    # legacy stored "planned" value (if present in an old
                    # DB) is registry history, not runtime status.
                    row.update(implementation_status="IMPLEMENTED",
                               access_status="PUBLIC_NO_LOGIN")
                    if sid == TRENDS_SOURCE_ALIAS:
                        row.update(status="compatibility_alias",
                                   source_family=TRENDS_SOURCE_ALIAS)
                else:
                    row.update(implementation_status="PLANNED" if row.get("status") == "planned" else "PENDING_ACCESS", access_status="NOT_CONFIGURED")
                if sid in (TRENDS_SOURCE_ID, TRENDS_SOURCE_ALIAS):
                    if latest_attempt is None:
                        row.update(runtime_status="NOT_TESTED", freshness="UNKNOWN", last_fetched_at="")
                    else:
                        attempt, fetch_status = latest_attempt
                        row.update(runtime_status="SOURCE_UNAVAILABLE" if fetch_status == "ERROR" else "OK",
                                   freshness=trend_freshness(latest_success["fetched_at"]) if latest_success else "UNKNOWN",
                                   last_fetched_at=attempt["fetched_at"])
                else:
                    row.update(runtime_status="NOT_TESTED", freshness="UNKNOWN", last_fetched_at="")
            return rows
        finally:
            conn.close()

    def get_connection(self) -> dict:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM connection_settings WHERE id=1").fetchone()
            if row is None:
                return {"mode": "mock", "status": "mock",
                        "account_label": "", "secret_ref": "",
                        "credential_present": 0, "authenticated": 0,
                        "connection_test_passed": 0, "research_enabled": 0,
                        "last_test_at": "", "last_test_result": "",
                        "updated_at": ""}
            data = dict(row)
            data.pop("id", None)
            return data
        finally:
            conn.close()

    def configure(self, mode: str, account_label: str = "",
                  secret_ref: str = "") -> dict:
        """Store configuration only — never a key, and never claim
        'ready': configured != credential present != authenticated !=
        connection test passed != research enabled. Reconfiguring
        resets authentication/test/research flags (fail closed)."""
        if mode not in CONNECTION_MODES:
            raise ConnectionError_(f"unknown connection mode {mode!r}")
        secret_ref = (secret_ref or "").strip()
        if mode == "api":
            if not _SECRET_REF_RE.match(secret_ref):
                raise ConnectionError_(
                    "API mode needs a secure-storage reference like "
                    "env:ANTHROPIC_API_KEY or vault:claude; never paste "
                    "the key itself")
        elif secret_ref and not _SECRET_REF_RE.match(secret_ref):
            raise ConnectionError_("secret_ref must be env:NAME or vault:name")
        if mode == "browser":
            # No self-marked "already logged in" checkbox: Muse/Claude
            # web login belongs to the browser and no public OAuth flow
            # lets this app own that session. Honest needs_login until
            # an official-flow session exists in the vault.
            credential_present = False
            status = "needs_login"
        elif mode == "api":
            credential_present = self._secret_available(secret_ref)
            status = "configured_unverified" if credential_present \
                else "needs_secret"
        elif mode == "manual":
            credential_present, status = False, "manual"
        else:
            credential_present, status = False, "mock"
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO connection_settings (id, mode, status,
                   account_label, secret_ref, credential_present,
                   authenticated, connection_test_passed, research_enabled,
                   last_test_at, last_test_result, updated_at)
                   VALUES (1,?,?,?,?,?,0,0,0,'','',?)
                   ON CONFLICT(id) DO UPDATE SET mode=excluded.mode,
                   status=excluded.status,
                   account_label=excluded.account_label,
                   secret_ref=excluded.secret_ref,
                   credential_present=excluded.credential_present,
                   authenticated=0, connection_test_passed=0,
                   research_enabled=0, last_test_at='',
                   last_test_result='', updated_at=excluded.updated_at""",
                (mode, status, (account_label or "").strip()[:80],
                 secret_ref, int(credential_present), now_iso()))
            conn.commit()
        finally:
            conn.close()
        return self.status()

    @staticmethod
    def _secret_available(secret_ref: str) -> bool:
        if secret_ref.startswith("env:"):
            return bool(os.environ.get(secret_ref[4:]))
        return False  # vault resolution happens at runtime, not stored here

    def session_manager(self) -> ProviderSessionManager:
        return ProviderSessionManager(self.db_path)

    def provider_session_status(self, user_id: str) -> dict:
        """Connection Center view of vault sessions (no tokens)."""
        mgr = self.session_manager()
        return {provider: mgr.status(user_id, provider)
                for provider in ("muse", "claude")}

    def test_connection(self) -> dict:
        """Real connection test hook. Phase 4 not connected yet, so this
        honestly records not_tested/not_connected and never flips
        authenticated/test/research flags on."""
        current = self.get_connection()
        result = ("mock_mode" if current["mode"] == "mock" else
                  "manual_mode" if current["mode"] == "manual" else
                  "not_connected_phase4_pending")
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE connection_settings SET last_test_at=?, "
                "last_test_result=?, authenticated=0, "
                "connection_test_passed=0, research_enabled=0 WHERE id=1",
                (now_iso(), result))
            conn.commit()
        finally:
            conn.close()
        return self.status()

    def status(self) -> dict:
        conn = self.get_connection()
        mode = conn["mode"]
        configured = mode in ("browser", "api") or bool(conn.get("updated_at"))
        credential_present = bool(conn.get("credential_present"))
        if mode == "api":
            # Credential presence is checked live, never assumed stored.
            credential_present = self._secret_available(conn["secret_ref"])
            conn["status"] = "configured_unverified" \
                if credential_present else "needs_secret"
        authenticated = bool(conn.get("authenticated"))
        test_passed = bool(conn.get("connection_test_passed"))
        research_enabled = bool(conn.get("research_enabled")) and \
            authenticated and test_passed
        # 'ready' is only ever shown after a real passed test.
        display = conn["status"]
        if display == "ready" and not (authenticated and test_passed):
            display = "configured_unverified"
        conn.update({
            "configured": configured,
            "credential_present": credential_present,
            "authenticated": authenticated,
            "connection_test_passed": test_passed,
            "research_enabled": research_enabled,
            "status": display,
            "research_mode": "mock",  # until Phase 3/4 connectors land
            "official_mechanism": OFFICIAL_MECHANISM,
            "oauth_limitation": (
                "Muse/Claude chưa cấp OAuth/OIDC công khai để app local "
                "quản lý phiên web; không có checkbox tự khai đã đăng "
                "nhập. Phiên chỉ vào kho khi qua xác thực chính thức "
                "(API key đã validate / luồng chính thức của provider)."),
        })
        return conn

# -- Muse login inside the app (Káo: login once, persistent session) -------
MUSE_LOGIN_URL = "https://muse.ai/login"
CLAUDE_LOGIN_URL = "https://claude.ai/login"


def muse_login_entry() -> dict:
    """In-app login entry: opens the official Muse page; the app never
    collects a password. After login the session reference lives in the
    app vault (env:/vault: ref only) and persists across restarts —
    asked again only on cache clear / logout / revoked session. A
    person receiving the shared app does exactly the same with their
    own account; each user's session/data stay in their own app."""
    return {"login_url": MUSE_LOGIN_URL, "claude_login_url": CLAUDE_LOGIN_URL,
            "collects_password": False, "persistent_session": True,
            "relogin_triggers": ["cache_cleared", "logout", "session_revoked"],
            "session_storage": "app_vault_reference_only"}
