"""Research store: append-only RESEARCH_LOG + snapshot projection.

Write protocol (no assumption of atomic Sheets transactions):
  1. append log row(s) to RESEARCH_LOG
  2. read back by dedupe_key and verify content_hash (recomputed from the
     actual stored row, never trusting the stored hash column alone)
  3. only then update the entity snapshot
  4. read back the snapshot and verify its hash

Three different hashes, do not confuse them:
- content_hash: hash of one immutable log record's canonical content.
- snapshot_hash: hash of a projected snapshot row (derived, rebuildable).
- write_queue payload_hash: operational queue bookkeeping only (SQLite).

DECISION logs are the SOURCE OF TRUTH for approval history/status.
Snapshot approval_status / approved_by / approved_at / latest decision are
rebuilt ONLY from verified DECISION logs during projection. Approval fields
found in a corrupted/partial snapshot are never trusted or reused. Invalid
DECISION records are quarantined (reported, never applied).
"""
from __future__ import annotations

from contextlib import contextmanager
import threading

from .models import (
    APPROVAL_FIELDS,
    TAB_BY_ENTITY,
    ApprovalStatus,
    DataLayer,
    EntityType,
    ResearchLog,
    canonical_hash,
    strict_json_loads,
)
from .sheets_schema import (
    HEADERS, compute_snapshot_hash, normalize_snapshot, serialize_value,
    snapshot_defaults,
)
from .storage_contracts import (
    DuplicateDedupeError,
    PartialWriteError,
    ResearchStorageAdapter,
    SchemaValueError,
    SnapshotWriteError,
    StoreTimeout,
)

_REQUIRED_LOG_FIELDS = (
    "log_id", "seq", "entity_type", "entity_id", "data_layer", "record_type",
    "dedupe_key", "content_hash", "payload_json", "created_at",
)


class VerificationError(Exception):
    pass


def recompute_content_hash(row: dict) -> str:
    """Hash of the canonical immutable content of a stored log row."""
    payload = strict_json_loads(row["payload_json"])
    if not isinstance(payload, dict):
        raise ValueError("payload_json must be a JSON object")
    return canonical_hash({
        "entity_type": row["entity_type"],
        "entity_id": row["entity_id"],
        "data_layer": row["data_layer"],
        "record_type": row["record_type"],
        "payload": payload,
        "parent_log_id": row.get("parent_log_id", "") or "",
    })


