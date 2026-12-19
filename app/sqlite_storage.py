"""SQLite research storage adapter — sole business-data source.

Architecture Freeze (2026-12-19): Google Sheets is no longer the primary
store; CSV/Excel/JSON are export formats only. This adapter implements the
neutral ResearchStorageAdapter contract over a local SQLite database:

- series / episodes / products projection tables (exact snapshot fields),
  episode_products many-to-many, entity_projection (rebuildable JSON view)
- research_log + decision_log append-only (triggers forbid UPDATE/DELETE)
- quarantine, automation_policies, policy_evaluations, automation_settings
- FK on every connection, unique log_id/dedupe_key/(entity, seq),
  CHECK enums/scores, strict JSON, log+projection in one transaction
- migration version + checksum; mismatch fails closed
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from pathlib import Path

from .models import assert_finite_json, now_iso, strict_json_loads
from .sheets_schema import HEADERS, SNAPSHOT_TABS, normalize_snapshot, serialize_value
from .storage_contracts import (
    DuplicateDedupeError, SchemaMismatchError, SchemaValueError, StoreError,
)

APP_VERSION = "2.0.0-sqlite"
SCHEMA_VERSION = 5

_TABLE_BY_TAB = {"SERIES": "series", "EPISODES": "episodes", "PRODUCTS": "products"}
_ENTITY_BY_TAB = {"SERIES": "series", "EPISODES": "episode", "PRODUCTS": "product"}
_INT_FIELDS = {"seq", "version", "evidence_count"}
_FLOAT_FIELDS = {"score", "editorial_score", "commercial_score"}
_LIST_FIELDS = {"product_ids", "editorial_evidence_log_ids",
                "commercial_evidence_log_ids"}


def _col_type(header: str) -> str:
    if header in _INT_FIELDS:
        return "INTEGER"
    if header in _FLOAT_FIELDS:
        return "REAL"
    return "TEXT"


def _snapshot_ddl(tab: str) -> str:
    table = _TABLE_BY_TAB[tab]
    cols = []
    for h in HEADERS[tab]:
        if h == "id":
            cols.append("id TEXT PRIMARY KEY")
        elif h == "series_id":
            cols.append("series_id TEXT REFERENCES series(id)")
        elif h in ("research_status",):
            cols.append(f"{h} TEXT CHECK ({h} IN ('not_started','collecting',"
                        "'evidence_ready','analyzing','analyzed',"
                        "'needs_more_research',''))")
        elif h == "workflow_status":
            cols.append(f"{h} TEXT CHECK ({h} IN ('queued','running',"
                        "'waiting_approval','paused','retrying','failed',"
                        "'completed','cancelled',''))")
        elif h == "approval_status":
            cols.append(f"{h} TEXT CHECK ({h} IN ('pending','approved',"
                        "'rejected','revision_requested',''))")
        elif h in _FLOAT_FIELDS:
            cols.append(f"{h} REAL CHECK ({h} IS NULL OR ({h} >= 0 AND {h} <= 100))")
        else:
            cols.append(f"{h} {_col_type(h)}")
    return f"CREATE TABLE IF NOT EXISTS {table} ({', '.join(cols)})"


_DDL = [
    _snapshot_ddl("SERIES"),
    _snapshot_ddl("EPISODES"),
    _snapshot_ddl("PRODUCTS"),
    """CREATE TABLE IF NOT EXISTS episode_products (
        episode_id TEXT NOT NULL REFERENCES episodes(id),
        product_id TEXT NOT NULL REFERENCES products(id),
        link_status TEXT NOT NULL DEFAULT 'candidate',
        created_at TEXT NOT NULL,
        PRIMARY KEY (episode_id, product_id))""",
    """CREATE TABLE IF NOT EXISTS research_log (
        log_id TEXT PRIMARY KEY,
        seq INTEGER NOT NULL CHECK (seq > 0),
        entity_type TEXT NOT NULL CHECK (entity_type IN ('series','episode','product')),
        entity_id TEXT NOT NULL,
        data_layer TEXT NOT NULL CHECK (data_layer IN
            ('RAW_SOURCE','NORMALIZED','ANALYSIS','DECISION')),
        record_type TEXT NOT NULL,
        parent_log_id TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        source_url TEXT NOT NULL DEFAULT '',
        module TEXT NOT NULL DEFAULT '',
        module_version TEXT NOT NULL DEFAULT '',
        dedupe_key TEXT NOT NULL UNIQUE,
        content_hash TEXT NOT NULL,
        data_origin TEXT NOT NULL DEFAULT 'mock',
        created_at TEXT NOT NULL,
        payload_json TEXT NOT NULL CHECK (json_valid(payload_json)),
        UNIQUE (entity_type, entity_id, seq))""",
    """CREATE TABLE IF NOT EXISTS decision_log (
        decision_id TEXT PRIMARY KEY,
        log_id TEXT NOT NULL UNIQUE REFERENCES research_log(log_id),
        entity_type TEXT NOT NULL CHECK (entity_type IN ('series','episode','product')),
        entity_id TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN
            ('approved','rejected','revision_requested')),
        actor_type TEXT NOT NULL CHECK (actor_type IN ('human','automation')),
        actor_id TEXT NOT NULL,
        decided_at TEXT NOT NULL,
        source TEXT NOT NULL CHECK (source IN ('manual','policy_engine')),
        policy_id TEXT NOT NULL DEFAULT '',
        policy_version INTEGER,
        policy_hash TEXT NOT NULL DEFAULT '',
        authorization_id TEXT NOT NULL DEFAULT '',
        evidence_log_ids_json TEXT NOT NULL DEFAULT '[]'
            CHECK (json_valid(evidence_log_ids_json)),
        rule_results_json TEXT NOT NULL DEFAULT '{}'
            CHECK (json_valid(rule_results_json)),
        reason TEXT NOT NULL DEFAULT '',
        parent_decision_id TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS quarantine (
        quarantine_id TEXT PRIMARY KEY,
        log_id TEXT NOT NULL DEFAULT '',
        dedupe_key TEXT NOT NULL DEFAULT '',
        entity_type TEXT NOT NULL DEFAULT '',
        entity_id TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL,
        error_code TEXT NOT NULL DEFAULT '',
        record_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(record_json)),
        validator_version TEXT NOT NULL DEFAULT '1.0.0',
        status TEXT NOT NULL DEFAULT 'open'
            CHECK (status IN ('open','resolved','ignored')),
        handled_by TEXT NOT NULL DEFAULT '',
        recovery_log_id TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        UNIQUE (log_id, reason))""",
    """CREATE TABLE IF NOT EXISTS entity_projection (
        entity_type TEXT NOT NULL CHECK (entity_type IN ('series','episode','product')),
        entity_id TEXT NOT NULL,
        snapshot_json TEXT NOT NULL CHECK (json_valid(snapshot_json)),
        snapshot_hash TEXT NOT NULL DEFAULT '',
        last_applied_log_id TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (entity_type, entity_id))""",
    """CREATE TABLE IF NOT EXISTS automation_policies (
        policy_id TEXT PRIMARY KEY,
        entity_type TEXT NOT NULL CHECK (entity_type IN ('series','episode','product')),
        version INTEGER NOT NULL DEFAULT 1,
        policy_hash TEXT NOT NULL,
        enabled INTEGER NOT NULL DEFAULT 0 CHECK (enabled IN (0,1)),
        mode TEXT NOT NULL DEFAULT 'shadow' CHECK (mode IN ('shadow','live')),
        auto_approve INTEGER NOT NULL DEFAULT 0 CHECK (auto_approve IN (0,1)),
        auto_run INTEGER NOT NULL DEFAULT 0 CHECK (auto_run IN (0,1)),
        conditions_json TEXT NOT NULL DEFAULT '{}' CHECK (json_valid(conditions_json)),
        action_on_pass TEXT NOT NULL DEFAULT 'approve',
        action_on_fail TEXT NOT NULL DEFAULT 'manual',
        action_on_unknown TEXT NOT NULL DEFAULT 'manual',
        authorized_scope TEXT NOT NULL DEFAULT '',
        authorization_id TEXT NOT NULL DEFAULT '',
        approved_by TEXT NOT NULL DEFAULT '',
        approved_at TEXT NOT NULL DEFAULT '',
        effective_from TEXT NOT NULL DEFAULT '',
        effective_until TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS policy_evaluations (
        evaluation_id TEXT PRIMARY KEY,
        policy_id TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        policy_hash TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        entity_id TEXT NOT NULL,
        input_version INTEGER NOT NULL DEFAULT 0,
        input_log_ids_json TEXT NOT NULL DEFAULT '[]',
        rule_results_json TEXT NOT NULL DEFAULT '{}',
        outcome TEXT NOT NULL CHECK (outcome IN ('PASS','FAIL','UNKNOWN')),
        mode TEXT NOT NULL DEFAULT 'shadow',
        action_taken TEXT NOT NULL DEFAULT 'none',
        decision_log_id TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT '',
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS automation_settings (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS automation_authorizations (
        authorization_id TEXT PRIMARY KEY,
        policy_id TEXT NOT NULL,
        policy_version INTEGER NOT NULL,
        policy_hash TEXT NOT NULL,
        entity_type TEXT NOT NULL,
        scopes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(scopes_json)),
        mode TEXT NOT NULL DEFAULT 'live' CHECK (mode IN ('shadow','live')),
        approved_by TEXT NOT NULL,
        approved_at TEXT NOT NULL,
        effective_from TEXT NOT NULL DEFAULT '',
        effective_until TEXT NOT NULL DEFAULT '',
        revoked_at TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS owner_credentials (
        id INTEGER PRIMARY KEY CHECK (id=1),
        username TEXT NOT NULL UNIQUE,
        salt_hex TEXT NOT NULL,
        password_hash_hex TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS owner_sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        csrf_hash TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        created_at TEXT NOT NULL)""",
    # Login rate limit / lockout state (schema v4). Keys are
    # 'user:<username>' and 'ip:<client_ip>'; never exported/bundled.
    """CREATE TABLE IF NOT EXISTS owner_login_throttle (
        throttle_key TEXT PRIMARY KEY,
        failures INTEGER NOT NULL DEFAULT 0 CHECK (failures >= 0),
        window_started_at TEXT NOT NULL DEFAULT '',
        locked_until TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS connection_settings (
        id INTEGER PRIMARY KEY CHECK (id=1),
        mode TEXT NOT NULL DEFAULT 'mock'
            CHECK (mode IN ('mock','manual','browser','api')),
        status TEXT NOT NULL DEFAULT 'mock',
        account_label TEXT NOT NULL DEFAULT '',
        secret_ref TEXT NOT NULL DEFAULT '',
        credential_present INTEGER NOT NULL DEFAULT 0 CHECK (credential_present IN (0,1)),
        authenticated INTEGER NOT NULL DEFAULT 0 CHECK (authenticated IN (0,1)),
        connection_test_passed INTEGER NOT NULL DEFAULT 0 CHECK (connection_test_passed IN (0,1)),
        research_enabled INTEGER NOT NULL DEFAULT 0 CHECK (research_enabled IN (0,1)),
        last_test_at TEXT NOT NULL DEFAULT '',
        last_test_result TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '')""",
    """CREATE TABLE IF NOT EXISTS source_registry (
        source_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        priority INTEGER NOT NULL DEFAULT 99,
        purpose TEXT NOT NULL DEFAULT '',
        access_method TEXT NOT NULL DEFAULT '',
        api_status TEXT NOT NULL DEFAULT '',
        terms TEXT NOT NULL DEFAULT '',
        retention TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'planned',
        provenance_label TEXT NOT NULL DEFAULT 'PUBLIC_OBSERVATION'
            CHECK (provenance_label IN ('PLATFORM_REPORTED','NETWORK_REPORTED',
                   'PROVIDER_ESTIMATE','PUBLIC_OBSERVATION','MODEL_INFERENCE')),
        metric_kind TEXT NOT NULL DEFAULT 'observation'
            CHECK (metric_kind IN ('actual','estimate','observation','mixed')),
        pricing TEXT NOT NULL DEFAULT 'free',
        updated_at TEXT NOT NULL DEFAULT '')""",
    # Provider session vault (schema v5): encrypted tokens only, never
    # plaintext, never passwords; isolated per local user + provider.
    """CREATE TABLE IF NOT EXISTS provider_sessions (
        user_id TEXT NOT NULL,
        provider TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'NOT_CONNECTED'
            CHECK (status IN ('NOT_CONNECTED','AUTH_PENDING','CONNECTED',
                   'REFRESHING','REAUTH_REQUIRED','REVOKED',
                   'CONNECTION_ERROR')),
        account_label TEXT NOT NULL DEFAULT '',
        access_token_enc TEXT NOT NULL DEFAULT '',
        refresh_token_enc TEXT NOT NULL DEFAULT '',
        expires_at TEXT NOT NULL DEFAULT '',
        scopes_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(scopes_json)),
        created_at TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL DEFAULT '',
        PRIMARY KEY (user_id, provider))""",
    # Durable trend provenance/evidence (schema v5): RSS fetch record
    # with source URL + content hash, kept internal (not main tables).
    """CREATE TABLE IF NOT EXISTS trend_evidence (
        evidence_id TEXT PRIMARY KEY,
        source_id TEXT NOT NULL,
        source_url TEXT NOT NULL DEFAULT '',
        content_hash TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT '',
        trends_json TEXT NOT NULL DEFAULT '[]' CHECK (json_valid(trends_json)),
        provenance_json TEXT NOT NULL DEFAULT '{}'
            CHECK (json_valid(provenance_json)),
        UNIQUE (source_id, content_hash, fetched_at))""",
    """CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        checksum TEXT NOT NULL,
        applied_at TEXT NOT NULL)""",
    # Append-only enforcement.
    """CREATE TRIGGER IF NOT EXISTS research_log_no_update
       BEFORE UPDATE ON research_log BEGIN
         SELECT RAISE(ABORT, 'research_log is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS research_log_no_delete
       BEFORE DELETE ON research_log BEGIN
         SELECT RAISE(ABORT, 'research_log is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS decision_log_no_update
       BEFORE UPDATE ON decision_log BEGIN
         SELECT RAISE(ABORT, 'decision_log is append-only'); END""",
    """CREATE TRIGGER IF NOT EXISTS decision_log_no_delete
       BEFORE DELETE ON decision_log BEGIN
         SELECT RAISE(ABORT, 'decision_log is append-only'); END""",
]

SCHEMA_CHECKSUM = hashlib.sha256("\n".join(_DDL).encode()).hexdigest()


class SQLiteResearchStorageAdapter:
    """ResearchStorageAdapter over SQLite (sole business-data source)."""

    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = self._connect()
        self._migrate()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False,
                               isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @property
    def connection(self) -> sqlite3.Connection:
        return self._conn

    def close(self):
        with self._lock:
            self._conn.close()

    def _migrate(self):
        with self._lock:
            # Pre-migration backup when an existing DB is below current
            # schema version (independent file next to the DB).
            try:
                existing = self._conn.execute(
                    "SELECT MAX(version) FROM schema_migrations").fetchone()[0]
            except Exception:
                existing = None
            if existing is not None and existing < SCHEMA_VERSION:
                import shutil as _shutil
                stamp = now_iso().replace(":", "").replace("-", "")[:15]
                backup = self.db_path.parent / "backups" / \
                    f"pre-migration-v{existing}-to-v{SCHEMA_VERSION}-{stamp}.sqlite3"
                backup.parent.mkdir(parents=True, exist_ok=True)
                src = sqlite3.connect(self.db_path)
                try:
                    dst = sqlite3.connect(backup)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                for stmt in _DDL:
                    cur.execute(stmt)
                # v2 -> v3 additive columns; v3 -> v4 adds the
                # owner_login_throttle table via _DDL above. Existing
                # databases migrate forward after a pre-migration backup.
                for table, col, ddl in (
                    ("connection_settings", "credential_present",
                     "INTEGER NOT NULL DEFAULT 0"),
                    ("connection_settings", "authenticated",
                     "INTEGER NOT NULL DEFAULT 0"),
                    ("connection_settings", "connection_test_passed",
                     "INTEGER NOT NULL DEFAULT 0"),
                    ("connection_settings", "research_enabled",
                     "INTEGER NOT NULL DEFAULT 0"),
                    ("connection_settings", "last_test_at",
                     "TEXT NOT NULL DEFAULT ''"),
                    ("connection_settings", "last_test_result",
                     "TEXT NOT NULL DEFAULT ''"),
                    ("source_registry", "provenance_label",
                     "TEXT NOT NULL DEFAULT 'PUBLIC_OBSERVATION'"),
                    ("source_registry", "metric_kind",
                     "TEXT NOT NULL DEFAULT 'observation'"),
                    ("source_registry", "pricing",
                     "TEXT NOT NULL DEFAULT 'free'"),
                ):
                    cols = {r[1] for r in cur.execute(
                        f"PRAGMA table_info({table})")}
                    if col not in cols:
                        cur.execute(
                            f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
                row = cur.execute(
                    "SELECT checksum FROM schema_migrations WHERE version=?",
                    (SCHEMA_VERSION,)).fetchone()
                if row is None:
                    cur.execute(
                        "INSERT INTO schema_migrations VALUES (?,?,?)",
                        (SCHEMA_VERSION, SCHEMA_CHECKSUM, now_iso()))
                elif row[0] != SCHEMA_CHECKSUM:
                    raise SchemaMismatchError(
                        "SQLite schema checksum mismatch; refusing to run "
                        "against a modified schema")
                # Older checksum rows stay as history; additive columns above
                # migrate existing databases forward.
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise

    # -- contract -----------------------------------------------------------
    def health_check(self) -> dict:
        with self._lock:
            integrity = self._conn.execute(
                "PRAGMA integrity_check").fetchone()[0]
            fk = self._conn.execute("PRAGMA foreign_key_check").fetchall()
            return {"ok": integrity == "ok" and not fk,
                    "storage": "sqlite", "db_path": str(self.db_path),
                    "schema_version": SCHEMA_VERSION,
                    "integrity": integrity, "fk_violations": len(fk)}

    def validate_schema(self) -> None:
        health = self.health_check()
        if not health["ok"]:
            raise SchemaMismatchError(f"SQLite integrity failed: {health}")

    def append_logs(self, rows: list[dict]) -> list[str]:
        """Append logs (+ DECISION mirror) in one transaction."""
        if not rows:
            return []
        dedupes = [r.get("dedupe_key") for r in rows]
        if len(set(dedupes)) != len(dedupes):
            raise DuplicateDedupeError(sorted(
                {d for d in dedupes if dedupes.count(d) > 1}))
        for row in rows:
            self._validate_row(row)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                existing = [r[0] for r in cur.execute(
                    "SELECT dedupe_key FROM research_log WHERE dedupe_key IN (%s)"
                    % ",".join("?" * len(dedupes)), dedupes)]
                if existing:
                    raise DuplicateDedupeError(sorted(existing))
                for row in rows:
                    cur.execute(
                        """INSERT INTO research_log (log_id, seq, entity_type,
                           entity_id, data_layer, record_type, parent_log_id,
                           source, source_url, module, module_version,
                           dedupe_key, content_hash, data_origin, created_at,
                           payload_json)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (row["log_id"], int(row["seq"]), row["entity_type"],
                         row["entity_id"], row["data_layer"], row["record_type"],
                         row.get("parent_log_id", "") or "",
                         row.get("source", "") or "",
                         row.get("source_url", "") or "",
                         row.get("module", "") or "",
                         row.get("module_version", "") or "",
                         row["dedupe_key"], row["content_hash"],
                         row.get("data_origin", "mock") or "mock",
                         row["created_at"], row["payload_json"]))
                    if row["data_layer"] == "DECISION":
                        self._insert_decision(cur, row)
                cur.execute("COMMIT")
            except DuplicateDedupeError:
                cur.execute("ROLLBACK")
                raise
            except sqlite3.IntegrityError as exc:
                cur.execute("ROLLBACK")
                if "dedupe_key" in str(exc):
                    raise DuplicateDedupeError(dedupes) from exc
                raise StoreError(f"SQLite append failed: {exc}") from exc
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return [r["log_id"] for r in rows]

    @staticmethod
    def _validate_row(row: dict):
        payload = strict_json_loads(row.get("payload_json", ""))
        if not isinstance(payload, dict):
            raise SchemaValueError("payload_json must be a JSON object")
        assert_finite_json(payload)
        if isinstance(row.get("seq"), bool) or int(row.get("seq", 0)) <= 0:
            raise SchemaValueError(f"invalid seq {row.get('seq')!r}")

    @staticmethod
    def _insert_decision(cur, row: dict):
        payload = strict_json_loads(row["payload_json"])
        actor_type = payload.get("actor_type") or (
            "human" if payload.get("actor") == "user" else "")
        cur.execute(
            """INSERT INTO decision_log (decision_id, log_id, entity_type,
               entity_id, decision, actor_type, actor_id, decided_at, source,
               policy_id, policy_version, policy_hash, authorization_id,
               evidence_log_ids_json, rule_results_json, reason,
               parent_decision_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (payload.get("decision_id") or row["log_id"], row["log_id"],
             row["entity_type"], row["entity_id"], payload.get("decision", ""),
             actor_type, payload.get("actor_id") or payload.get("actor", ""),
             payload.get("decided_at", row["created_at"]),
             "policy_engine" if actor_type == "automation" else "manual",
             payload.get("policy_id", ""), payload.get("policy_version"),
             payload.get("policy_hash", ""),
             payload.get("authorization_id", ""),
             json.dumps(payload.get("evidence_log_ids", []), ensure_ascii=False),
             json.dumps(payload.get("rule_results", {}), ensure_ascii=False,
                        allow_nan=False),
             payload.get("reason") or payload.get("note", ""),
             payload.get("parent_decision_id", "")))

    def append_logs_and_snapshot(self, rows: list[dict], tab: str,
                                 snapshot: dict) -> list[str]:
        """Log append + DECISION mirror + projection in ONE transaction.
        A crash/failure anywhere rolls back everything (atomicity)."""
        if not rows:
            return []
        dedupes = [r.get("dedupe_key") for r in rows]
        if len(set(dedupes)) != len(dedupes):
            raise DuplicateDedupeError(sorted(
                {d for d in dedupes if dedupes.count(d) > 1}))
        for row in rows:
            self._validate_row(row)
        table = self._table(tab)
        normalized = normalize_snapshot(tab, snapshot)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                existing = [r[0] for r in cur.execute(
                    "SELECT dedupe_key FROM research_log WHERE dedupe_key IN (%s)"
                    % ",".join("?" * len(dedupes)), dedupes)]
                if existing:
                    raise DuplicateDedupeError(sorted(existing))
                for row in rows:
                    cur.execute(
                        """INSERT INTO research_log (log_id, seq, entity_type,
                           entity_id, data_layer, record_type, parent_log_id,
                           source, source_url, module, module_version,
                           dedupe_key, content_hash, data_origin, created_at,
                           payload_json)
                           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                        (row["log_id"], int(row["seq"]), row["entity_type"],
                         row["entity_id"], row["data_layer"], row["record_type"],
                         row.get("parent_log_id", "") or "",
                         row.get("source", "") or "",
                         row.get("source_url", "") or "",
                         row.get("module", "") or "",
                         row.get("module_version", "") or "",
                         row["dedupe_key"], row["content_hash"],
                         row.get("data_origin", "mock") or "mock",
                         row["created_at"], row["payload_json"]))
                    if row["data_layer"] == "DECISION":
                        self._insert_decision(cur, row)
                self._upsert_snapshot_locked(cur, tab, table, normalized)
                cur.execute("COMMIT")
            except DuplicateDedupeError:
                cur.execute("ROLLBACK")
                raise
            except sqlite3.IntegrityError as exc:
                cur.execute("ROLLBACK")
                if "dedupe_key" in str(exc):
                    raise DuplicateDedupeError(dedupes) from exc
                raise StoreError(f"SQLite atomic commit failed: {exc}") from exc
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return [r["log_id"] for r in rows]

    def find_log_by_dedupe(self, dedupe_key: str) -> dict | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM research_log WHERE dedupe_key=?",
                (dedupe_key,)).fetchone()
            return dict(row) if row else None

    def list_logs(self, entity_type: str | None = None,
                  entity_id: str | None = None) -> list[dict]:
        query, params = "SELECT * FROM research_log", []
        where = []
        if entity_type:
            where.append("entity_type=?"); params.append(entity_type)
        if entity_id:
            where.append("entity_id=?"); params.append(entity_id)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY entity_type, entity_id, seq"
        with self._lock:
            return [dict(r) for r in self._conn.execute(query, params)]

    def get_snapshot(self, tab: str, entity_id: str) -> dict | None:
        table = self._table(tab)
        with self._lock:
            row = self._conn.execute(
                f"SELECT * FROM {table} WHERE id=?", (entity_id,)).fetchone()
            return self._decode_snapshot(tab, dict(row)) if row else None

    def list_snapshots(self, tab: str) -> list[dict]:
        table = self._table(tab)
        with self._lock:
            return [self._decode_snapshot(tab, dict(r)) for r in
                    self._conn.execute(f"SELECT * FROM {table} ORDER BY id")]

    def upsert_snapshot(self, tab: str, row: dict) -> None:
        """Projection upsert + entity_projection + links, one transaction."""
        table = self._table(tab)
        normalized = normalize_snapshot(tab, row)
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                self._upsert_snapshot_locked(cur, tab, table, normalized)
                cur.execute("COMMIT")
            except sqlite3.IntegrityError as exc:
                cur.execute("ROLLBACK")
                raise StoreError(f"SQLite snapshot upsert failed: {exc}") from exc
            except Exception:
                cur.execute("ROLLBACK")
                raise

    def _upsert_snapshot_locked(self, cur, tab, table, normalized):
        headers = HEADERS[tab]
        values = []
        for h in headers:
            v = normalized.get(h)
            if h in _LIST_FIELDS:
                values.append(json.dumps(v or [], ensure_ascii=False))
            elif v == "" and h in _FLOAT_FIELDS:
                values.append(None)
            else:
                serialize_value(v, h)  # strict type check
                values.append(v)
        cur.execute(
            f"INSERT INTO {table} ({','.join(headers)}) "
            f"VALUES ({','.join('?' * len(headers))}) "
            f"ON CONFLICT(id) DO UPDATE SET " +
            ",".join(f"{h}=excluded.{h}" for h in headers if h != "id"),
            values)
        entity_type = _ENTITY_BY_TAB[tab]
        cur.execute(
            """INSERT INTO entity_projection (entity_type, entity_id,
               snapshot_json, snapshot_hash, last_applied_log_id, version,
               updated_at) VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(entity_type, entity_id) DO UPDATE SET
               snapshot_json=excluded.snapshot_json,
               snapshot_hash=excluded.snapshot_hash,
               last_applied_log_id=excluded.last_applied_log_id,
               version=excluded.version, updated_at=excluded.updated_at""",
            (entity_type, normalized["id"],
             json.dumps(normalized, ensure_ascii=False, sort_keys=True,
                        allow_nan=False),
             normalized.get("snapshot_hash", ""),
             normalized.get("last_applied_log_id", ""),
             int(normalized.get("version") or 0), now_iso()))
        if tab == "EPISODES":
            cur.execute("DELETE FROM episode_products WHERE episode_id=?",
                        (normalized["id"],))
            for pid in normalized.get("product_ids") or []:
                cur.execute(
                    "INSERT OR IGNORE INTO episode_products "
                    "(episode_id, product_id, link_status, created_at) "
                    "VALUES (?,?,?,?)",
                    (normalized["id"], pid, "candidate", now_iso()))

    @staticmethod
    def _table(tab: str) -> str:
        if tab not in SNAPSHOT_TABS:
            raise SchemaValueError(f"not a snapshot tab: {tab!r}")
        return _TABLE_BY_TAB[tab]

    @staticmethod
    def _decode_snapshot(tab: str, row: dict) -> dict:
        out = {}
        for h in HEADERS[tab]:
            v = row.get(h)
            if h in _LIST_FIELDS:
                out[h] = strict_json_loads(v) if v else []
            elif v is None:
                out[h] = None if h in _FLOAT_FIELDS else (
                    0 if h in _INT_FIELDS else "")
            else:
                out[h] = v
        return normalize_snapshot(tab, out)

    # -- quarantine persistence ---------------------------------------------
    def record_quarantine(self, rows: list[dict]) -> int:
        from .models import new_id
        count = 0
        with self._lock:
            cur = self._conn.cursor()
            cur.execute("BEGIN IMMEDIATE")
            try:
                for row in rows:
                    cur.execute(
                        """INSERT OR IGNORE INTO quarantine (quarantine_id,
                           log_id, dedupe_key, entity_type, entity_id, reason,
                           record_json, created_at) VALUES (?,?,?,?,?,?,?,?)""",
                        (new_id("q"), row.get("log_id", ""),
                         row.get("dedupe_key", ""), row.get("entity_type", ""),
                         row.get("entity_id", ""),
                         row.get("_quarantine_reason", "invalid"),
                         json.dumps({k: v for k, v in row.items()
                                     if not k.startswith("_")},
                                    ensure_ascii=False, default=str),
                         now_iso()))
                    count += cur.rowcount
                cur.execute("COMMIT")
            except Exception:
                cur.execute("ROLLBACK")
                raise
        return count

    def list_quarantine(self) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(
                "SELECT * FROM quarantine ORDER BY created_at")]

    def list_decisions(self, entity_type=None, entity_id=None) -> list[dict]:
        query, params, where = "SELECT * FROM decision_log", [], []
        if entity_type:
            where.append("entity_type=?"); params.append(entity_type)
        if entity_id:
            where.append("entity_id=?"); params.append(entity_id)
        if where:
            query += " WHERE " + " AND ".join(where)
        query += " ORDER BY decided_at"
        with self._lock:
            return [dict(r) for r in self._conn.execute(query, params)]

    def counts(self) -> dict:
        with self._lock:
            return {t: self._conn.execute(
                f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ("series", "episodes", "products", "research_log",
                          "decision_log", "quarantine", "episode_products")}
