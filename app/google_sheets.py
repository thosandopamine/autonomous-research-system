"""Google Sheets Adapter (Phase 2) — same interface as FakeSheetsAdapter.

Transport abstraction: the adapter talks to a SheetsTransport, never to a
specific auth mechanism. In this Muse environment the transport shells out
to `/opt/hatch/bin/hatch_gws_cli sheets ...`, which carries the user's OAuth
connection. That connector does NOT exist in a standalone deployment: there,
implement SheetsTransport with your own OAuth or service-account client.
No credentials live in code or config either way.

Guardrails:
- An explicit spreadsheet_id is required.
- Write boundary is locked to canonical identities, never caller-chosen:
  with allow_master=False (default) expected_title must be exactly the
  Phase 2 test v2 title (ARS_PHASE2_INTEGRATION_TEST_V2); the Master sheet
  is reachable only via the separate explicit grant allow_master=True AND
  expected_title == MASTER_SPREADSHEET_TITLE (ARS_MASTER). Any other
  expected_title is refused at construction, before any transport call,
  and _guard_write re-validates identity + actual title before writing.
  Identity/grant AND the target spreadsheet_id are locked together at
  construction as an immutable primitive tuple
  (allow_master, expected_title, spreadsheet_id) in a module-private
  WeakKeyDictionary registry keyed by the adapter instance -- never in
  an assignable instance attribute, and never as a mutable object.
  adapter._write_identity returns a fresh _WriteIdentity view on every
  read; mutating that view (even via object.__setattr__) cannot reach
  the registry tuple. spreadsheet_id is a read-only property over the
  registry; metadata/schema/table caches are tagged with the locked ID
  and re-validated against it, and the guard verifies the actual title
  of the locked ID. Every write path re-reads and re-validates the
  tuple and writes only to the locked ID, so replacing
  adapter._write_identity, flipping public allow_master/expected_title,
  or retargeting adapter.spreadsheet_id cannot widen the grant or move
  the write destination; any such tampering attempt (including a
  __dict__ plant differing from the registry) fails closed before any
  transport write. Metadata/schema caches are read/display aids only:
  metadata() returns a deep copy, and _guard_write fetches fresh
  metadata from the transport for the locked spreadsheet_id and
  re-validates title and schema from that fresh data on every write,
  so forging _metadata/_metadata_id/_schema_checked_id cannot skip
  verification. The v1 test spreadsheet is
  never reused or repaired. Automated tests therefore cannot write a
  Master sheet by relabelling expected_title.
- Schema mismatch (missing/extra tabs, wrong headers) raises
  SchemaMismatchError; the adapter never auto-fixes spreadsheet structure.
"""
from __future__ import annotations

import copy
import json
import subprocess
import threading
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from .storage_contracts import (
    TRANSPORT_TIMEOUT_SECONDS, DuplicateDedupeError, StoreError,
)
from .sheets_schema import (
    HEADERS, LEGACY_TEST_SPREADSHEET_TITLE, MASTER_SPREADSHEET_TITLE,
    SCHEMA_VERSION, TABLES, TEST_SPREADSHEET_TITLE,
    SchemaMismatchError, dict_to_row, last_column, row_to_dict,
    validate_headers,
)

CLI_PATH = "/opt/hatch/bin/hatch_gws_cli"


class SheetsTransport(Protocol):
    """Minimal Sheets API surface the adapter needs.

    A standalone deployment implements this with its own OAuth/service
    account; this environment implements it via the Muse connector CLI.
    """

    def get_spreadsheet(self, spreadsheet_id: str) -> dict: ...
    def get_values(self, spreadsheet_id: str, range_a1: str) -> list[list]: ...
    def append_values(self, spreadsheet_id: str, range_a1: str,
                      values: list[list]) -> dict: ...
    def update_values(self, spreadsheet_id: str, range_a1: str,
                      values: list[list]) -> dict: ...
    def batch_update(self, spreadsheet_id: str, requests: list[dict]) -> dict: ...
    def create_spreadsheet(self, body: dict) -> dict: ...
    def find_spreadsheet_by_title(self, title: str) -> dict | None: ...


