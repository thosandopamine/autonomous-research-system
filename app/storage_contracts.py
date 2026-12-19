"""Neutral research-storage adapter contract (P2.0).

ResearchStore depends only on this module -- never on a concrete adapter.
FakeSheetsAdapter (tests/Phase 1) and GoogleSheetsAdapter (Phase 2) both
implement ResearchStorageAdapter and raise these shared exceptions.

Adapter contract (both implementations):
- NO atomicity is assumed across append + snapshot update. The store
  protocol is: append log -> readback verify -> snapshot update -> verify.
- An exception does NOT mean "not written": a timeout may fire after the
  write committed. Callers reconcile by readback (dedupe_key/content_hash),
  never by blind retry-append.
- append_logs must reject duplicate dedupe_keys (including duplicates
  inside one batch) instead of writing them twice.
- RESEARCH_LOG is append-only; snapshots are projections, updated by
  entity ID (row position is only an addressing detail).
- Schema mismatch refuses writes; adapters never auto-fix structure.
"""
from __future__ import annotations

from typing import Protocol, runtime_checkable


class StoreError(Exception):
    pass


class StoreTimeout(StoreError):
    """Timeout; `committed` is None when the outcome is ambiguous."""

    def __init__(self, message="store timeout", committed=None):
        super().__init__(message)
        self.committed = committed


class PartialWriteError(StoreError):
    def __init__(self, written_dedupe_keys):
        super().__init__(
            f"partial batch write: {len(written_dedupe_keys)} row(s) written")
        self.written_dedupe_keys = list(written_dedupe_keys)


class DuplicateDedupeError(StoreError):
    def __init__(self, dedupe_keys):
        super().__init__(f"duplicate dedupe_key(s): {dedupe_keys}")
        self.dedupe_keys = list(dedupe_keys)


class SnapshotWriteError(StoreError):
    pass


# P1.2: a single external transport call must finish (or time out) well
# inside the writer lease. Lease TTL is 5x the transport timeout, leaving a
# 240s safety margin; storage also re-checks/heartbeats the lease
# immediately before every external write.
TRANSPORT_TIMEOUT_SECONDS = 60.0
WRITER_LEASE_TTL_SECONDS = 300.0
WRITER_LEASE_SAFETY_MARGIN_SECONDS = (
    WRITER_LEASE_TTL_SECONDS - TRANSPORT_TIMEOUT_SECONDS)


class SchemaValueError(StoreError):
    """A stored cell cannot be decoded as its schema type.

    Distinct from a valid empty cell: corrupt list/int/float/JSON values
    must surface as verification failures, never silently default.
    """


class SchemaMismatchError(StoreError):
    """Spreadsheet structure does not match the canonical schema.

    Raised instead of auto-fixing: a mismatched Master/test spreadsheet is
    a stop-and-report condition, never something an adapter repairs.
    """


@runtime_checkable
class ResearchStorageAdapter(Protocol):
    """Storage interface used by ResearchStore (Fake and Google alike)."""

    def health_check(self) -> dict: ...
    def validate_schema(self) -> None: ...
    def append_logs(self, rows: list[dict]) -> list[str]: ...
    def find_log_by_dedupe(self, dedupe_key: str) -> dict | None: ...
    def list_logs(self, entity_type: str | None = None,
                  entity_id: str | None = None) -> list[dict]: ...
    def get_snapshot(self, tab: str, entity_id: str) -> dict | None: ...
    def list_snapshots(self, tab: str) -> list[dict]: ...
    def upsert_snapshot(self, tab: str, row: dict) -> None: ...
