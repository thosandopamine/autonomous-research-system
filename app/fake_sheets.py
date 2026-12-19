"""Fake Sheets Adapter (Phase 1 ONLY).

Implements the same interface the real Google Sheets adapter will use in
Phase 2, against four tables: SERIES, EPISODES, PRODUCTS, RESEARCH_LOG.

It can simulate: batch write, partial batch failure, timeout before commit,
timeout after commit (ambiguous), delayed/stale readback, duplicate
dedupe_key detection, and snapshot update failure / partial snapshot write.

State may persist to a local JSON file purely so tests can simulate an
external store surviving an app restart. That file is a FAKE/MOCK fixture,
never a business data store.
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

TABLES = ("SERIES", "EPISODES", "PRODUCTS", "RESEARCH_LOG")

# Shared adapter exceptions live in the neutral contract module; re-exported
# here only for backward-compatible imports in older tests.
from .storage_contracts import (  # noqa: E402,F401
    DuplicateDedupeError, PartialWriteError, SnapshotWriteError, StoreError,
    StoreTimeout,
)
from .sheets_schema import SCHEMA_VERSION, dict_to_row  # noqa: E402


class FakeSheetsAdapter:
    def __init__(self, state_path: str | Path | None = None):
        self.state_path = Path(state_path) if state_path else None
        self.tables: dict[str, list[dict]] = {t: [] for t in TABLES}
        # Fault-injection knobs (consumed as they fire).
        self.faults = {
            "timeout_before_commit": 0,   # raise before writing anything
            "timeout_after_commit": 0,    # write, then raise (ambiguous)
            "partial_batch_after": None,  # write only first N rows, then fail
            "stale_readback_calls": 0,    # find-by-dedupe returns None N times
            "snapshot_fail": 0,           # snapshot update raises, writes nothing
            "snapshot_partial": 0,        # snapshot update writes a corrupt row, raises
        }
        if self.state_path and self.state_path.exists():
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            for t in TABLES:
                self.tables[t] = data.get(t, [])

    # -- persistence of the fake fixture ------------------------------------
    def _persist(self):
        if self.state_path:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            self.state_path.write_text(
                json.dumps(self.tables, ensure_ascii=False, indent=1,
                           allow_nan=False), encoding="utf-8"
            )

    schema_version = SCHEMA_VERSION

    def health_check(self) -> dict:
        return {"ok": True, "adapter": "fake_sheets",
                "schema_version": self.schema_version,
                "tables": {t: len(self.tables[t]) for t in TABLES}}

    def validate_schema(self) -> None:
        for tab in TABLES:
            if tab not in self.tables:
                raise StoreError(f"fake table {tab} missing")

    # -- corruption fault injection (P2.0 verified-log tests) -----------------
    def corrupt_log(self, dedupe_key: str, **changes) -> dict:
        """Mutate a stored log row in place (payload/hash/fields) to simulate
        sheet corruption. Returns the corrupted row."""
        for row in self.tables["RESEARCH_LOG"]:
            if row["dedupe_key"] == dedupe_key:
                row.update(changes)
                self._persist()
                return copy.deepcopy(row)
        raise KeyError(dedupe_key)

    def inject_log_row(self, row: dict) -> None:
        """Insert a raw log row bypassing dedupe checks (duplicate log_id/seq,
        invalid DECISION, missing fields...)."""
        self.tables["RESEARCH_LOG"].append(copy.deepcopy(row))
        self._persist()

    def set_fault(self, name, value):
        if name not in self.faults:
            raise KeyError(f"unknown fault {name}")
        self.faults[name] = value

    # -- RESEARCH_LOG --------------------------------------------------------
    def append_logs(self, rows: list[dict]) -> list[str]:
        """Batch-append log rows. Returns written dedupe_keys."""
        seen = {}
        internal_dupes = []
        for r in rows:
            if r["dedupe_key"] in seen:
                internal_dupes.append(r["dedupe_key"])
            seen[r["dedupe_key"]] = r
        if internal_dupes:
            raise DuplicateDedupeError(sorted(set(internal_dupes)))
        for r in rows:  # strict schema, same as Google adapter serialize
            dict_to_row("RESEARCH_LOG", r)
        existing = {r["dedupe_key"]: r for r in self.tables["RESEARCH_LOG"]}
        dupes = [r["dedupe_key"] for r in rows if r["dedupe_key"] in existing]
        if dupes:
            raise DuplicateDedupeError(dupes)
        if self.faults["timeout_before_commit"] > 0:
            self.faults["timeout_before_commit"] -= 1
            raise StoreTimeout("timeout before commit", committed=False)
        partial = self.faults["partial_batch_after"]
        if partial is not None:
            self.faults["partial_batch_after"] = None
            written = rows[:partial]
            self.tables["RESEARCH_LOG"].extend(copy.deepcopy(written))
            self._persist()
            raise PartialWriteError([r["dedupe_key"] for r in written])
        self.tables["RESEARCH_LOG"].extend(copy.deepcopy(rows))
        self._persist()
        if self.faults["timeout_after_commit"] > 0:
            self.faults["timeout_after_commit"] -= 1
            raise StoreTimeout("timeout after commit (ambiguous)", committed=None)
        return [r["dedupe_key"] for r in rows]

    def find_log_by_dedupe(self, dedupe_key: str) -> dict | None:
        if self.faults["stale_readback_calls"] > 0:
            self.faults["stale_readback_calls"] -= 1
            return None  # stale read: row may exist but is not visible yet
        for row in self.tables["RESEARCH_LOG"]:
            if row["dedupe_key"] == dedupe_key:
                return copy.deepcopy(row)
        return None

    def list_logs(self, entity_type: str | None = None, entity_id: str | None = None) -> list[dict]:
        rows = self.tables["RESEARCH_LOG"]
        if entity_type:
            rows = [r for r in rows if r["entity_type"] == entity_type]
        if entity_id:
            rows = [r for r in rows if r["entity_id"] == entity_id]
        def _sort_key(r):
            try:
                seq = int(r["seq"]) if not isinstance(r.get("seq"), bool) else 0
            except (TypeError, ValueError, OverflowError):
                seq = 0  # corrupt seq: storage validation will reject it
            return (str(r.get("entity_id", "")), seq)
        return copy.deepcopy(sorted(rows, key=_sort_key))

    # -- Snapshots (SERIES / EPISODES / PRODUCTS) ----------------------------
    def get_snapshot(self, tab: str, entity_id: str) -> dict | None:
        for row in self.tables[tab]:
            if row.get("id") == entity_id:
                return copy.deepcopy(row)
        return None

    def list_snapshots(self, tab: str) -> list[dict]:
        return copy.deepcopy(self.tables[tab])

    def upsert_snapshot(self, tab: str, row: dict) -> None:
        if self.faults["snapshot_fail"] > 0:
            self.faults["snapshot_fail"] -= 1
            raise SnapshotWriteError("snapshot update failed (nothing written)")
        if self.faults["snapshot_partial"] > 0:
            self.faults["snapshot_partial"] -= 1
            corrupt = {
                "id": row["id"],
                "title": row.get("title", ""),
                # Deliberately bogus approval data in a partial/corrupt write.
                # Recovery must NEVER trust approval fields from a snapshot.
                "approval_status": "approved",
                "approved_by": "corrupt-partial-write",
                "approved_at": "1970-01-01T00:00:00+00:00",
                "version": row.get("version", 0),
                "last_applied_log_id": row.get("last_applied_log_id", ""),
                "_partial": True,
            }
            self._replace(tab, corrupt)
            self._persist()
            raise SnapshotWriteError("snapshot update partially written (corrupt row)")
        dict_to_row(tab, row)  # strict schema before writing
        self._replace(tab, copy.deepcopy(row))
        self._persist()

    def _replace(self, tab: str, row: dict):
        rows = self.tables[tab]
        for i, existing in enumerate(rows):
            if existing.get("id") == row["id"]:
                rows[i] = row
                return
        rows.append(row)
