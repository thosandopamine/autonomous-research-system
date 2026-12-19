"""Canonical Google Sheets schema (Phase 2).

Fixed headers for the four tabs. Serialization is deterministic: lists/dicts
become JSON strings, None becomes an empty cell, numbers stay numbers.
Deserialization restores ints/floats/lists for known fields so a row read
back from Sheets compares equal to the dict that was written.
"""
from __future__ import annotations

import json
import math

from .models import assert_finite_json, canonical_hash, strict_json_loads
from .storage_contracts import (  # noqa: F401  (re-export)
    SchemaMismatchError, SchemaValueError)

# P1.1: v2 is a NEW spreadsheet identity. The v1 spreadsheet (schema v1
# headers, partial mock data) is never reused or repaired.
TEST_SPREADSHEET_TITLE = "ARS_PHASE2_INTEGRATION_TEST_V2"
LEGACY_TEST_SPREADSHEET_TITLE = "ARS_PHASE2_INTEGRATION_TEST"
# Canonical Master identity. Reaching it requires BOTH allow_master=True
# AND expected_title == MASTER_SPREADSHEET_TITLE (explicit, separate grant);
# no other title is writable in either mode.
MASTER_SPREADSHEET_TITLE = "ARS_MASTER"
SCHEMA_VERSION = 2

_BASE_SNAPSHOT_HEADERS = [
    "id", "entity_type", "title", "summary",
    "research_status", "workflow_status",
    "approval_status", "approved_by", "approved_at",
    "latest_decision", "latest_decision_log_id",
    "score", "recommendation", "data_quality", "evidence_count",
    "error",
    "version", "last_applied_log_id", "snapshot_hash",
]

_EPISODE_EXTRA_HEADERS = [
    "series_id", "product_ids",
    "editorial_summary", "editorial_angle", "cultural_notes",
    "editorial_score", "editorial_evidence_log_ids",
    "commercial_summary", "integration_position", "integration_method",
    "affiliate_opportunity", "commercial_score", "commercial_evidence_log_ids",
]

HEADERS: dict[str, list[str]] = {
    "SERIES": list(_BASE_SNAPSHOT_HEADERS),
    "EPISODES": (
        _BASE_SNAPSHOT_HEADERS[:4]
        + _EPISODE_EXTRA_HEADERS
        + _BASE_SNAPSHOT_HEADERS[4:]
    ),
    "PRODUCTS": list(_BASE_SNAPSHOT_HEADERS),
    "RESEARCH_LOG": [
        "log_id", "seq", "entity_type", "entity_id", "data_layer",
        "record_type", "parent_log_id", "source", "source_url",
        "module", "module_version", "dedupe_key", "content_hash",
        "data_origin", "created_at", "payload_json",
    ],
}

TABLES = tuple(HEADERS)

_INT_FIELDS = {"seq", "version", "evidence_count"}
_FLOAT_FIELDS = {"score", "editorial_score", "commercial_score"}
_LIST_FIELDS = {"product_ids", "editorial_evidence_log_ids",
                "commercial_evidence_log_ids"}


def _value_error(header, value, expected):
    return SchemaValueError(
        f"invalid cell for {header!r}: expected {expected}, got {value!r}")


def _parse_json_strict(header, value):
    try:
        return strict_json_loads(value)
    except (ValueError, TypeError) as exc:
        raise _value_error(header, value, "strict JSON (finite numbers only)") from exc


def serialize_value(value, header: str | None = None):
    """Serialize one internal value, strictly typed when header is known.

    Valid empty is None/"" (or [] for list fields). Wrong internal types are
    rejected before any write instead of being coerced into corrupt cells.
    """
    if header in _LIST_FIELDS:
        if value is None or value == "":
            return "[]"
        if not isinstance(value, list) or not all(
                isinstance(item, str) for item in value):
            raise _value_error(header, value, "list[str]")
        return json.dumps(value, ensure_ascii=False, sort_keys=True)
    if header in _INT_FIELDS:
        if value is None or value == "":
            return ""
        if isinstance(value, bool) or not isinstance(value, int):
            raise _value_error(header, value, "int")
        return value
    if header in _FLOAT_FIELDS:
        if value is None or value == "":
            return ""
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _value_error(header, value, "number or None")
        if isinstance(value, float) and not math.isfinite(value):
            raise _value_error(header, value, "finite number or None")
        return value
    if header is not None:
        if value is None:
            return ""
        if not isinstance(value, str):
            raise _value_error(header, value, "str")
        if header == "payload_json" and value != "":
            parsed = _parse_json_strict(header, value)
            if not isinstance(parsed, dict):
                raise _value_error(header, value, "JSON object string")
        return value
    if value is None:
        return ""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            raise _value_error(header, value, "finite number")
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, (list, dict)):
        try:
            assert_finite_json(value)
            return json.dumps(value, ensure_ascii=False, sort_keys=True,
                              allow_nan=False)
        except ValueError as exc:
            raise _value_error(header, value, "strict JSON value") from exc
    raise _value_error(header, value, "str/int/float/bool/list/dict/None")


