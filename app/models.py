"""Domain models for Autonomous Research System v1.0 (Phase 1, mock-only).

Exactly three business levels: Series, Episode, Product.
Episode <-> Product is many-to-many.
"""
from __future__ import annotations

import hashlib
import json
import math
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


def assert_finite_json(value, path="payload") -> None:
    """Reject NaN/Infinity anywhere in a JSON-bound structure.

    Python's json module accepts/emits NaN and Infinity by default even
    though they are not valid JSON; stored research data must never carry
    them (they would also make hashes and readback comparisons unstable).
    """
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"non-finite number at {path}: {value!r}")
    elif isinstance(value, dict):
        for key, item in value.items():
            assert_finite_json(item, f"{path}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            assert_finite_json(item, f"{path}[{index}]")


def strict_json_loads(text: str):
    """json.loads that rejects NaN/Infinity literals and overflow floats."""
    def _reject(constant):
        raise ValueError(f"non-finite JSON constant: {constant}")
    parsed = json.loads(text, parse_constant=_reject)
    assert_finite_json(parsed)
    return parsed


def canonical_hash(data) -> str:
    assert_finite_json(data, "hash_input")
    blob = json.dumps(data, ensure_ascii=False, sort_keys=True,
                      default=str, allow_nan=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


class EntityType(str, Enum):
    SERIES = "series"
    EPISODE = "episode"
    PRODUCT = "product"


TAB_BY_ENTITY = {
    EntityType.SERIES: "SERIES",
    EntityType.EPISODE: "EPISODES",
    EntityType.PRODUCT: "PRODUCTS",
}
ENTITY_BY_TAB = {v: k for k, v in TAB_BY_ENTITY.items()}


class DataLayer(str, Enum):
    RAW_SOURCE = "RAW_SOURCE"
    NORMALIZED = "NORMALIZED"
    ANALYSIS = "ANALYSIS"
    DECISION = "DECISION"


class ResearchStatus(str, Enum):
    NOT_STARTED = "not_started"
    COLLECTING = "collecting"
    EVIDENCE_READY = "evidence_ready"
    ANALYZING = "analyzing"
    ANALYZED = "analyzed"
    NEEDS_MORE_RESEARCH = "needs_more_research"


class WorkflowStatus(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    WAITING_APPROVAL = "waiting_approval"
    PAUSED = "paused"
    RETRYING = "retrying"
    FAILED = "failed"
    COMPLETED = "completed"
    CANCELLED = "cancelled"


class ApprovalStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    REVISION_REQUESTED = "revision_requested"


APPROVAL_FIELDS = {"approval_status", "approved_by", "approved_at", "latest_decision_log_id"}


@dataclass
class ResearchLog:
    """One append-only RESEARCH_LOG record. RAW records are never overwritten."""

    entity_type: EntityType
    entity_id: str
    data_layer: DataLayer
    record_type: str
    payload: dict
    dedupe_key: str
    module: str = "engine"
    module_version: str = "1.0.0"
    source: str = "mock"
    source_url: str = ""
    parent_log_id: str = ""
    log_id: str = field(default_factory=lambda: new_id("log"))
    seq: int = 0  # per-entity sequence, assigned by the store before append
    created_at: str = field(default_factory=now_iso)
    data_origin: str = "mock"  # Phase 1: everything is mock

    @property
    def content_hash(self) -> str:
        return canonical_hash(
            {
                "entity_type": self.entity_type.value,
                "entity_id": self.entity_id,
                "data_layer": self.data_layer.value,
                "record_type": self.record_type,
                "payload": self.payload,
                "parent_log_id": self.parent_log_id,
            }
        )

    def to_row(self) -> dict:
        if not isinstance(self.payload, dict):
            raise ValueError(
                f"payload must be a JSON object, got {type(self.payload).__name__}")
        assert_finite_json(self.payload)
        return {
            "log_id": self.log_id,
            "seq": self.seq,
            "entity_type": self.entity_type.value,
            "entity_id": self.entity_id,
            "data_layer": self.data_layer.value,
            "record_type": self.record_type,
            "parent_log_id": self.parent_log_id,
            "source": self.source,
            "source_url": self.source_url,
            "module": self.module,
            "module_version": self.module_version,
            "dedupe_key": self.dedupe_key,
            "content_hash": self.content_hash,
            "payload_json": json.dumps(self.payload, ensure_ascii=False, sort_keys=True, allow_nan=False),
            "data_origin": self.data_origin,
            "created_at": self.created_at,
        }

    @classmethod
    def from_row(cls, row: dict) -> "ResearchLog":
        payload = strict_json_loads(row["payload_json"])
        if not isinstance(payload, dict):
            raise ValueError(
                f"payload_json must be a JSON object, got {type(payload).__name__}")
        log = cls(
            entity_type=EntityType(row["entity_type"]),
            entity_id=row["entity_id"],
            data_layer=DataLayer(row["data_layer"]),
            record_type=row["record_type"],
            payload=payload,
            dedupe_key=row["dedupe_key"],
            module=row.get("module", "engine"),
            module_version=row.get("module_version", "1.0.0"),
            source=row.get("source", ""),
            source_url=row.get("source_url", ""),
            parent_log_id=row.get("parent_log_id", ""),
            log_id=row["log_id"],
            seq=int(row.get("seq", 0)),
            created_at=row.get("created_at", ""),
            data_origin=row.get("data_origin", "mock"),
        )
        return log


@dataclass(frozen=True)
class ProductLink:
    episode_id: str
    product_id: str
    link_status: str = "candidate"  # candidate link != approved product
