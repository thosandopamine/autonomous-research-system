"""SQLite OPERATIONAL storage only.

Holds workflow runs, module executions, checkpoints, retry state, the
single-writer lock, and a transient write queue (payload purged after the
store acknowledges the write; only hash/status are kept).

It must NEVER become a second business data store: no research content,
no approval state, no entity snapshots live here. No tokens/secrets either.

Writer lease scope: it only coordinates instances sharing THIS SQLite
database on a filesystem with reliable file locking. It is NOT a
multi-host distributed lock; two machines with separate SQLite files can
both believe they hold the lease. Multi-host writing needs a different
mechanism and is out of scope until then.

P1.2 fencing limitation: the fencing_token is enforced only at this
SQLite layer. Google Sheets does not know or enforce it, so a writer whose
transport call outlives its lease cannot be fenced by Sheets itself. The
mitigations are: lease TTL (300s) >> transport timeout (60s), lease
re-check/heartbeat immediately before every external write, and NO
parallel writers during integration.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from .models import canonical_hash, new_id, now_iso
from .storage_contracts import WRITER_LEASE_TTL_SECONDS

class WriterLeaseError(RuntimeError):
    """Another engine instance holds the single-writer lease."""


SCHEMA = """
CREATE TABLE IF NOT EXISTS workflow_runs (
    run_id TEXT PRIMARY KEY, workflow TEXT, entity_type TEXT, entity_id TEXT,
    status TEXT, created_at TEXT, updated_at TEXT, error TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS module_executions (
    execution_id TEXT PRIMARY KEY, run_id TEXT, module TEXT, module_version TEXT,
    entity_type TEXT, entity_id TEXT, status TEXT, attempt INTEGER DEFAULT 1,
    idempotency_key TEXT, error TEXT DEFAULT '', created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS checkpoints (
    checkpoint_id TEXT PRIMARY KEY, run_id TEXT, execution_id TEXT,
    entity_type TEXT, entity_id TEXT, stage TEXT, dedupe_key TEXT,
    log_id TEXT DEFAULT '', detail TEXT DEFAULT '', created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS writer_lock (
    id INTEGER PRIMARY KEY CHECK (id = 1), owner TEXT, acquired_at TEXT,
    lease_expires_at REAL DEFAULT 0, heartbeat_at REAL DEFAULT 0,
    fencing_token INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS write_queue (
    queue_id TEXT PRIMARY KEY, dedupe_key TEXT UNIQUE, payload_json TEXT,
    payload_hash TEXT, status TEXT, created_at TEXT, updated_at TEXT
);
"""


class OperationalStore:
    def __init__(self, db_path: str | Path):
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._mutex = threading.RLock()
        self.owner_id = new_id("writer")  # unique per instance/process
        self._held_token: int | None = None
        self._held_identity: str | None = None
        self._lease_depth = 0
        self._lease_ttl = WRITER_LEASE_TTL_SECONDS
        with self._mutex:
            self._conn.executescript(SCHEMA)
            cols = [r[1] for r in self._conn.execute("PRAGMA table_info(writer_lock)")]
            for col, ddl in (
                    ("lease_expires_at", "REAL DEFAULT 0"),
                    ("heartbeat_at", "REAL DEFAULT 0"),
                    ("fencing_token", "INTEGER DEFAULT 0")):
                if col not in cols:  # migrate older databases in place
                    self._conn.execute(
                        f"ALTER TABLE writer_lock ADD COLUMN {col} {ddl}")
            self._conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_write_queue_dedupe "
                "ON write_queue(dedupe_key)")
            self._conn.commit()

    def _exec(self, sql, params=()):
        with self._mutex:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _query(self, sql, params=()):
        with self._mutex:
            return [dict(r) for r in self._conn.execute(sql, params).fetchall()]

    # -- writer lease (single-writer safety) ----------------------------------
    # Unique owner_id per instance + monotonic fencing_token. Acquire runs in
    # a BEGIN IMMEDIATE transaction and succeeds only if the lease is free or
    # expired. Heartbeat extends a live lease; release requires matching
    # owner identity AND fencing token, so an expired former owner can
    # neither release nor write after losing the lease. Same owner *label*
    # from another instance is still a different writer and is blocked.
    @contextmanager
    def writer_lock(self, owner=None,
                    ttl_seconds: float = WRITER_LEASE_TTL_SECONDS):
        identity = f"{owner or 'engine'}:{self.owner_id}"
        if self._held_token is not None and self._held_identity == identity:
            self._lease_depth += 1  # reentrant for this instance
            try:
                yield
            finally:
                self._lease_depth -= 1
            return
        token = self._acquire_lease(identity, ttl_seconds)
        self._held_token, self._held_identity = token, identity
        self._lease_depth, self._lease_ttl = 1, ttl_seconds
        try:
            yield
        finally:
            self._lease_depth -= 1
            if self._lease_depth == 0:
                self._release_lease(identity, token)
                self._held_token = self._held_identity = None

    def _acquire_lease(self, identity: str, ttl_seconds: float) -> int:
        now = time.time()
        with self._mutex:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    "SELECT owner, lease_expires_at, fencing_token "
                    "FROM writer_lock WHERE id=1").fetchone()
                if row and row["owner"] not in ("", identity) \
                        and float(row["lease_expires_at"] or 0) > now:
                    raise WriterLeaseError(
                        f"writer lease held by {row['owner']} "
                        f"(fencing_token={row['fencing_token']})")
                token = int(row["fencing_token"] or 0) + 1 if row else 1
                self._conn.execute(
                    "INSERT INTO writer_lock(id, owner, acquired_at, "
                    "lease_expires_at, heartbeat_at, fencing_token) "
                    "VALUES(1,?,?,?,?,?) ON CONFLICT(id) DO UPDATE SET "
                    "owner=excluded.owner, acquired_at=excluded.acquired_at, "
                    "lease_expires_at=excluded.lease_expires_at, "
                    "heartbeat_at=excluded.heartbeat_at, "
                    "fencing_token=excluded.fencing_token",
                    (identity, now_iso(), now + ttl_seconds, now, token))
                self._conn.commit()
                return token
            except Exception:
                self._conn.rollback()
                raise

    def _release_lease(self, identity: str, token: int) -> None:
        # Only the current owner with the current fencing token may release.
        self._exec(
            "UPDATE writer_lock SET owner='', lease_expires_at=0 "
            "WHERE id=1 AND owner=? AND fencing_token=?", (identity, token))

    def heartbeat_writer(self, ttl_seconds: float | None = None) -> None:
        """Extend this instance's live lease; raises if it was lost."""
        if self._held_token is None:
            raise WriterLeaseError("no writer lease held by this instance")
        now = time.time()
        ttl = self._lease_ttl if ttl_seconds is None else ttl_seconds
        cur = self._exec(
            "UPDATE writer_lock SET heartbeat_at=?, lease_expires_at=? "
            "WHERE id=1 AND owner=? AND fencing_token=? AND lease_expires_at>?",
            (now, now + ttl, self._held_identity, self._held_token, now))
        if cur.rowcount == 0:
            raise WriterLeaseError("writer lease lost or expired")

    def assert_writer_lease(self) -> None:
        """Expired/lost owners must stop writing. No-op when this instance
        does not claim to hold a lease (caller acquires one first)."""
        if self._held_token is None:
            return
        row = self._query(
            "SELECT owner, fencing_token, lease_expires_at "
            "FROM writer_lock WHERE id=1")
        now = time.time()
        if (not row or row[0]["owner"] != self._held_identity
                or int(row[0]["fencing_token"]) != self._held_token
                or float(row[0]["lease_expires_at"] or 0) <= now):
            raise WriterLeaseError(
                "writer lease expired or transferred; refusing to write")
        self.heartbeat_writer()

    def writer_lease(self) -> dict | None:
        rows = self._query(
            "SELECT owner, acquired_at, lease_expires_at, heartbeat_at, "
            "fencing_token FROM writer_lock WHERE id=1")
        return rows[0] if rows and rows[0]["owner"] else None

    # -- runs / executions / checkpoints -------------------------------------
    def create_run(self, workflow, entity_type, entity_id) -> str:
        run_id = new_id("run")
        self._exec(
            "INSERT INTO workflow_runs VALUES(?,?,?,?,?,?,?,?)",
            (run_id, workflow, entity_type, entity_id, "running", now_iso(), now_iso(), ""),
        )
        return run_id

    def update_run(self, run_id, status, error=""):
        self._exec(
            "UPDATE workflow_runs SET status=?, error=?, updated_at=? WHERE run_id=?",
            (status, error, now_iso(), run_id),
        )

    def create_execution(self, run_id, module, version, entity_type, entity_id, idempotency_key) -> str:
        execution_id = new_id("exec")
        self._exec(
            "INSERT INTO module_executions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            (execution_id, run_id, module, version, entity_type, entity_id,
             "running", 1, idempotency_key, "", now_iso(), now_iso()),
        )
        return execution_id

    def update_execution(self, execution_id, status, error="", attempt=None):
        if attempt is None:
            self._exec(
                "UPDATE module_executions SET status=?, error=?, updated_at=? WHERE execution_id=?",
                (status, error, now_iso(), execution_id),
            )
        else:
            self._exec(
                "UPDATE module_executions SET status=?, error=?, attempt=?, updated_at=? WHERE execution_id=?",
                (status, error, attempt, now_iso(), execution_id),
            )

    def checkpoint(self, run_id, execution_id, entity_type, entity_id, stage, dedupe_key, log_id="", detail=""):
        self._exec(
            "INSERT INTO checkpoints VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            (new_id("ckpt"), run_id, execution_id, entity_type, entity_id, stage,
             dedupe_key, log_id, detail, now_iso(), now_iso()),
        )

    # -- transient write queue ------------------------------------------------
    def enqueue_write(self, dedupe_key, payload: dict) -> str:
        """Idempotent by dedupe_key (UNIQUE): re-enqueue returns the existing
        queue_id; same dedupe_key with different payload is an error."""
        payload_hash = canonical_hash(payload)
        existing = self._query(
            "SELECT queue_id, payload_hash FROM write_queue WHERE dedupe_key=?",
            (dedupe_key,))
        if existing:
            if existing[0]["payload_hash"] != payload_hash:
                raise ValueError(
                    f"write_queue dedupe_key {dedupe_key} already queued "
                    "with different payload")
            return existing[0]["queue_id"]
        queue_id = new_id("wq")
        self._exec(
            "INSERT INTO write_queue VALUES(?,?,?,?,?,?,?)",
            (queue_id, dedupe_key, json.dumps(payload, ensure_ascii=False),
             payload_hash, "pending", now_iso(), now_iso()),
        )
        return queue_id

    def ack_write(self, queue_id):
        """Store acknowledged the write: purge payload, keep hash/status only."""
        self._exec(
            "UPDATE write_queue SET payload_json='', status='acked', updated_at=? WHERE queue_id=?",
            (now_iso(), queue_id),
        )

    # -- monitor reads ---------------------------------------------------------
    def list_runs(self, limit=50):
        return self._query("SELECT * FROM workflow_runs ORDER BY created_at DESC LIMIT ?", (limit,))

    def list_executions(self, limit=100):
        return self._query("SELECT * FROM module_executions ORDER BY created_at DESC LIMIT ?", (limit,))

    def list_checkpoints(self, limit=100):
        return self._query("SELECT * FROM checkpoints ORDER BY created_at DESC LIMIT ?", (limit,))

    def list_write_queue(self, limit=50):
        return self._query(
            "SELECT queue_id, dedupe_key, payload_hash, status, created_at, updated_at "
            "FROM write_queue ORDER BY created_at DESC LIMIT ?", (limit,))