class ResearchStore:
    def __init__(self, adapter: ResearchStorageAdapter, ops=None,
                 readback_retries: int = 5):
        # adapter: FakeSheetsAdapter (tests) or GoogleSheetsAdapter (Phase 2)
        # -- both implement the neutral ResearchStorageAdapter contract.
        self.adapter = adapter
        self.ops = ops
        self.readback_retries = readback_retries
        self.quarantined_logs: list[dict] = []
        self._write_mutex = threading.RLock()

    @contextmanager
    def _writer_lease(self):
        """All seq allocation and writes happen under a valid writer lease
        plus an in-process mutex (concurrent threads share one store)."""
        with self._write_mutex:
            if self.ops is None:
                yield
            else:
                with self.ops.writer_lock():
                    self.ops.assert_writer_lease()
                    yield

    # -- verified logs ---------------------------------------------------------
    def _validate_log_row(self, row: dict) -> str | None:
        """Return a problem description, or None if the row is verified."""
        if not isinstance(row, dict):
            return "row_not_object"
        for field_name in _REQUIRED_LOG_FIELDS:
            if row.get(field_name) in (None, ""):
                return f"missing_field:{field_name}"
        for field_name in ("log_id", "entity_id", "record_type",
                           "dedupe_key", "content_hash", "payload_json",
                           "created_at"):
            if not isinstance(row[field_name], str):
                return f"invalid_field_type:{field_name}"
        try:
            entity_type = EntityType(row["entity_type"])
            DataLayer(row["data_layer"])
            if isinstance(row["seq"], bool) or not isinstance(row["seq"], (int, str)):
                return "invalid_seq_type"
            seq = int(row["seq"])
            if isinstance(row["seq"], str) and row["seq"].strip() != str(seq):
                return "invalid_seq_format"
            # Strict JSON: NaN/Infinity literals, overflow floats (1e999)
            # and non-object payloads are corruption, never valid data.
            payload = strict_json_loads(row["payload_json"])
            if not isinstance(payload, dict):
                return "payload_not_object"
            snapshot = payload.get("snapshot", {})
            if not isinstance(snapshot, dict):
                return "payload_snapshot_not_object"
            # Known snapshot fields inside the payload must carry correct
            # internal types (bool/NaN scores, dict/str product_ids or
            # evidence ids, ... are rejected, never silently defaulted).
            tab = TAB_BY_ENTITY[entity_type]
            for key, value in snapshot.items():
                if key in HEADERS[tab]:
                    serialize_value(value, key)
        except (ValueError, TypeError, SchemaValueError) as exc:
            return f"invalid_schema:{exc}"
        if seq <= 0:
            return "invalid_seq"
        try:
            if recompute_content_hash(row) != row["content_hash"]:
                return "content_hash_mismatch"
        except (ValueError, TypeError) as exc:
            return f"invalid_schema:{exc}"
        if row["data_layer"] == DataLayer.DECISION.value:
            problem = self._validate_decision(row, payload)
            if problem:
                return problem
        return None

    @staticmethod
    def _validate_decision(row: dict, payload: dict) -> str | None:
        """Human DECISION (actor=user, source=user) or automation DECISION
        under Káo's pre-authorized policy (actor_type=automation,
        source=policy_engine, policy id/version/hash + authorization).
        Automation never records under the user's identity."""
        decision = payload.get("decision")
        if decision not in (ApprovalStatus.APPROVED.value,
                            ApprovalStatus.REJECTED.value,
                            ApprovalStatus.REVISION_REQUESTED.value):
            return f"decision_invalid_enum:{decision}"
        if not payload.get("decided_at"):
            return "decision_missing_decided_at"
        actor_type = payload.get("actor_type")
        if actor_type == "automation":
            if payload.get("actor") == "user" or row.get("source") != "policy_engine":
                return "decision_automation_identity_invalid"
            for field_name in ("policy_id", "policy_hash", "authorization_id"):
                if not payload.get(field_name):
                    return f"decision_automation_missing_{field_name}"
            if not isinstance(payload.get("policy_version"), int):
                return "decision_automation_missing_policy_version"
            if not isinstance(payload.get("rule_results"), dict):
                return "decision_automation_missing_rule_results"
            return None
        if actor_type not in (None, "human"):
            return f"decision_actor_type_invalid:{actor_type}"
        if payload.get("actor") != "user":
            return "decision_actor_not_user"
        if row.get("source") != "user":
            return "decision_source_not_user"
        return None

    def list_verified_logs(self, entity_type=None, entity_id=None) -> list[dict]:
        """Globally verified logs (P0.3), optionally filtered to one entity.

        Uniqueness of log_id, dedupe_key and (entity_type, entity_id, seq)
        is validated across ALL entities, not just the requested one.
        A log is verified only if its parent (when set) is itself in the
        verified set -- a child of a quarantined DECISION is invalid too.
        Invalid DECISION records and every member of a duplicate
        log_id/dedupe_key/seq group are quarantined (self.quarantined_logs,
        with reasons) and never applied -- no first-row canonical survivor;
        other invalid records raise
        VerificationError. Schema-decode failures (P1.3) are verification
        failures, never silently defaulted.
        """
        try:
            all_rows = self.adapter.list_logs()
        except SchemaValueError as exc:
            raise VerificationError(f"stored log schema decode failed: {exc}") from exc
        problems: dict[int, str] = {}
        # Duplicate groups (P0.3): EVERY row sharing a duplicated log_id,
        # dedupe_key or (entity, seq) is invalid. The first row is never
        # kept as a canonical survivor -- a duplicated identity is
        # ambiguous, so no member of the group can be verified and no
        # child may reference it as a verified parent.
        from collections import Counter
        log_id_counts = Counter(
            row.get("log_id") for row in all_rows
            if isinstance(row.get("log_id"), str) and row.get("log_id"))
        dedupe_counts = Counter(
            row.get("dedupe_key") for row in all_rows
            if isinstance(row.get("dedupe_key"), str) and row.get("dedupe_key"))

        def _seq_key(row):
            try:
                if isinstance(row.get("seq"), bool):
                    return None
                return (row.get("entity_type"), row.get("entity_id"),
                        int(row.get("seq")))
            except (TypeError, ValueError):
                return None

        seq_counts = Counter(
            key for key in (_seq_key(row) for row in all_rows) if key)
        # Duplicate membership is tracked separately from schema validity:
        # a duplicate-group member that is ALSO schema-invalid must still
        # be quarantined/audited as a group member (full group, no member
        # silently dropped from the audit), with both reasons recorded.
        duplicate_reasons: dict[int, list[str]] = {}
        for index, row in enumerate(all_rows):
            reasons = []
            if log_id_counts.get(row.get("log_id"), 0) > 1:
                reasons.append("duplicate_log_id")
            if dedupe_counts.get(row.get("dedupe_key"), 0) > 1:
                reasons.append("duplicate_dedupe_key")
            if seq_counts.get(_seq_key(row), 0) > 1:
                reasons.append("duplicate_seq")
            if reasons:
                duplicate_reasons[index] = reasons
            problem = self._validate_log_row(row)
            if reasons:
                duplicate_problem = "+".join(reasons)
                problem = (f"{duplicate_problem};{problem}" if problem
                           else duplicate_problem)
            if problem is not None:
                problems[index] = problem
        # Parent must be verified, not merely present. Resolve recursively
        # so out-of-order rows and chains through quarantined parents work.
        by_log_id = {}
        for index, row in enumerate(all_rows):
            log_id = row.get("log_id")
            # Duplicated log_ids resolve to nothing: never pick the first
            # row as the canonical parent.
            if log_id_counts.get(log_id, 0) == 1:
                by_log_id[log_id] = index
        verified_indexes: set[int] = set()
        state: dict[int, str] = {}  # index -> "visiting" | "done"

        def is_verified(index: int) -> bool:
            if index in verified_indexes:
                return True
            if index in problems or state.get(index) == "done":
                return False
            if state.get(index) == "visiting":
                problems[index] = "parent_log_cycle"
                return False
            state[index] = "visiting"
            parent_id = all_rows[index].get("parent_log_id") or ""
            ok = True
            if parent_id:
                parent_index = by_log_id.get(parent_id)
                if parent_index is None:
                    problems[index] = (
                        "parent_log_not_verified:duplicate_log_id"
                        if log_id_counts.get(parent_id, 0) > 1
                        else "parent_log_missing")
                    ok = False
                elif not is_verified(parent_index):
                    problems[index] = "parent_log_not_verified"
                    ok = False
            state[index] = "done"
            if ok:
                verified_indexes.add(index)
            return ok

        for index in range(len(all_rows)):
            is_verified(index)
        verified_log_ids = {all_rows[i]["log_id"] for i in verified_indexes}
        quarantined = [
            {**row, "_quarantine_reason": problems[index]}
            for index, row in enumerate(all_rows)
            if index in problems
            and (row.get("data_layer") == DataLayer.DECISION.value
                 or index in duplicate_reasons)]
        self.quarantined_logs = quarantined
        record = getattr(self.adapter, "record_quarantine", None)
        if record is not None and quarantined:
            # Fail closed: quarantine audit persistence is mandatory;
            # a write failure must never silently drop the audit trail.
            try:
                record(quarantined)
            except Exception as exc:
                raise VerificationError(
                    f"quarantine audit write failed: {exc}") from exc
        for index, row in enumerate(all_rows):
            problem = problems.get(index)
            if problem is not None and \
                    row.get("data_layer") != DataLayer.DECISION.value:
                raise VerificationError(
                    f"unverified log {row.get('log_id')}/{row.get('dedupe_key')}: "
                    f"{problem}")
        wanted_type = (entity_type.value if isinstance(entity_type, EntityType)
                       else entity_type)
        verified = [all_rows[i] for i in sorted(verified_indexes)
                    if all_rows[i]["log_id"] in verified_log_ids
                    and (wanted_type is None
                         or all_rows[i]["entity_type"] == wanted_type)
                    and (entity_id is None
                         or all_rows[i]["entity_id"] == entity_id)]
        return sorted(verified, key=lambda r: int(r["seq"]))

    def _find_verified(self, log: ResearchLog) -> dict | None:
        for _ in range(self.readback_retries):
            try:
                row = self.adapter.find_log_by_dedupe(log.dedupe_key)
            except SchemaValueError as exc:
                raise VerificationError(
                    f"stored log {log.dedupe_key} schema decode failed: {exc}"
                ) from exc
            if row is not None:
                # Recompute from the actual stored row; comparing only the
                # stored hash column would accept payload corruption.
                problem = self._validate_log_row(row)
                if problem is not None:
                    raise VerificationError(
                        f"stored log {log.dedupe_key} failed verification: {problem}")
                if row["content_hash"] != log.content_hash or \
                        row["log_id"] != log.log_id:
                    raise VerificationError(
                        f"content mismatch for dedupe_key {log.dedupe_key}: "
                        "same dedupe_key, different content")
                return row
        return None

    def _assert_unique_identity(self, logs: list[ResearchLog]) -> None:
        """Raise if any batch log_id/dedupe_key already exists more than
        once in the store (duplicate group = ambiguous, no canonical row)."""
        from collections import Counter
        try:
            rows = self.adapter.list_logs()
        except SchemaValueError as exc:
            raise VerificationError(
                f"stored log schema decode failed: {exc}") from exc
        log_id_counts = Counter(r.get("log_id") for r in rows)
        dedupe_counts = Counter(r.get("dedupe_key") for r in rows)
        for log in logs:
            if log_id_counts.get(log.log_id, 0) > 1:
                raise VerificationError(
                    f"duplicate_log_id in store: {log.log_id} "
                    f"({log_id_counts[log.log_id]} rows, none canonical)")
            if dedupe_counts.get(log.dedupe_key, 0) > 1:
                raise VerificationError(
                    f"duplicate_dedupe_key in store: {log.dedupe_key} "
                    f"({dedupe_counts[log.dedupe_key]} rows, none canonical)")

    # -- log append + readback verification ----------------------------------
    def append_log_verified(self, log: ResearchLog) -> dict:
        """Append one log idempotently; safe to retry after any failure.
        Retry keeps the same log_id, dedupe_key and seq."""
        return self.append_logs_verified([log])[0]

    def append_logs_verified(self, logs: list[ResearchLog]) -> list[dict]:
        with self._writer_lease():
            return self._append_logs_verified_locked(logs)

    def _append_logs_verified_locked(self, logs: list[ResearchLog]) -> list[dict]:
        # Pre-check duplicates inside the input batch before any write.
        batch_dedupe = [log.dedupe_key for log in logs]
        if len(set(batch_dedupe)) != len(batch_dedupe):
            raise DuplicateDedupeError(sorted(
                {d for d in batch_dedupe if batch_dedupe.count(d) > 1}))
        batch_log_ids = [log.log_id for log in logs]
        if len(set(batch_log_ids)) != len(batch_log_ids):
            raise VerificationError("duplicate log_id inside input batch")
        for log in logs:
            if isinstance(log.seq, bool) or not isinstance(log.seq, int) \
                    or log.seq < 0:
                raise VerificationError(
                    f"invalid preset seq {log.seq!r} for {log.dedupe_key}: "
                    "seq must be a non-negative int (0 = auto-assign)")
            if not isinstance(log.payload, dict):
                raise VerificationError(
                    f"payload for {log.dedupe_key} must be a JSON object")
        preset_seq = [(log.entity_type.value, log.entity_id, log.seq)
                      for log in logs if log.seq]
        if len(set(preset_seq)) != len(preset_seq):
            raise VerificationError(
                "duplicate (entity_type, entity_id, seq) inside input batch")
        # A pre-existing duplicate group for any batch log_id/dedupe_key
        # is ambiguous: never adopt the first row as canonical (P0.3).
        self._assert_unique_identity(logs)
        # Adopt already-committed logs first (idempotent retry); same
        # dedupe_key with different content is a verification failure.
        # Retry preserves log_id, dedupe_key and seq.
        captured: dict[str, dict] = {}
        pending = []
        for log in logs:
            try:
                existing_row = self.adapter.find_log_by_dedupe(log.dedupe_key)
            except SchemaValueError as exc:
                raise VerificationError(
                    f"stored log {log.dedupe_key} schema decode failed: {exc}"
                ) from exc
            if existing_row is not None:
                captured[log.dedupe_key] = self._find_verified(log)
                log.seq = int(existing_row["seq"])
            else:
                pending.append(log)
        # P0.1 batch seq allocation under the writer lease: read the current
        # max seq ONCE per entity, then assign incrementally from a
        # next_seq counter so logs in one batch get consecutive seq values.
        entities = {(log.entity_type, log.entity_id) for log in pending}
        next_seq: dict[tuple, int] = {}
        existing_seq: dict[tuple, set] = {}
        for entity_type, entity_id in entities:
            rows = self.list_verified_logs(entity_type, entity_id)
            existing_seq[(entity_type, entity_id)] = {
                int(r["seq"]) for r in rows}
            next_seq[(entity_type, entity_id)] = (
                max(existing_seq[(entity_type, entity_id)], default=0) + 1)
        # Mixed auto/preset batches (P0.1): preset seq values are reserved
        # up front so an auto-assigned log earlier in the batch can never
        # collide with a later preset. Defined order: batch order is the
        # allocation order; a preset seq is kept as-is and acts as a jump
        # (later auto logs continue after it), while an auto log whose
        # next candidate is reserved skips ahead past the reservation.
        # Example with existing max 4: [auto, preset 5, auto] -> [6, 5, 7];
        # with existing max 1: [auto, preset 5, auto] -> [2, 5, 6].
        reserved_seq: dict[tuple, set] = {}
        for log in pending:
            if log.seq:
                reserved_seq.setdefault(
                    (log.entity_type, log.entity_id), set()).add(log.seq)
        for log in pending:
            key = (log.entity_type, log.entity_id)
            if log.seq:
                if log.seq in existing_seq[key]:
                    raise VerificationError(
                        f"seq {log.seq} already exists for "
                        f"{log.entity_type.value}/{log.entity_id}")
                next_seq[key] = max(next_seq[key], log.seq + 1)
            else:
                candidate = next_seq[key]
                while candidate in reserved_seq.get(key, set()):
                    candidate += 1
                log.seq = candidate
                next_seq[key] = candidate + 1
        assigned = [(log.entity_type.value, log.entity_id, log.seq)
                    for log in pending]
        if len(set(assigned)) != len(assigned):
            raise VerificationError(
                "duplicate (entity_type, entity_id, seq) after allocation")
        queue_ids = []
        if self.ops:
            queue_ids = [self.ops.enqueue_write(l.dedupe_key, l.to_row())
                         for l in pending]
        last_error = None
        for _attempt in range(4):
            if not pending:
                break
            if self.ops:
                # P1.2: lease validity checked immediately before the
                # external write (assert also heartbeats/extends it).
                self.ops.assert_writer_lease()
            try:
                self.adapter.append_logs([l.to_row() for l in pending])
            except DuplicateDedupeError:
                pass  # already present: fall through to readback adoption
            except (StoreTimeout, PartialWriteError) as exc:
                last_error = exc  # outcome may be ambiguous: verify by readback
            still_pending = []
            for log in pending:
                row = self._find_verified(log)
                if row is None:
                    still_pending.append(log)
                else:
                    captured[log.dedupe_key] = row
            pending = still_pending
        if pending:
            raise VerificationError(
                f"could not verify log(s) {[l.dedupe_key for l in pending]}: "
                f"{last_error}")
        # If the append somehow produced a duplicate identity group,
        # surface it instead of acking/adopting the first row.
        self._assert_unique_identity(logs)
        for qid in queue_ids:
            self.ops.ack_write(qid)
        # Return rows captured during retry; no final stale re-read that
        # could return None after a successful verification.
        return [captured[l.dedupe_key] for l in logs]

    # -- snapshot projection ---------------------------------------------------
    def project_snapshot(self, entity_type: EntityType, entity_id: str,
                         rows: list[dict] | None = None) -> dict | None:
        """Deterministically rebuild a snapshot from VERIFIED logs only.

        Exact schema field set per tab (P0.2): product_ids only exists on
        EPISODES; non-schema payload fields are dropped. Approval fields
        come ONLY from verified DECISION logs. Any approval fields in other
        payloads (or a corrupt snapshot) are ignored, and invalid DECISION
        records are quarantined, never applied.
        """
        if rows is None:
            rows = self.list_verified_logs(entity_type, entity_id)
        if not rows:
            return None
        tab = TAB_BY_ENTITY[entity_type]
        allowed = set(HEADERS[tab])
        snapshot = snapshot_defaults(tab)
        snapshot.update({
            "id": entity_id,
            "entity_type": entity_type.value,
            "approval_status": ApprovalStatus.PENDING.value,
        })
        applied = 0
        last_log_id = ""
        for row in rows:
            log = ResearchLog.from_row(row)
            fields = dict(log.payload.get("snapshot", {}))
            if log.data_layer == DataLayer.DECISION:
                decision = log.payload["decision"]
                snapshot["approval_status"] = decision
                snapshot["approved_by"] = (
                    log.payload.get("actor_id") or log.payload.get("actor", ""))
                snapshot["approved_at"] = log.payload.get("decided_at", log.created_at)
                snapshot["latest_decision_log_id"] = log.log_id
                snapshot["latest_decision"] = decision
                for key, value in fields.items():
                    if key in allowed and key not in APPROVAL_FIELDS:
                        snapshot[key] = value
            else:
                for key, value in fields.items():
                    if key in APPROVAL_FIELDS or key not in allowed:
                        continue  # AI/module payloads can never set approval
                    snapshot[key] = value
            applied += 1
            last_log_id = log.log_id
        snapshot["id"] = entity_id
        snapshot["entity_type"] = entity_type.value
        snapshot["version"] = applied
        snapshot["last_applied_log_id"] = last_log_id
        snapshot = normalize_snapshot(tab, snapshot)
        snapshot["snapshot_hash"] = compute_snapshot_hash(tab, snapshot)
        return snapshot

    def apply_snapshot(self, entity_type: EntityType, entity_id: str) -> dict:
        with self._writer_lease():
            return self._apply_snapshot_locked(entity_type, entity_id)

    def _apply_snapshot_locked(self, entity_type: EntityType, entity_id: str) -> dict:
        projected = self.project_snapshot(entity_type, entity_id)
        if projected is None:
            raise VerificationError(f"no logs for {entity_type.value}/{entity_id}")
        tab = TAB_BY_ENTITY[entity_type]
        try:
            current = self.adapter.get_snapshot(tab, entity_id)
        except SchemaValueError:
            current = None  # corrupt stored cell: rebuild from verified logs
        if current and not current.get("_partial"):
            try:
                normalized_current = normalize_snapshot(tab, current)
                # P0.2: recompute hash from actual stored fields. A mutated
                # data cell retaining the old snapshot_hash is corrupt and
                # must be rebuilt, never trusted by hash-column comparison.
                actual_hash = compute_snapshot_hash(tab, current)
            except SchemaValueError:
                normalized_current, actual_hash = None, None
            if (normalized_current == projected
                    and actual_hash == projected["snapshot_hash"]
                    and current.get("snapshot_hash") == actual_hash):
                return normalized_current
        if self.ops:
            # P1.2: lease checked immediately before the external write.
            self.ops.assert_writer_lease()
        self.adapter.upsert_snapshot(tab, projected)
        try:
            readback = self.adapter.get_snapshot(tab, entity_id)
            normalized_readback = (
                normalize_snapshot(tab, readback) if readback else None)
            readback_hash = (
                compute_snapshot_hash(tab, readback) if readback else None)
        except SchemaValueError as exc:
            raise VerificationError(
                f"snapshot readback schema decode failed for {entity_id}: {exc}"
            ) from exc
        if (normalized_readback != projected
                or readback_hash != projected["snapshot_hash"]
                or not readback
                or readback.get("snapshot_hash") != readback_hash):
            raise VerificationError(f"snapshot readback mismatch for {entity_id}")
        return normalized_readback

    def commit_log_and_snapshot(self, log: ResearchLog) -> dict:
        """Append + projection. On SQLite both happen in ONE transaction
        (crash atomicity); other adapters keep append->verify->snapshot."""
        with self._writer_lease():
            atomic = getattr(self.adapter, "append_logs_and_snapshot", None)
            if atomic is None:
                self._append_logs_verified_locked([log])
                return self._apply_snapshot_locked(log.entity_type, log.entity_id)
            existing = self.adapter.find_log_by_dedupe(log.dedupe_key)
            if existing is not None:
                self._find_verified(log)
                return self._apply_snapshot_locked(log.entity_type, log.entity_id)
            self._assert_unique_identity([log])
            if isinstance(log.seq, bool) or not isinstance(log.seq, int) or log.seq < 0:
                raise VerificationError(f"invalid preset seq {log.seq!r}")
            verified = self.list_verified_logs(log.entity_type, log.entity_id)
            if not log.seq:
                log.seq = max((int(r["seq"]) for r in verified), default=0) + 1
            elif log.seq in {int(r["seq"]) for r in verified}:
                raise VerificationError(
                    f"seq {log.seq} already exists for "
                    f"{log.entity_type.value}/{log.entity_id}")
            row = log.to_row()
            problem = self._validate_log_row(row)
            if problem is not None:
                raise VerificationError(f"refusing to commit invalid log: {problem}")
            projected = self.project_snapshot(
                log.entity_type, log.entity_id, rows=[*verified, row])
            tab = TAB_BY_ENTITY[log.entity_type]
            if self.ops:
                self.ops.assert_writer_lease()
            atomic([row], tab, projected)
            readback = self.get_snapshot(log.entity_type, log.entity_id)
            if readback != projected:
                raise VerificationError(
                    f"snapshot readback mismatch for {log.entity_id}")
            return readback

    def verified_evidence_log_ids(self, entity_type: EntityType,
                                  entity_id: str) -> list[str]:
        """Mu-confirmed evidence set, explicitly built — never inferred
        from record type alone.

        A raw Claude result enters the set ONLY when an accepted
        mu_validation record confirms it, via its parent_log_id and/or
        the validation payload's confirmed_evidence_log_ids list.
        mu_normalize/mu_evaluate records enter only when their parent
        chain leads to a confirmed raw result or an accepted validation.
        Rejected/insufficient rounds contribute nothing. DECISION logs
        and last_applied_log_id are never evidence.
        """
        rows = self.list_verified_logs(entity_type, entity_id)
        by_id = {r["log_id"]: r for r in rows}
        confirmed_raw: set[str] = set()
        accepted_validations: set[str] = set()
        for row in rows:
            if row.get("record_type") != "mu_validation":
                continue
            payload = strict_json_loads(row["payload_json"])
            validation = payload.get("validation") or {}
            if validation.get("accepted") is not True:
                continue
            accepted_validations.add(row["log_id"])
            candidates = []
            parent_id = row.get("parent_log_id") or ""
            if parent_id:
                candidates.append(parent_id)
            for key in ("confirmed_evidence_log_ids", "evidence_log_ids"):
                value = payload.get(key)
                if isinstance(value, list):
                    candidates.extend(v for v in value if isinstance(v, str))
                value = validation.get(key)
                if isinstance(value, list):
                    candidates.extend(v for v in value if isinstance(v, str))
            for candidate in candidates:
                target = by_id.get(candidate)
                if target is not None and \
                        target.get("record_type") == "claude_research_result" and \
                        target.get("data_layer") != DataLayer.DECISION.value:
                    confirmed_raw.add(candidate)
        if not accepted_validations:
            return []

        def chain_confirmed(row) -> bool:
            seen = set()
            current = row
            while current is not None:
                cid = current["log_id"]
                if cid in seen:
                    return False
                seen.add(cid)
                if cid in confirmed_raw or cid in accepted_validations:
                    return True
                parent_id = current.get("parent_log_id") or ""
                current = by_id.get(parent_id) if parent_id else None
            return False

        ids = []
        for row in rows:  # seq order preserved
            if row.get("data_layer") == DataLayer.DECISION.value:
                continue
            record_type = row.get("record_type")
            if record_type == "claude_research_result":
                if row["log_id"] in confirmed_raw:
                    ids.append(row["log_id"])
            elif record_type == "mu_validation":
                if row["log_id"] in accepted_validations:
                    ids.append(row["log_id"])
            elif record_type in ("mu_normalize", "mu_evaluate"):
                if chain_confirmed(row):
                    ids.append(row["log_id"])
        return ids

    def recover_entity(self, entity_type: EntityType, entity_id: str) -> dict:
        """Recovery after a crash: rebuild snapshot from verified logs.
        Creates no new logs; approval only from verified DECISION logs."""
        return self.apply_snapshot(entity_type, entity_id)

    def recover_all(self) -> list[dict]:
        seen = {}
        for row in self.adapter.list_logs():
            seen[(row["entity_type"], row["entity_id"])] = True
        return [self.recover_entity(EntityType(t), i) for (t, i) in sorted(seen)]

    # -- reads -----------------------------------------------------------------
    def get_snapshot(self, entity_type: EntityType, entity_id: str) -> dict | None:
        tab = TAB_BY_ENTITY[entity_type]
        try:
            row = self.adapter.get_snapshot(tab, entity_id)
            return normalize_snapshot(tab, row) if row else None
        except SchemaValueError as exc:
            raise VerificationError(
                f"snapshot schema decode failed for {entity_id}: {exc}") from exc

    def list_snapshots(self, entity_type: EntityType) -> list[dict]:
        tab = TAB_BY_ENTITY[entity_type]
        try:
            return [normalize_snapshot(tab, row)
                    for row in self.adapter.list_snapshots(tab)]
        except SchemaValueError as exc:
            raise VerificationError(
                f"snapshot schema decode failed for {tab}: {exc}") from exc

    def list_logs(self, entity_type=None, entity_id=None) -> list[dict]:
        try:
            return self.adapter.list_logs(
                entity_type.value if isinstance(entity_type, EntityType) else entity_type,
                entity_id,
            )
        except SchemaValueError as exc:
            raise VerificationError(
                f"stored log schema decode failed: {exc}") from exc
