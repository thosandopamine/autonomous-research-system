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

import os
import re
import sqlite3
from pathlib import Path

from .models import now_iso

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
    dict(source_id="google_trends", name="Google Trends", priority=3,
         purpose="search demand trends by keyword/region/time",
         access_method="official_api_or_manual_ui_evidence",
         api_status="Trends API alpha, limited registration; manual UI "
                    "evidence until approved",
         terms="Index 0-100 is relative, never absolute search volume; "
               "record region/keyword/period/category/fetched_at",
         retention="observation values + parameters",
         status="planned"),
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
                       status, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)
                       ON CONFLICT(source_id) DO NOTHING""",
                    (s["source_id"], s["name"], s["priority"], s["purpose"],
                     s["access_method"], s["api_status"], s["terms"],
                     s["retention"], s["status"], now_iso()))
            conn.commit()
        finally:
            conn.close()

    def list_sources(self) -> list[dict]:
        self.seed_sources()
        conn = self._conn()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM source_registry ORDER BY priority, source_id")]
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
                        "updated_at": ""}
            data = dict(row)
            data.pop("id", None)
            return data
        finally:
            conn.close()

    def configure(self, mode: str, account_label: str = "",
                  secret_ref: str = "", browser_logged_in: bool = False) -> dict:
        """Store mode + status only. API keys are never accepted here:
        secret_ref must point at secure storage (env:/vault:)."""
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
            status = "ready" if browser_logged_in else "needs_login"
        elif mode == "api":
            status = "ready" if self._secret_available(secret_ref) \
                else "needs_secret"
        elif mode == "manual":
            status = "manual"
        else:
            status = "mock"
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO connection_settings (id, mode, status,
                   account_label, secret_ref, updated_at) VALUES (1,?,?,?,?,?)
                   ON CONFLICT(id) DO UPDATE SET mode=excluded.mode,
                   status=excluded.status,
                   account_label=excluded.account_label,
                   secret_ref=excluded.secret_ref,
                   updated_at=excluded.updated_at""",
                (mode, status, (account_label or "").strip()[:80],
                 secret_ref, now_iso()))
            conn.commit()
        finally:
            conn.close()
        return self.get_connection()

    @staticmethod
    def _secret_available(secret_ref: str) -> bool:
        if secret_ref.startswith("env:"):
            return bool(os.environ.get(secret_ref[4:]))
        return False  # vault resolution happens at runtime, not stored here

    def status(self) -> dict:
        conn = self.get_connection()
        if conn["mode"] == "api":
            conn["status"] = "ready" if self._secret_available(
                conn["secret_ref"]) else "needs_secret"
        conn["research_mode"] = "mock"  # until Phase 3/4 connectors land
        return conn
