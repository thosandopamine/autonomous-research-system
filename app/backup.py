"""Backup / restore for the SQLite business database (Architecture Freeze).

Online Backup API -> temp file -> atomic rename, manifest with SHA-256 /
schema / app version / integrity. Restore verifies everything on a copy
first, rebuilds projections from verified logs, and only then swaps the
DB, keeping the old DB for rollback. Backups live inside the app data
dir (independent of the DB file) so sharing = taking the app.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path

from .models import new_id, now_iso
from .sqlite_storage import APP_VERSION, SCHEMA_CHECKSUM, SCHEMA_VERSION


class BackupError(Exception):
    pass


# Counts recorded by current manifests.  ``counts_version`` distinguishes
# a current manifest (every expected count must be present) from an older
# manifest that simply did not record newer tables.  A missing recorded
# count is unknown/NOT_RECORDED, never silently interpreted as zero.
COUNT_TABLES = ("series", "episodes", "products", "research_log",
                "decision_log", "quarantine", "trend_evidence",
                "source_registry")
COUNTS_VERSION = 2


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


class BackupService:
    def __init__(self, db_path: str | Path, backup_dir: str | Path | None = None,
                 keep: int = 10):
        self.db_path = Path(db_path)
        self.backup_dir = Path(backup_dir) if backup_dir else \
            self.db_path.parent / "backups"
        self.backup_dir.mkdir(parents=True, exist_ok=True)
        self.keep = keep
        self._scheduler_stop = threading.Event()
        self._scheduler_thread = None
        self._scheduler_lock = threading.Lock()
        self._scheduler_interval = None
        self.last_scheduler_error = ""
        self.last_backup_at = ""

    def start_scheduler(self, interval_seconds: float = 86400) -> bool:
        """Automatic periodic backup (daemon thread). Idempotent: a
        second call while running is a no-op, never a duplicate thread.
        Returns True only when a new thread was started."""
        with self._scheduler_lock:
            if self._scheduler_thread and self._scheduler_thread.is_alive():
                return False
            self._scheduler_stop.clear()
            self._scheduler_interval = interval_seconds
            def _run():
                while not self._scheduler_stop.wait(interval_seconds):
                    try:
                        self.backup()
                    except Exception as exc:  # surfaced, never silent
                        self.last_scheduler_error = str(exc)
            self._scheduler_thread = threading.Thread(
                target=_run, name="ars-backup-scheduler", daemon=True)
            self._scheduler_thread.start()
            return True

    def scheduler_status(self) -> dict:
        backups = self.list_backups()
        return {
            "running": self.scheduler_running,
            "interval_seconds": self._scheduler_interval,
            "last_backup_at": self.last_backup_at or
                (backups[0].get("created_at", "") if backups else ""),
            "last_error": self.last_scheduler_error,
            "backup_count": len(backups),
        }

    def backup_if_overdue(self, max_age_seconds: float = 86400) -> dict | None:
        """Startup hook: back up when no backup exists or newest is old."""
        from datetime import datetime, timezone
        backups = self.list_backups()
        if backups:
            try:
                created = datetime.fromisoformat(backups[0]["created_at"])
                age = (datetime.now(timezone.utc) - created).total_seconds()
                if age < max_age_seconds:
                    return None
            except (KeyError, ValueError):
                pass
        return self.backup()

    def stop_scheduler(self) -> None:
        self._scheduler_stop.set()
        if self._scheduler_thread:
            self._scheduler_thread.join(timeout=5)
            self._scheduler_thread = None

    @property
    def scheduler_running(self) -> bool:
        return bool(self._scheduler_thread and self._scheduler_thread.is_alive())

    def backup(self) -> dict:
        snapshot_id = new_id("snap")
        stamp = now_iso().replace(":", "").replace("-", "")[:15]
        final = self.backup_dir / f"backup-{stamp}-{snapshot_id}.sqlite3"
        tmp = final.with_suffix(".tmp")
        src = sqlite3.connect(self.db_path)
        try:
            dst = sqlite3.connect(tmp)
            try:
                src.backup(dst)  # Online Backup API, consistent snapshot
            finally:
                dst.close()
        finally:
            src.close()
        integrity = self._integrity(tmp)
        counts = self._counts(tmp)
        missing_tables = [t for t, count in counts.items() if count is None]
        if missing_tables:
            tmp.unlink(missing_ok=True)
            raise BackupError(
                f"backup missing expected tables: {missing_tables}")
        manifest = {
            "snapshot_id": snapshot_id, "schema_version": SCHEMA_VERSION,
            "schema_checksum": SCHEMA_CHECKSUM, "app_version": APP_VERSION,
            "created_at": now_iso(), "size_bytes": tmp.stat().st_size,
            "sha256": _sha256(tmp), "integrity": integrity,
            "counts_version": COUNTS_VERSION,
            "count_tables": list(COUNT_TABLES),
            "counts": counts,
        }
        os.replace(tmp, final)  # atomic rename
        manifest_path = final.with_suffix(".manifest.json")
        manifest_tmp = manifest_path.with_suffix(".tmp")
        manifest_tmp.write_text(json.dumps(manifest, ensure_ascii=False, indent=2))
        os.replace(manifest_tmp, manifest_path)
        self._prune()
        self.last_backup_at = manifest["created_at"]
        return {**manifest, "path": str(final),
                "manifest_path": str(manifest_path)}

    def list_backups(self) -> list[dict]:
        out = []
        for manifest_path in sorted(self.backup_dir.glob("*.manifest.json"),
                                    reverse=True):
            try:
                data = json.loads(manifest_path.read_text())
            except (ValueError, OSError):
                continue
            db_file = manifest_path.with_suffix("").with_suffix(".sqlite3")
            out.append({**data, "path": str(db_file),
                        "manifest_path": str(manifest_path)})
        return out

    def _prune(self):
        backups = self.list_backups()
        for old in backups[self.keep:]:
            Path(old["path"]).unlink(missing_ok=True)
            Path(old["manifest_path"]).unlink(missing_ok=True)

    @staticmethod
    def _integrity(path: Path) -> str:
        conn = sqlite3.connect(path)
        try:
            return conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()

    @staticmethod
    def _counts(path: Path) -> dict:
        """Actual counts; a missing expected table is None, not zero."""
        conn = sqlite3.connect(path)
        try:
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                    if t in tables else None
                    for t in COUNT_TABLES}
        finally:
            conn.close()

    @classmethod
    def _verify_counts(cls, path: Path, manifest: dict) -> dict:
        """Compare actual tables/counts with a manifest.

        Current manifests (``counts_version`` present) must record every
        expected table/count.  Older manifests may omit newer counts:
        those are reported NOT_RECORDED/NOT_CHECKED and are not claimed
        to match, while every recorded count must match exactly.  An
        actually missing expected table is always an error under the
        current schema.
        """
        actual = cls._counts(path)
        missing_tables = [t for t, count in actual.items() if count is None]
        if missing_tables:
            raise BackupError(
                f"backup missing expected tables: {missing_tables}")
        # verify() returns actual counts in "counts" plus the originally
        # recorded values in "manifest_counts"; restore must compare
        # against the recorded values so old omitted counts stay unknown.
        recorded = manifest.get("manifest_counts", manifest.get("counts"))
        if recorded is None:
            recorded = {}
        if not isinstance(recorded, dict):
            raise BackupError("backup manifest counts must be an object")
        unknown = sorted(set(recorded) - set(COUNT_TABLES))
        if unknown:
            raise BackupError(f"backup manifest has unknown count tables: {unknown}")
        for table, value in recorded.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise BackupError(f"backup manifest count for {table} is invalid")
        if "counts_version" in manifest:
            if manifest.get("counts_version") != COUNTS_VERSION:
                raise BackupError("unsupported backup counts_version")
            if manifest.get("count_tables") != list(COUNT_TABLES):
                raise BackupError("backup manifest count_tables do not match expected tables")
            missing_counts = [t for t in COUNT_TABLES if t not in recorded]
            if missing_counts:
                raise BackupError(
                    f"backup manifest missing expected counts: {missing_counts}")
        verification = {}
        unchecked = []
        for table in COUNT_TABLES:
            if table not in recorded:
                verification[table] = "NOT_RECORDED"
                unchecked.append(table)
            elif recorded[table] != actual[table]:
                raise BackupError("backup counts do not match manifest")
            else:
                verification[table] = "MATCH"
        return {
            "counts": actual,
            "manifest_counts": dict(recorded),
            "count_verification": verification,
            "unchecked_counts": unchecked,
            "count_verification_status": (
                "NOT_CHECKED" if unchecked else "VERIFIED"),
            "counts_match": not unchecked,
        }

    @classmethod
    def _verify_database_file(cls, path: Path, manifest: dict) -> dict:
        if cls._integrity(path) != "ok":
            raise BackupError("database integrity_check failed")
        conn = sqlite3.connect(path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupError("database foreign key violations")
        finally:
            conn.close()
        return cls._verify_counts(path, manifest)

    def verify(self, backup_path: str | Path) -> dict:
        backup_path = Path(backup_path)
        manifest_path = backup_path.with_suffix(".manifest.json")
        if not backup_path.exists() or not manifest_path.exists():
            raise BackupError("backup or manifest missing")
        manifest = json.loads(manifest_path.read_text())
        if _sha256(backup_path) != manifest.get("sha256"):
            raise BackupError("backup checksum mismatch (file was modified)")
        if manifest.get("schema_version") != SCHEMA_VERSION or \
                manifest.get("schema_checksum") != SCHEMA_CHECKSUM:
            raise BackupError("backup schema does not match this app version")
        if self._integrity(backup_path) != "ok":
            raise BackupError("backup integrity_check failed")
        conn = sqlite3.connect(backup_path)
        try:
            conn.execute("PRAGMA foreign_keys=ON")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupError("backup foreign key violations")
            for label, query in (
                    ("log_id", "SELECT log_id FROM research_log "
                               "GROUP BY log_id HAVING COUNT(*)>1"),
                    ("dedupe_key", "SELECT dedupe_key FROM research_log "
                                   "GROUP BY dedupe_key HAVING COUNT(*)>1"),
                    ("seq", "SELECT entity_type, entity_id, seq FROM research_log "
                            "GROUP BY 1,2,3 HAVING COUNT(*)>1")):
                if conn.execute(query).fetchall():
                    raise BackupError(f"backup duplicate {label}")
            parents = {r[0] for r in conn.execute(
                "SELECT log_id FROM research_log")}
            for (parent,) in conn.execute(
                    "SELECT DISTINCT parent_log_id FROM research_log "
                    "WHERE parent_log_id != ''"):
                if parent not in parents:
                    raise BackupError(f"backup missing parent log {parent}")
        finally:
            conn.close()
        count_result = self._verify_counts(backup_path, manifest)
        return {**manifest, **count_result, "path": str(backup_path)}

    def restore(self, backup_path: str | Path, on_restored=None,
                before_swap=None, health_check=None) -> dict:
        """Verify on a copy, rebuild projections, close live connections
        + checkpoint WAL, swap, health-check; any failure after the swap
        rolls back automatically to the previous DB and reloads it."""
        backup_path = Path(backup_path)
        manifest = self.verify(backup_path)
        work = self.db_path.with_suffix(".restore-tmp.sqlite3")
        shutil.copyfile(backup_path, work)
        try:
            from .engine import ResearchSystem
            from .sqlite_ops import OperationalStore
            from .sqlite_storage import SQLiteResearchStorageAdapter
            adapter = SQLiteResearchStorageAdapter(work)
            ops = OperationalStore(
                self.db_path.parent / "operational.sqlite3")
            system = ResearchSystem(adapter, ops)
            system.recover()
            counts_after = self._counts(work)
            adapter.close()
            recorded = manifest.get("manifest_counts") or {}
            for table in ("research_log", "decision_log"):
                if table in recorded and counts_after[table] != recorded[table]:
                    raise BackupError(
                        "projection rebuild changed log/decision counts")
            # Verify actual tables/integrity/FK on the rebuilt copy too.
            self._verify_database_file(work, manifest)
        except Exception:
            work.unlink(missing_ok=True)
            raise
        rollback = self.db_path.with_suffix(".rollback.sqlite3")
        # Close live connections and checkpoint WAL before touching files,
        # so no stale handle or WAL frame can replay over the restore.
        if before_swap is not None:
            before_swap()
        if self.db_path.exists():
            try:
                conn = sqlite3.connect(self.db_path)
                try:
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    conn.close()
            except sqlite3.Error:
                pass
            os.replace(self.db_path, rollback)
        for suffix in ("-wal", "-shm"):
            Path(str(self.db_path) + suffix).unlink(missing_ok=True)
            Path(str(work) + suffix).unlink(missing_ok=True)
        post_restore = None
        try:
            os.replace(work, self.db_path)
            # Verify the actual restored file, not only the backup copy.
            post_restore = self._verify_database_file(self.db_path, manifest)
            if on_restored is not None:
                on_restored()  # reload live services on the restored DB
            if health_check is not None:
                health = health_check()
                if isinstance(health, dict) and not health.get("ok", True):
                    raise BackupError(f"post-restore health check failed: {health}")
                if health is False:
                    raise BackupError("post-restore health check failed")
        except Exception as exc:
            # Automatic rollback: restored DB aside, previous DB back,
            # stale WAL/SHM removed, services reloaded on the old DB.
            failed = self.db_path.with_suffix(".failed-restore.sqlite3")
            try:
                if self.db_path.exists():
                    os.replace(self.db_path, failed)
                for suffix in ("-wal", "-shm"):
                    Path(str(self.db_path) + suffix).unlink(missing_ok=True)
                if rollback.exists():
                    os.replace(rollback, self.db_path)
                if on_restored is not None:
                    on_restored()
            except Exception as rollback_exc:
                raise BackupError(
                    f"restore failed ({exc}) and rollback failed "
                    f"({rollback_exc}); rollback file: {rollback}") from exc
            raise BackupError(
                f"restore failed and was rolled back: {exc}") from exc
        return {**manifest, **(post_restore or {}),
                "post_restore_verification": post_restore,
                "restored_to": str(self.db_path),
                "rollback_path": str(rollback)}