def deserialize_value(header: str, value):
    """Decode one stored cell strictly (P1.3).

    Valid empty cells decode to the field default ([] / 0 / None / "").
    Invalid types, malformed JSON, non-list JSON, non-integral ints and
    non-numeric floats raise SchemaValueError -- they are data corruption /
    data loss, never silently defaulted during verify or readback.
    """
    if value is None:
        value = ""
    if header in _LIST_FIELDS:
        if value == "":
            return []
        if isinstance(value, list):
            parsed = value
        elif isinstance(value, str):
            parsed = _parse_json_strict(header, value)
        else:
            raise _value_error(header, value, "JSON list[str]")
        if not isinstance(parsed, list) or not all(
                isinstance(item, str) for item in parsed):
            raise _value_error(header, value, "JSON list[str]")
        return list(parsed)
    if header in _INT_FIELDS:
        if value == "":
            return 0
        if isinstance(value, bool):
            raise _value_error(header, value, "int")
        if isinstance(value, int):
            return value
        if isinstance(value, float):
            if math.isfinite(value) and value.is_integer():
                return int(value)
            raise _value_error(header, value, "finite integral number")
        if isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError as exc:
                raise _value_error(header, value, "int") from exc
            if math.isfinite(number) and number.is_integer():
                return int(number)
            raise _value_error(header, value, "finite integral number")
        raise _value_error(header, value, "int")
    if header in _FLOAT_FIELDS:
        if value == "":
            return None
        if isinstance(value, bool):
            raise _value_error(header, value, "number")
        if isinstance(value, (int, float)):
            number = float(value)
        elif isinstance(value, str):
            try:
                number = float(value.strip())
            except ValueError as exc:
                raise _value_error(header, value, "number") from exc
        else:
            raise _value_error(header, value, "number")
        if not math.isfinite(number):
            raise _value_error(header, value, "finite number")
        return int(number) if number.is_integer() else number
    # String fields. Numbers can come back from Sheets UNFORMATTED_VALUE for
    # numeric-looking text; str() preserves them. Containers/bools are corrupt.
    if isinstance(value, str):
        if header == "payload_json" and value != "":
            parsed = _parse_json_strict(header, value)
            if not isinstance(parsed, dict):
                raise _value_error(header, value, "JSON object string")
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not math.isfinite(value):
            raise _value_error(header, value, "finite number or str")
        return str(int(value)) if float(value).is_integer() else str(value)
    raise _value_error(header, value, "str")


def dict_to_row(tab: str, row: dict) -> list:
    if not isinstance(row, dict):
        raise SchemaValueError(
            f"tab {tab} row must be a dict, got {type(row).__name__}")
    return [serialize_value(row.get(h, ""), h) for h in HEADERS[tab]]


def row_to_dict(tab: str, values: list) -> dict:
    if not isinstance(values, (list, tuple)):
        raise SchemaValueError(
            f"tab {tab} row must be a list of cells, got {type(values).__name__}")
    headers = HEADERS[tab]
    if len(values) > len(headers) and any(
            str(v) != "" for v in values[len(headers):]):
        raise SchemaValueError(
            f"tab {tab} row has data beyond schema columns: {values!r}")
    padded = list(values) + [""] * (len(headers) - len(values))
    return {h: deserialize_value(h, padded[i]) for i, h in enumerate(headers)}


# -- exact snapshot field set / hash (P0.2) -----------------------------------
SNAPSHOT_TABS = ("SERIES", "EPISODES", "PRODUCTS")


def snapshot_defaults(tab: str) -> dict:
    """Exact schema field set for a snapshot tab with valid-empty defaults.
    product_ids exists only on EPISODES."""
    if tab not in SNAPSHOT_TABS:
        raise SchemaValueError(f"not a snapshot tab: {tab!r}")
    return {h: deserialize_value(h, "") for h in HEADERS[tab]}


def normalize_snapshot(tab: str, row: dict) -> dict:
    """Project any stored row onto the exact schema field set, strictly
    decoding each field and dropping non-schema fields (e.g. _partial)."""
    if tab not in SNAPSHOT_TABS:
        raise SchemaValueError(f"not a snapshot tab: {tab!r}")
    if not isinstance(row, dict):
        raise SchemaValueError(
            f"snapshot row must be a dict, got {type(row).__name__}")
    return {h: deserialize_value(h, row.get(h, "")) for h in HEADERS[tab]}


def compute_snapshot_hash(tab: str, row: dict) -> str:
    """Recompute snapshot_hash from actual stored schema fields, excluding
    snapshot_hash itself and any non-schema fields."""
    normalized = normalize_snapshot(tab, row)
    return canonical_hash(
        {h: normalized[h] for h in HEADERS[tab] if h != "snapshot_hash"})


def validate_headers(tab: str, actual: list) -> None:
    expected = HEADERS[tab]
    actual = [str(a) for a in actual]
    # Trailing empty cells are trimmed by the Sheets API; ignore them.
    while actual and actual[-1] == "":
        actual.pop()
    if actual != expected:
        raise SchemaMismatchError(
            f"tab {tab} header mismatch: expected {expected}, found {actual}. "
            "Refusing to auto-fix spreadsheet structure.")


def column_letter(index: int) -> str:
    """1-based column index -> A1 letter(s)."""
    letters = ""
    while index > 0:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def last_column(tab: str) -> str:
    return column_letter(len(HEADERS[tab]))