class CliSheetsTransport:
    """Transport via the Muse Google Workspace connector CLI (OAuth held by
    the connector, never by this code)."""

    def __init__(self, cli_path: str = CLI_PATH,
                 timeout_seconds: float = TRANSPORT_TIMEOUT_SECONDS):
        self.cli_path = cli_path
        # P1.2: strictly inside the 300s writer lease (240s margin).
        self.timeout_seconds = timeout_seconds

    def _run(self, service: str, resource: str, method: str,
             params: dict | None = None, body: dict | None = None) -> dict:
        cmd = [self.cli_path, service, resource, *method.split()]
        if params is not None:
            cmd += ["--params", json.dumps(params)]
        if body is not None:
            cmd += ["--json", json.dumps(body, ensure_ascii=False)]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=self.timeout_seconds)
        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:500]
            raise StoreError(f"sheets CLI {resource} {method} failed: {detail}")
        try:
            return json.loads(proc.stdout)
        except ValueError:
            raise StoreError(
                f"sheets CLI {resource} {method} returned non-JSON output")

    def get_spreadsheet(self, spreadsheet_id):
        return self._run("sheets", "spreadsheets", "get",
                         {"spreadsheetId": spreadsheet_id})

    def get_values(self, spreadsheet_id, range_a1):
        result = self._run("sheets", "spreadsheets", "values get", {
            "spreadsheetId": spreadsheet_id, "range": range_a1,
            "valueRenderOption": "UNFORMATTED_VALUE"})
        return result.get("values", [])

    def append_values(self, spreadsheet_id, range_a1, values):
        return self._run("sheets", "spreadsheets", "values append", {
            "spreadsheetId": spreadsheet_id, "range": range_a1,
            "valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
            {"values": values})

    def update_values(self, spreadsheet_id, range_a1, values):
        return self._run("sheets", "spreadsheets", "values update", {
            "spreadsheetId": spreadsheet_id, "range": range_a1,
            "valueInputOption": "RAW"}, {"values": values})

    def batch_update(self, spreadsheet_id, requests):
        return self._run("sheets", "spreadsheets", "batchUpdate",
                         {"spreadsheetId": spreadsheet_id},
                         {"requests": requests})

    def create_spreadsheet(self, body):
        return self._run("sheets", "spreadsheets", "create", body=body)

    def find_spreadsheet_by_title(self, title):
        result = self._run("drive", "files", "list", {
            "q": f"name = '{title}' and trashed=false",
            "pageSize": 20,
            "fields": "files(id,name,mimeType,webViewLink,modifiedTime)"})
        for f in result.get("files", []):
            if f.get("mimeType") == "application/vnd.google-apps.spreadsheet":
                return f
        return None


@dataclass(frozen=True)
class _WriteIdentity:
    """Disposable view of the write grant locked at construction (Nong P0).

    A NEW instance is built from the registry tuple on every read; it is
    never stored in the registry. Mutating a view -- including via
    object.__setattr__ on the frozen dataclass -- therefore cannot
    affect the registered grant or any write path.
    """

    allow_master: bool
    expected_title: str
    spreadsheet_id: str = ""

    @property
    def required_title(self) -> str:
        return (MASTER_SPREADSHEET_TITLE if self.allow_master
                else TEST_SPREADSHEET_TITLE)

    def validate(self) -> None:
        if type(self.allow_master) is not bool or \
                self.expected_title != self.required_title or \
                type(self.spreadsheet_id) is not str or \
                not self.spreadsheet_id:
            raise StoreError(
                f"refusing to write: locked write identity "
                f"(allow_master={self.allow_master!r}, "
                f"expected_title={self.expected_title!r}, "
                f"spreadsheet_id={self.spreadsheet_id!r}) is not a "
                f"canonical grant; required locked title is "
                f"{self.required_title!r} bound to a locked "
                "spreadsheet_id")


# Module-private write-identity registry (Nong P0): the grant source of
# truth is NOT an instance attribute and NOT a mutable object. Values are
# immutable primitive tuples (allow_master: bool, expected_title: str,
# spreadsheet_id: str) only, so there is no registered object a caller
# could obtain and mutate in place, and the write destination is bound
# to the grant at construction. Keyed weakly by adapter instance, so
# entries vanish with the adapter; nothing assignable on the instance
# (including _write_identity or spreadsheet_id itself) can replace the
# registered grant or retarget writes.
_WRITE_IDENTITY_REGISTRY: (
    "weakref.WeakKeyDictionary[GoogleSheetsAdapter, "
    "tuple[bool, str, str]]") = weakref.WeakKeyDictionary()
_WRITE_IDENTITY_LOCK = threading.Lock()
# Adapters on which a locked-identity assignment was attempted. The
# assignment itself is refused by the property setters; recording the
# attempt makes every later write fail closed instead of silently
# proceeding to the locked destination.
_TAMPERED_ADAPTERS: "weakref.WeakSet[GoogleSheetsAdapter]" = (
    weakref.WeakSet())


def _locked_identity(adapter: "GoogleSheetsAdapter") -> _WriteIdentity:
    """Fresh _WriteIdentity view built from the registry tuple.

    Reads the immutable (allow_master, expected_title, spreadsheet_id)
    tuple, validates its shape and canonical grant, and returns a NEW
    view object every call. Fail closed if absent/malformed (e.g. an
    unregistered copy); never fall back to instance state or a
    previously returned view.
    """
    with _WRITE_IDENTITY_LOCK:
        registered = _WRITE_IDENTITY_REGISTRY.get(adapter)
    if registered is None:
        raise StoreError(
            "refusing to write: adapter has no registered write identity")
    if type(registered) is not tuple or len(registered) != 3 or \
            type(registered[0]) is not bool or \
            type(registered[1]) is not str or \
            type(registered[2]) is not str or not registered[2]:
        raise StoreError(
            "refusing to write: registered write identity is not an "
            "immutable (bool, str, str) tuple")
    identity = _WriteIdentity(allow_master=registered[0],
                              expected_title=registered[1],
                              spreadsheet_id=registered[2])
    identity.validate()
    return identity


def _record_tamper(adapter: "GoogleSheetsAdapter") -> None:
    with _WRITE_IDENTITY_LOCK:
        _TAMPERED_ADAPTERS.add(adapter)


def _assert_no_tampering(adapter: "GoogleSheetsAdapter",
                         identity: _WriteIdentity) -> None:
    """Fail closed on any locked-identity tampering evidence.

    Covers assignment attempts recorded by the property setters and
    __dict__ plants under the locked names whose values differ from the
    registry identity. Called by _guard_write before any transport
    call, so a tampered adapter performs zero transport writes.
    """
    with _WRITE_IDENTITY_LOCK:
        attempted = adapter in _TAMPERED_ADAPTERS
    if attempted:
        raise StoreError(
            "refusing to write: locked write identity tampering was "
            "attempted on this adapter; construct a new adapter with "
            "the explicit grant and spreadsheet_id")
    planted = adapter.__dict__
    checks = {
        "spreadsheet_id": identity.spreadsheet_id,
        "allow_master": identity.allow_master,
        "expected_title": identity.expected_title,
    }
    for name, locked in checks.items():
        if name in planted and planted[name] != locked:
            raise StoreError(
                f"refusing to write: instance __dict__ plants "
                f"{name}={planted[name]!r} differing from the locked "
                f"registry value {locked!r}")
    if "_write_identity" in planted:
        view = planted["_write_identity"]
        if not (isinstance(view, _WriteIdentity) and
                view.allow_master is identity.allow_master and
                view.expected_title == identity.expected_title and
                view.spreadsheet_id == identity.spreadsheet_id):
            raise StoreError(
                "refusing to write: instance __dict__ plants a "
                "_write_identity differing from the locked registry "
                "identity")


class GoogleSheetsAdapter:
    """ResearchStore-facing adapter with the FakeSheetsAdapter interface:
    append_logs / find_log_by_dedupe / list_logs / get_snapshot /
    list_snapshots / upsert_snapshot."""

    def __init__(self, spreadsheet_id: str, transport: SheetsTransport | None = None,
                 expected_title: str = TEST_SPREADSHEET_TITLE,
                 allow_master: bool = False):
        if type(spreadsheet_id) is not str or not spreadsheet_id:
            raise ValueError("explicit spreadsheet_id is required")
        # Write boundary (Nong FAIL): expected_title is NOT caller-chosen.
        # allow_master=False locks to the test v2 identity; Master requires
        # the separate explicit grant allow_master=True together with the
        # canonical Master title. Refuse before any transport call/write.
        if type(allow_master) is not bool:
            raise ValueError("allow_master must be a bool grant")
        required_title = (MASTER_SPREADSHEET_TITLE if allow_master
                          else TEST_SPREADSHEET_TITLE)
        if expected_title != required_title:
            raise ValueError(
                f"expected_title {expected_title!r} refused: "
                + (f"allow_master=True requires expected_title="
                   f"{MASTER_SPREADSHEET_TITLE!r} (canonical Master identity)"
                   if allow_master else
                   f"allow_master=False locks writes to "
                   f"{TEST_SPREADSHEET_TITLE!r}; Master requires the "
                   "separate explicit grant allow_master=True with "
                   f"expected_title={MASTER_SPREADSHEET_TITLE!r}"))
        self.transport = transport or CliSheetsTransport()
        # P0: register identity/grant AND target spreadsheet_id in the
        # module-private registry NOW, as an immutable primitive tuple
        # only. None of it is stored on the instance or as an object:
        # replacing adapter._write_identity, flipping the public grant
        # names, retargeting adapter.spreadsheet_id, or mutating a
        # returned view afterwards cannot affect any write path.
        with _WRITE_IDENTITY_LOCK:
            _WRITE_IDENTITY_REGISTRY[self] = (
                allow_master, expected_title, spreadsheet_id)
        # Caches are tagged with the locked spreadsheet_id they were
        # filled from and re-validated against the registry before use.
        self._metadata: dict | None = None
        self._metadata_id: str | None = None
        self._schema_checked_id: str | None = None
        self._cache: dict[str, list[tuple[int, dict]]] = {}
        self._cache_id: str | None = None
        self.schema_version = SCHEMA_VERSION

    # -- locked write identity (read-only views over the registry) ----------
    @property
    def _write_identity(self) -> _WriteIdentity:
        # Fresh disposable view built from the registry tuple on EVERY
        # read. Assigning to it is refused; planting
        # __dict__['_write_identity'] cannot shadow this data descriptor;
        # mutating the returned view cannot reach the registry.
        return _locked_identity(self)

    @_write_identity.setter
    def _write_identity(self, value) -> None:
        _record_tamper(self)
        raise AttributeError(
            "write identity is registered at construction and cannot be "
            "replaced; create a new adapter with the explicit grant")

    @property
    def allow_master(self) -> bool:
        return _locked_identity(self).allow_master

    @allow_master.setter
    def allow_master(self, value) -> None:
        _record_tamper(self)
        raise AttributeError(
            "allow_master is locked at construction; create a new adapter "
            "with the explicit Master grant instead")

    @property
    def expected_title(self) -> str:
        return _locked_identity(self).expected_title

    @expected_title.setter
    def expected_title(self, value) -> None:
        _record_tamper(self)
        raise AttributeError(
            "expected_title is locked at construction; create a new "
            "adapter with the canonical identity instead")

    @property
    def spreadsheet_id(self) -> str:
        # Locked write destination from the registry tuple. Assigning
        # to it is refused (and recorded as tampering); planting
        # __dict__['spreadsheet_id'] cannot shadow this data descriptor
        # and is detected by _guard_write.
        return _locked_identity(self).spreadsheet_id

    @spreadsheet_id.setter
    def spreadsheet_id(self, value) -> None:
        _record_tamper(self)
        raise AttributeError(
            "spreadsheet_id is locked at construction together with "
            "the write grant; create a new adapter for another "
            "spreadsheet")

    @property
    def config(self) -> dict:
        # Adapter config/metadata (no credentials, ever). Fresh copy from
        # the locked identity; mutating it cannot affect the grant.
        return {"spreadsheet_id": _locked_identity(self).spreadsheet_id,
                "expected_title": _locked_identity(self).expected_title,
                "allow_master": _locked_identity(self).allow_master,
                "schema_version": self.schema_version}

    @config.setter
    def config(self, value) -> None:
        _record_tamper(self)
        raise AttributeError("config is derived from the locked identity")

    # -- metadata / schema / guardrails --------------------------------------
    @property
    def title(self) -> str:
        return self.metadata().get("properties", {}).get("title", "")

    @property
    def url(self) -> str:
        return self.metadata().get("spreadsheetUrl", "")

    def _fetch_metadata_fresh(self, locked_id: str) -> dict:
        """Fetch metadata from the transport for the locked ID, now.

        The fetched dict is deep-copied into the read/display cache and
        another deep copy is returned, so neither the transport's object
        nor a caller's mutations can alias the cache. This is the only
        metadata source write decisions may use.
        """
        fetched = self.transport.get_spreadsheet(locked_id)
        if not isinstance(fetched, dict):
            raise StoreError(
                "refusing to trust non-dict spreadsheet metadata for "
                f"locked spreadsheet_id {locked_id!r}")
        fetched_id = fetched.get("spreadsheetId")
        if not isinstance(fetched_id, str) or fetched_id != locked_id:
            raise StoreError(
                f"refusing to trust metadata for spreadsheet "
                f"{fetched_id!r}: locked spreadsheet_id is "
                f"{locked_id!r}; metadata must carry a string "
                "spreadsheetId exactly equal to the locked ID")
        self._metadata = copy.deepcopy(fetched)
        self._metadata_id = locked_id
        return copy.deepcopy(fetched)

    def metadata(self, refresh: bool = False) -> dict:
        # Read/display cache only; never a write-permission source.
        # Cache is bound to the locked spreadsheet_id: a cached entry
        # tagged with (or describing) any other ID is never trusted.
        # Always returns a deep copy, so mutating the returned dict
        # (e.g. retitling it) cannot poison the internal cache.
        locked_id = _locked_identity(self).spreadsheet_id
        cached = self._metadata
        cached_id = (cached.get("spreadsheetId")
                     if isinstance(cached, dict) else None)
        if refresh or not isinstance(cached, dict) or \
                self._metadata_id != locked_id or \
                cached_id != locked_id:
            return self._fetch_metadata_fresh(locked_id)
        return copy.deepcopy(cached)

    @staticmethod
    def _sheet_titles_from(metadata: dict) -> list[str]:
        titles = []
        sheets = metadata.get("sheets", []) \
            if isinstance(metadata, dict) else []
        if not isinstance(sheets, list):
            raise SchemaMismatchError(
                "spreadsheet metadata sheets is not a list; refusing "
                "to auto-fix spreadsheet structure.")
        for sheet in sheets:
            properties = sheet.get("properties", {}) \
                if isinstance(sheet, dict) else {}
            titles.append(properties.get("title")
                          if isinstance(properties, dict) else None)
        return titles

    def sheet_titles(self) -> list[str]:
        return self._sheet_titles_from(self.metadata())

    def health_check(self) -> dict:
        return {"ok": True, "adapter": "google_sheets",
                "title": self.title, "url": self.url,
                "schema_version": self.schema_version,
                "tabs": self.sheet_titles()}

    def validate_schema(self) -> None:
        self.ensure_schema()

    def _validate_schema_fresh(self, identity: _WriteIdentity,
                               metadata: dict) -> None:
        """Re-validate tabs/headers from fresh transport data.

        ``metadata`` must be the just-fetched metadata for the locked
        ID; header rows are re-read from the transport here. The
        _schema_checked_id cache is written only as a read-path hint
        after success and is never consulted by this check, so forging
        it (or _metadata/_metadata_id) cannot skip verification before
        a write. Refuses (never auto-fixes) on any mismatch.
        """
        titles = self._sheet_titles_from(metadata)
        if sorted(titles, key=lambda t: str(t)) != sorted(TABLES):
            raise SchemaMismatchError(
                f"expected exactly tabs {list(TABLES)}, found {titles}. "
                "Refusing to auto-fix spreadsheet structure.")
        for tab in TABLES:
            values = self.transport.get_values(
                identity.spreadsheet_id, f"{tab}!A1:{last_column(tab)}1")
            validate_headers(tab, values[0] if values else [])
        self._schema_checked_id = identity.spreadsheet_id

    def ensure_schema(self) -> None:
        """Verify exactly the 4 canonical tabs with canonical headers.

        Read-path check: may reuse the schema-checked cache. Writes do
        NOT rely on this; _guard_write re-validates from fresh data.
        Refuses (never auto-fixes) on any mismatch."""
        identity = _locked_identity(self)
        if self._schema_checked_id == identity.spreadsheet_id:
            return
        self._validate_schema_fresh(
            identity, self._fetch_metadata_fresh(identity.spreadsheet_id))

    def _guard_write(self) -> _WriteIdentity:
        # P0: decide ONLY from the registry tuple locked at construction
        # (grant + expected title + spreadsheet_id), re-read and
        # re-validated here. No instance attribute -- public names,
        # _write_identity itself, spreadsheet_id, or any previously
        # returned view, however mutated -- is consulted. Tampering
        # evidence fails closed before any transport call.
        identity = _locked_identity(self)
        _assert_no_tampering(self, identity)
        # P0 metadata-cache forgery: title/schema decisions use ONLY
        # metadata fetched fresh from the transport for the locked ID
        # on this write, plus header rows re-read in
        # _validate_schema_fresh. The _metadata/_metadata_id/
        # _schema_checked_id caches are never consulted here, so
        # forging them via the instance dict (or mutating a dict
        # previously returned by metadata()) cannot make a Master
        # sheet look like the test sheet or skip schema verification.
        metadata = self._fetch_metadata_fresh(identity.spreadsheet_id)
        properties = metadata.get("properties", {})
        actual_title = properties.get("title", "") \
            if isinstance(properties, dict) else ""
        if actual_title != identity.expected_title:
            raise StoreError(
                f"refusing to write spreadsheet {identity.spreadsheet_id!r} "
                f"titled {actual_title!r}: expected locked title "
                f"{identity.expected_title!r} (Master requires a new "
                "adapter constructed with allow_master=True and "
                f"expected_title={MASTER_SPREADSHEET_TITLE!r})")
        # Schema mismatch refuses writes and is never auto-fixed,
        # Master included; validated from the fresh metadata above.
        self._validate_schema_fresh(identity, metadata)
        return identity

    # -- table reads (cached; invalidated by own writes) ----------------------
    def _read_table(self, tab: str) -> list[tuple[int, dict]]:
        locked_id = _locked_identity(self).spreadsheet_id
        if self._cache_id != locked_id:
            self._cache.clear()
            self._cache_id = locked_id
        if tab not in self._cache:
            self.ensure_schema()
            values = self.transport.get_values(
                locked_id, f"{tab}!A1:{last_column(tab)}")
            rows = []
            for index, raw in enumerate(values[1:], start=2):
                if not any(str(c) != "" for c in raw):
                    continue
                rows.append((index, row_to_dict(tab, raw)))
            self._cache[tab] = rows
        return self._cache[tab]

    def refresh(self) -> None:
        """Drop caches and metadata so the next read hits Sheets again
        (restart / external-change verification)."""
        self._cache.clear()
        self._cache_id = None
        self._metadata = None
        self._metadata_id = None
        self._schema_checked_id = None

    # -- RESEARCH_LOG ----------------------------------------------------------
    def append_logs(self, rows: list[dict]) -> list[str]:
        # P0.4: duplicate dedupe_key inside the input batch is rejected
        # before any guard/read/transport write call.
        keys = [r["dedupe_key"] for r in rows]
        internal_dupes = sorted({k for k in keys if keys.count(k) > 1})
        if internal_dupes:
            raise DuplicateDedupeError(internal_dupes)
        identity = self._guard_write()
        existing = {r["dedupe_key"] for _, r in self._read_table("RESEARCH_LOG")}
        dupes = [r["dedupe_key"] for r in rows if r["dedupe_key"] in existing]
        if dupes:
            raise DuplicateDedupeError(dupes)
        values = [dict_to_row("RESEARCH_LOG", r) for r in rows]
        self.transport.append_values(
            identity.spreadsheet_id,
            f"RESEARCH_LOG!A:{last_column('RESEARCH_LOG')}", values)
        self._cache.pop("RESEARCH_LOG", None)
        return [r["dedupe_key"] for r in rows]

    def find_log_by_dedupe(self, dedupe_key: str) -> dict | None:
        for _, row in self._read_table("RESEARCH_LOG"):
            if row["dedupe_key"] == dedupe_key:
                return copy.deepcopy(row)
        return None

    def list_logs(self, entity_type: str | None = None,
                  entity_id: str | None = None) -> list[dict]:
        rows = [r for _, r in self._read_table("RESEARCH_LOG")]
        if entity_type:
            rows = [r for r in rows if r["entity_type"] == entity_type]
        if entity_id:
            rows = [r for r in rows if r["entity_id"] == entity_id]
        return copy.deepcopy(
            sorted(rows, key=lambda r: (r["entity_id"], int(r["seq"]))))

    # -- Snapshots ---------------------------------------------------------------
    def get_snapshot(self, tab: str, entity_id: str) -> dict | None:
        for _, row in self._read_table(tab):
            if row.get("id") == entity_id:
                return copy.deepcopy(row)
        return None

    def list_snapshots(self, tab: str) -> list[dict]:
        return copy.deepcopy([r for _, r in self._read_table(tab)])

    def upsert_snapshot(self, tab: str, row: dict) -> None:
        identity = self._guard_write()
        values = [dict_to_row(tab, row)]
        # Locate the existing row by the raw id column only: strict decoding
        # of a corrupt snapshot cell must not block rebuilding that snapshot
        # from verified logs (P0.2/P1.3). Reads still decode strictly.
        raw_values = self.transport.get_values(
            identity.spreadsheet_id, f"{tab}!A1:{last_column(tab)}")
        for row_number, raw in enumerate(raw_values[1:], start=2):
            if raw and str(raw[0]) == str(row["id"]):
                self.transport.update_values(
                    identity.spreadsheet_id,
                    f"{tab}!A{row_number}:{last_column(tab)}{row_number}", values)
                self._cache.pop(tab, None)
                return
        self.transport.append_values(
            identity.spreadsheet_id, f"{tab}!A:{last_column(tab)}", values)
        self._cache.pop(tab, None)


def _create_test_spreadsheet(transport: SheetsTransport, title: str) -> dict:
    # Fail closed: creation path only ever creates the test v2 identity.
    if title != TEST_SPREADSHEET_TITLE:
        raise ValueError(
            f"refusing to create spreadsheet titled {title!r}: only "
            f"{TEST_SPREADSHEET_TITLE!r} may be created here")
    body = {
        "properties": {"title": title},
        "sheets": [
            {"properties": {"title": tab,
                            "gridProperties": {"frozenRowCount": 1}}}
            for tab in TABLES
        ],
    }
    created = transport.create_spreadsheet(body)
    # No header/filter writes here: the caller must first verify fresh
    # metadata (string spreadsheetId exactly equal to the locked ID and
    # canonical test title) before any write to the new spreadsheet.
    if not isinstance(created, dict) or \
            not isinstance(created.get("spreadsheetId"), str) or \
            not created["spreadsheetId"]:
        raise StoreError(
            "refusing to use created spreadsheet without a string "
            "spreadsheetId")
    return created


def ensure_test_spreadsheet(transport: SheetsTransport | None = None,
                            config_path: str | Path | None = None,
                            title: str = TEST_SPREADSHEET_TITLE) -> dict:
    """Create or reuse the dedicated Phase 2 test spreadsheet V2 (P1.1).

    Identity is ARS_PHASE2_INTEGRATION_TEST_V2 with its own config path.
    The v1 spreadsheet/config is never reused or repaired: a saved config
    naming any other title is ignored, and passing the legacy title is an
    error. Reuse order for v2: v2 config, then Drive title search, then
    create-new (the new spreadsheet ID is recorded explicitly in config
    and in the returned info). An existing v2 spreadsheet with mismatched
    structure is reported via SchemaMismatchError, never auto-fixed.
    Returns {spreadsheet_id, title, url, created, identity_source}.
    """
    # Write boundary (Nong FAIL): the test-spreadsheet path accepts ONLY
    # the canonical test v2 title. Any other title (Master included) is
    # refused before any transport call/write; Master is never created or
    # reused through this function.
    if title == LEGACY_TEST_SPREADSHEET_TITLE:
        raise ValueError(
            "legacy v1 test spreadsheet must never be reused or repaired; "
            f"use {TEST_SPREADSHEET_TITLE}")
    if title != TEST_SPREADSHEET_TITLE:
        raise ValueError(
            f"ensure_test_spreadsheet refuses title {title!r}: only "
            f"{TEST_SPREADSHEET_TITLE!r} is accepted")
    transport = transport or CliSheetsTransport()
    config_path = Path(config_path) if config_path else None

    spreadsheet_id = None
    identity_source = None
    if config_path and config_path.exists():
        saved = json.loads(config_path.read_text(encoding="utf-8"))
        # Only a config explicitly recording the v2 title may be reused.
        if saved.get("title") == title:
            spreadsheet_id = saved.get("spreadsheet_id")
            identity_source = "v2_config" if spreadsheet_id else None
    if not spreadsheet_id:
        found = transport.find_spreadsheet_by_title(title)
        if found:
            spreadsheet_id = found["id"]
            identity_source = "drive_title_search_v2"

    created = False
    if not spreadsheet_id:
        result = _create_test_spreadsheet(transport, title)
        spreadsheet_id = result["spreadsheetId"]
        created = True
        identity_source = "created_new_v2"

    adapter = GoogleSheetsAdapter(spreadsheet_id, transport=transport,
                                  expected_title=title)
    # Header-initialization writes below are gated on the registered
    # identity: test mode only, never a Master grant.
    _identity = _locked_identity(adapter)
    _identity.validate()
    if _identity.allow_master or _identity.expected_title != title or \
            _identity.spreadsheet_id != spreadsheet_id:
        raise StoreError(
            "refusing header writes: registered identity is not the "
            "test v2 grant")
    # Header writes are gated on metadata fetched fresh for the locked
    # ID, never on any adapter cache.
    fresh = adapter._fetch_metadata_fresh(_identity.spreadsheet_id)
    fresh_properties = fresh.get("properties", {})
    fresh_title = fresh_properties.get("title", "") \
        if isinstance(fresh_properties, dict) else ""
    if fresh_title == title and \
            sorted(adapter._sheet_titles_from(fresh),
                   key=lambda t: str(t)) == sorted(TABLES):
        # A v2 test spreadsheet interrupted during creation may have
        # canonical tabs with empty header rows: initialize those. Non-empty
        # wrong headers are NOT touched -- fresh schema check below
        # refuses them.
        for tab in TABLES:
            values = transport.get_values(
                _identity.spreadsheet_id, f"{tab}!A1:{last_column(tab)}1")
            if not values or not any(str(c) for c in values[0]):
                transport.update_values(
                    _identity.spreadsheet_id,
                    f"{tab}!A1:{last_column(tab)}1", [HEADERS[tab]])
    if fresh_title != title:
        raise SchemaMismatchError(
            f"spreadsheet {_identity.spreadsheet_id} is titled {fresh_title!r}, "
            f"expected {title!r}; refusing to use it as the test sheet")
    if created:
        # Basic filters, only after fresh metadata ID/title verification.
        sheet_ids = {}
        for sheet in fresh.get("sheets", []):
            properties = sheet.get("properties", {}) \
                if isinstance(sheet, dict) else {}
            if isinstance(properties, dict) and \
                    properties.get("title") in TABLES and \
                    isinstance(properties.get("sheetId"), int):
                sheet_ids[properties["title"]] = properties["sheetId"]
        requests = [{"setBasicFilter": {"filter": {"range": {
            "sheetId": sheet_ids[tab], "startRowIndex": 0,
            "startColumnIndex": 0,
            "endColumnIndex": len(HEADERS[tab])}}}}
            for tab in TABLES if tab in sheet_ids]
        if requests:
            transport.batch_update(_identity.spreadsheet_id, requests)
    adapter._validate_schema_fresh(
        _identity, adapter._fetch_metadata_fresh(_identity.spreadsheet_id))

    info = {"spreadsheet_id": _identity.spreadsheet_id, "title": title,
            "url": fresh.get("spreadsheetUrl", ""), "created": created,
            "identity_source": identity_source,
            "schema_version": SCHEMA_VERSION}
    if config_path:
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps(info, ensure_ascii=False, indent=2), encoding="utf-8")
    return info
