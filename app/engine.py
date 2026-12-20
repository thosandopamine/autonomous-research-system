"""Autonomous engine, approval service, and Episode-Product repository.

Approval rule (Architecture Freeze): DECISION logs are the source of truth
for approval history/status. A human DECISION comes only from a valid user
action via ApprovalService. An automation DECISION comes only from the
Policy Engine under Káo's pre-authorized policy, recorded with
actor_type=automation (never under the user's identity). Muse, Claude and
all AI modules are permission-blocked from deciding or approving.
"""
from __future__ import annotations

import copy
import json
import re
import sqlite3
import threading
from pathlib import Path
from typing import Protocol

from .sqlite_storage import SQLiteResearchStorageAdapter
from .models import (
    ApprovalStatus,
    DataLayer,
    EntityType,
    ProductLink,
    ResearchLog,
    new_id,
    now_iso,
)
from .modules import (
    MODULES, MockClaudeResearchAdapter, MuOrchestrator, PermissionDenied,
)
from .sqlite_ops import OperationalStore
from .storage import ResearchStore
from . import flow as flow_mod


class WorkflowBlocked(Exception):
    pass


# ---------------------------------------------------------------------------
# Episode <-> Product many-to-many abstraction.
# Workflows/UI use this repository only; they never touch product_ids.
# v1 implementation serializes links into EPISODES.product_ids via an
# ANALYSIS log + snapshot projection, so the log remains the audit trail.
# ---------------------------------------------------------------------------
class EpisodeProductRepository(Protocol):
    def link(self, episode_id: str, product_id: str) -> ProductLink: ...
    def unlink(self, episode_id: str, product_id: str) -> None: ...
    def list_products_for_episode(self, episode_id: str) -> list[ProductLink]: ...
    def list_episodes_for_product(self, product_id: str) -> list[ProductLink]: ...


class ProductIdsLinkRepository:
    """v1 implementation backed by EPISODES.product_ids."""

    def __init__(self, system: "ResearchSystem"):
        self.system = system

    def _episode(self, episode_id):
        snap = self.system.store.get_snapshot(EntityType.EPISODE, episode_id)
        if not snap:
            raise KeyError(f"episode {episode_id} not found")
        return snap

    def _write_links(self, episode_id, product_ids, record_type):
        log = ResearchLog(
            entity_type=EntityType.EPISODE, entity_id=episode_id,
            data_layer=DataLayer.ANALYSIS, record_type=record_type,
            payload={"product_ids": product_ids,
                     "snapshot": {"product_ids": product_ids}},
            dedupe_key=f"link:{episode_id}:{record_type}:{','.join(product_ids)}:{new_id('x')}",
            module="link_repository", source="engine",
        )
        self.system.store.commit_log_and_snapshot(log)

    def link(self, episode_id, product_id):
        if not self.system.store.get_snapshot(EntityType.PRODUCT, product_id):
            raise KeyError(f"product {product_id} not found")
        current = list(self._episode(episode_id).get("product_ids", []))
        if product_id not in current:
            current.append(product_id)
            self._write_links(episode_id, current, "product_link")
        return ProductLink(episode_id, product_id)

    def unlink(self, episode_id, product_id):
        current = [p for p in self._episode(episode_id).get("product_ids", [])
                   if p != product_id]
        self._write_links(episode_id, current, "product_unlink")

    def list_products_for_episode(self, episode_id):
        return [ProductLink(episode_id, pid)
                for pid in self._episode(episode_id).get("product_ids", [])]

    def list_episodes_for_product(self, product_id):
        links = []
        for ep in self.system.store.list_snapshots(EntityType.EPISODE):
            if product_id in ep.get("product_ids", []):
                links.append(ProductLink(ep["id"], product_id))
        return links


class ApprovalService:
    """The ONLY path that may create DECISION records."""

    def __init__(self, system: "ResearchSystem"):
        self.system = system

    def decide(self, actor: str, entity_type: EntityType, entity_id: str,
               decision: str, note: str = "") -> dict:
        if actor != "user":
            raise PermissionDenied(
                f"actor '{actor}' may not create DECISION records; only the user may approve")
        decision = ApprovalStatus(decision).value
        if decision == ApprovalStatus.PENDING.value:
            raise ValueError("decision must be approved, rejected or revision_requested")
        if not self.system.store.get_snapshot(entity_type, entity_id):
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        workflow_status = {
            "approved": "completed",
            "rejected": "paused",
            "revision_requested": "paused",
        }[decision]
        log = ResearchLog(
            entity_type=entity_type, entity_id=entity_id,
            data_layer=DataLayer.DECISION, record_type="user_decision",
            payload={"decision": decision, "actor": actor, "note": note,
                     "decided_at": now_iso(),
                     "snapshot": {"workflow_status": workflow_status}},
            dedupe_key=f"decision:{entity_id}:{new_id('d')}",
            module="approval_center", source="user",
        )
        # Log first + verify, then snapshot projection rebuilds approval
        # fields from this (and prior) DECISION logs only.
        return self.system.store.commit_log_and_snapshot(log)

    def decide_automation(self, entity_type: EntityType, entity_id: str,
                          decision: str, *, policy_id: str,
                          policy_version: int, policy_hash: str,
                          authorization_id: str, rule_results: dict,
                          evidence_log_ids: list, reason: str = "") -> dict:
        """Automation DECISION under Káo's pre-authorized policy only.
        Called exclusively by the Policy Engine after a PASS evaluation
        with a live, authorized policy; identity is never the user."""
        decision = ApprovalStatus(decision).value
        if decision == ApprovalStatus.PENDING.value:
            raise ValueError("decision must be approved, rejected or revision_requested")
        if not self.system.store.get_snapshot(entity_type, entity_id):
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        # DECISION may cite ONLY Mu-confirmed evidence IDs.
        confirmed = set(self.system.store.verified_evidence_log_ids(
            entity_type, entity_id))
        cited = list(evidence_log_ids or [])
        outside = [i for i in cited if i not in confirmed]
        if outside:
            raise ValueError(
                f"evidence_log_ids outside Mu-confirmed set: {outside}")
        evidence_log_ids = cited
        workflow_status = {"approved": "completed", "rejected": "paused",
                           "revision_requested": "paused"}[decision]
        log = ResearchLog(
            entity_type=entity_type, entity_id=entity_id,
            data_layer=DataLayer.DECISION, record_type="automation_decision",
            payload={"decision": decision, "actor_type": "automation",
                     "actor_id": "policy_engine", "actor": "automation",
                     "policy_id": policy_id, "policy_version": policy_version,
                     "policy_hash": policy_hash,
                     "authorization_id": authorization_id,
                     "rule_results": rule_results,
                     "evidence_log_ids": evidence_log_ids,
                     "reason": reason, "decided_at": now_iso(),
                     "snapshot": {"workflow_status": workflow_status}},
            dedupe_key=f"decision:{entity_id}:{new_id('d')}",
            module="policy_engine", source="policy_engine",
        )
        return self.system.store.commit_log_and_snapshot(log)


class ResearchSystem:
    def __init__(self, adapter, ops: OperationalStore,
                 claude_adapter: MockClaudeResearchAdapter | None = None):
        self.adapter = adapter
        self.ops = ops
        self.claude = claude_adapter or MockClaudeResearchAdapter()
        self.mu = MuOrchestrator()
        self.store = ResearchStore(adapter, ops=ops)
        self.approvals = ApprovalService(self)
        self.data_dir = None
        self.links: EpisodeProductRepository = ProductIdsLinkRepository(self)
        self._trend_refresh_state_lock = threading.Lock()
        self._trend_refresh_event = None
        self._trend_refresh_holder = None

    @classmethod
    def from_data_dir(cls, data_dir: str | Path) -> "ResearchSystem":
        """Default app: SQLite is the sole business-data source, inside
        the app data dir (share = take the app, no attached files)."""
        data_dir = Path(data_dir)
        data_dir.mkdir(parents=True, exist_ok=True)
        adapter = SQLiteResearchStorageAdapter(data_dir / "app.sqlite3")
        ops = OperationalStore(data_dir / "operational.sqlite3")
        system = cls(adapter, ops)
        system.data_dir = data_dir
        system.recover()
        return system

    @classmethod
    def from_google_sheets(cls, *args, **kwargs) -> "ResearchSystem":
        """Removed by Architecture Freeze: Google Sheets is export-only,
        never a write path. Kept as a fail-closed stub."""
        raise RuntimeError(
            "Google Sheets storage was retired by the Architecture Freeze; "
            "SQLite is the sole source and Sheets is an export format only")

    def recover(self):
        return self.store.recover_all()

    def close_storage(self) -> None:
        """Checkpoint WAL and close the live adapter (pre-restore swap)."""
        try:
            self.adapter.connection.execute(
                "PRAGMA wal_checkpoint(TRUNCATE)")
        except Exception:
            pass
        self.adapter.close()

    def reload_from_disk(self) -> None:
        """Close and reopen storage/services on the same DB path.
        Used after restore so this ResearchSystem instance reads and
        writes the restored database, not a stale connection."""
        if self.data_dir is None:
            raise RuntimeError("reload_from_disk needs a data_dir system")
        try:
            self.adapter.close()
        except Exception:
            pass
        self.adapter = SQLiteResearchStorageAdapter(
            self.data_dir / "app.sqlite3")
        self.store = ResearchStore(self.adapter, ops=self.ops)
        self.approvals = ApprovalService(self)
        self.links = ProductIdsLinkRepository(self)
        self.recover()
        health = self.adapter.health_check()
        if not health.get("ok"):
            raise RuntimeError(f"post-restore health check failed: {health}")

    # -- entity creation (creation itself is a log; snapshot is projection) --
    def _create_entity(self, entity_type, title, extra_snapshot, idea=""):
        entity_id = new_id(entity_type.value[:3])
        snapshot = {"title": title, "research_status": "not_started",
                    "workflow_status": "queued", "summary": idea, **extra_snapshot}
        log = ResearchLog(
            entity_type=entity_type, entity_id=entity_id,
            data_layer=DataLayer.RAW_SOURCE, record_type="entity_created",
            payload={"title": title, "idea": idea, "snapshot": snapshot},
            dedupe_key=f"create:{entity_id}", module="engine", source="user_input",
        )
        self.store.commit_log_and_snapshot(log)
        return entity_id

    def create_series(self, title: str, idea: str = "") -> str:
        return self._create_entity(EntityType.SERIES, title, {}, idea)

    def create_episode(self, series_id: str, title: str, idea: str = "") -> str:
        if not self.store.get_snapshot(EntityType.SERIES, series_id):
            raise KeyError(f"series {series_id} not found")
        return self._create_entity(EntityType.EPISODE, title, {"series_id": series_id}, idea)

    def create_product(self, title: str, idea: str = "") -> str:
        return self._create_entity(EntityType.PRODUCT, title, {}, idea)

    # -- keyword-only intake: user gives a keyword/topic, system develops --
    def start_from_keyword(self, keyword: str, keyword_origin: str = "MANUAL",
                           evidence_id: str | None = None) -> dict:
        """Single user input. Trend origin is accepted only with a
        server-validated trend_evidence reference; manual intake has
        no evidence references. Nothing is auto-approved."""
        keyword = (keyword or "").strip()
        if not keyword:
            raise ValueError("keyword must not be empty")
        origin = (keyword_origin or "MANUAL").strip().upper()
        references = []
        if evidence_id:
            references = [self.validate_trend_evidence_reference(
                evidence_id, keyword)]
            origin = "GOOGLE_TRENDS_RSS"
        elif origin == "GOOGLE_TRENDS_RSS":
            raise ValueError("Google Trends origin requires a valid evidence_id")
        elif origin != "MANUAL":
            raise ValueError(f"unsupported keyword_origin {origin!r}")
        series_id = self.create_series(keyword, idea=f"Keyword intake: {keyword}")
        log = ResearchLog(
            entity_type=EntityType.SERIES, entity_id=series_id,
            data_layer=DataLayer.ANALYSIS, record_type="keyword_proposals",
            payload={"keyword": keyword,
                     "keyword_original": keyword,
                     "keyword_normalized": flow_mod.normalize_keyword(keyword),
                     "keyword_origin": origin,
                     "evidence_references": references,
                     "series_proposals": flow_mod.propose_series(keyword),
                     "character": flow_mod.propose_character(keyword),
                     "data_origin": "mock", "snapshot": {}},
            dedupe_key=f"keyword-proposals:{series_id}",
            module="flow", source="mock")
        self.store.commit_log_and_snapshot(log)
        result = self.run_series(
            series_id, keyword=keyword, keyword_origin=origin,
            evidence_references=references)
        result.update(keyword=keyword, keyword_original=keyword,
                      keyword_normalized=flow_mod.normalize_keyword(keyword),
                      keyword_origin=origin, evidence_references=references,
                      series_proposals=flow_mod.propose_series(keyword))
        return result
    @staticmethod
    def _log_payload(row: dict) -> dict:
        payload = row.get("payload")
        if isinstance(payload, dict):
            return payload
        try:
            return json.loads(row.get("payload_json") or "{}")
        except (ValueError, TypeError):
            return {}

    def list_series_proposals(self, series_id: str) -> list[dict]:
        """Individual Series proposals (stable IDs) for selection."""
        for row in self.store.list_logs(EntityType.SERIES, series_id):
            if row.get("record_type") == "keyword_proposals":
                payload = self._log_payload(row)
                return [{**p, "series_id": series_id}
                        for p in payload.get("series_proposals", [])]
        return []

    def selected_series_proposal(self, series_id: str) -> dict | None:
        selected = None
        for row in self.store.list_logs(EntityType.SERIES, series_id):
            if row.get("record_type") == "series_proposal_selected":
                selected = self._log_payload(row).get("proposal")
        return selected

    def select_series_proposal(self, series_id: str, proposal_id: str,
                               actor: str = "user") -> dict:
        """Choose ONE proposal: entity title/fields update from exactly
        that proposal and approval is recorded as a DECISION log.
        Idempotent for re-selecting the same proposal."""
        if actor != "user":
            raise PermissionDenied("only the user may select a proposal")
        series = self.store.get_snapshot(EntityType.SERIES, series_id)
        if not series:
            raise KeyError(f"series {series_id} not found")
        proposal = next((p for p in self.list_series_proposals(series_id)
                         if p.get("proposal_id") == proposal_id), None)
        if proposal is None:
            raise KeyError(f"proposal {proposal_id} not found for series")
        current = self.selected_series_proposal(series_id)
        if current and current.get("proposal_id") == proposal_id \
                and series.get("approval_status") == "approved" \
                and series.get("title") == proposal["title"]:
            return series
        self.store.commit_log_and_snapshot(ResearchLog(
            entity_type=EntityType.SERIES, entity_id=series_id,
            data_layer=DataLayer.ANALYSIS,
            record_type="series_proposal_selected",
            payload={"proposal": proposal, "proposal_id": proposal_id,
                     "snapshot": {"title": proposal["title"],
                                  "summary": proposal.get(
                                      "editorial_angle", "")}},
            dedupe_key=f"series-proposal-selected:{series_id}:{proposal_id}:"
                       f"{new_id('s')}",
            module="flow", source="user"))
        return self.approvals.decide(
            "user", EntityType.SERIES, series_id, "approved",
            note=f"selected_proposal:{proposal_id}")

    def continue_after_series_approval(self, series_id: str) -> dict:
        """After the USER approves a Series, develop the FULL episode
        plan as real Episode entities (idempotent by title), product
        candidates as real Product entities linked to their episode
        (approvable via DECISION), and run workflows to
        waiting_approval. Approves nothing."""
        series = self.store.get_snapshot(EntityType.SERIES, series_id)
        if not series:
            raise KeyError(f"series {series_id} not found")
        if series.get("approval_status") != "approved":
            raise WorkflowBlocked(
                "continue_after_series_approval requires a user-approved Series")
        selected = self.selected_series_proposal(series_id)
        title = (selected or {}).get("title") or series["title"]
        plan = flow_mod.propose_episodes(title)
        episodes = []
        for item in plan:
            existing = next(
                (e for e in self.store.list_snapshots(EntityType.EPISODE)
                 if e.get("series_id") == series_id
                 and e.get("title") == item["title"]), None)
            episode_id = existing["id"] if existing else self.create_episode(
                series_id, item["title"],
                idea=f"[MOCK] Tập {item['episode_no']}: {item['topic']}")
            episodes.append(episode_id)
        # Product candidates: real Product entities (mock data, guarded)
        # linked to episode 1, each with its metrics in a candidate log
        # so the Product Sheet can show + approve them via DECISION.
        first_episode_id = episodes[0]
        candidates = flow_mod.propose_products(plan[0]["title"],
                                               episode=plan[0])
        product_ids = []
        for cand in candidates:
            existing = next(
                (pr for pr in self.store.list_snapshots(EntityType.PRODUCT)
                 if pr.get("title") == cand["name"]), None)
            product_id = existing["id"] if existing else self.create_product(
                cand["name"], idea="[MOCK] ứng viên sản phẩm win")
            self.links.link(first_episode_id, product_id)
            already = any(r.get("record_type") == "product_candidate"
                          for r in self.store.list_logs(
                              EntityType.PRODUCT, product_id))
            if not already:
                self.store.commit_log_and_snapshot(ResearchLog(
                    entity_type=EntityType.PRODUCT, entity_id=product_id,
                    data_layer=DataLayer.ANALYSIS,
                    record_type="product_candidate",
                    payload={"candidate": {**cand, "product_id": product_id,
                                           "episode_id": first_episode_id},
                             "data_origin": "mock", "snapshot": {}},
                    dedupe_key=f"product-candidate:{product_id}",
                    module="flow", source="mock"))
            product_ids.append(product_id)
        already = any(r.get("record_type") == "flow_plan"
                      for r in self.store.list_logs(
                          EntityType.SERIES, series_id))
        if not already:
            self.store.commit_log_and_snapshot(ResearchLog(
                entity_type=EntityType.SERIES, entity_id=series_id,
                data_layer=DataLayer.ANALYSIS, record_type="flow_plan",
                payload={"episode_plan": plan,
                         "episode_ids": episodes,
                         "character": flow_mod.propose_character(title),
                         "selected_proposal_id": (selected or {}).get(
                             "proposal_id"),
                         "product_candidates": [
                             {**c, "product_id": pid,
                              "episode_id": first_episode_id}
                             for c, pid in zip(candidates, product_ids)],
                         "data_origin": "mock", "snapshot": {}},
                dedupe_key=f"flow-plan:{series_id}",
                module="flow", source="mock"))
        for entity_type, entity_id in (
                [(EntityType.EPISODE, e) for e in episodes]
                + [(EntityType.PRODUCT, p) for p in product_ids]):
            snap = self.store.get_snapshot(entity_type, entity_id)
            if snap.get("workflow_status") in ("queued", "failed"):
                self.run_workflow(entity_type, entity_id)
        return {
            "series": self.store.get_snapshot(EntityType.SERIES, series_id),
            "episode": self.store.get_snapshot(
                EntityType.EPISODE, first_episode_id),
            "episodes": [self.store.get_snapshot(EntityType.EPISODE, e)
                         for e in episodes],
            "product": self.store.get_snapshot(
                EntityType.PRODUCT, product_ids[0]),
            "products": [self.store.get_snapshot(EntityType.PRODUCT, p)
                         for p in product_ids],
        }

    def _trend_connection(self):
        conn = sqlite3.connect(self.adapter.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    @staticmethod
    def _decode_evidence_row(row: dict) -> dict:
        try:
            provenance = json.loads(row.get("provenance_json") or "{}")
            row["provenance_valid"] = isinstance(provenance, dict)
        except (TypeError, ValueError):
            provenance = {}
            row["provenance_valid"] = False
        try:
            trends = json.loads(row.get("trends_json") or "[]")
            row["trends_valid"] = isinstance(trends, list)
        except (TypeError, ValueError):
            trends = []
            row["trends_valid"] = False
        row["provenance"] = provenance if isinstance(provenance, dict) else {}
        row["trends"] = trends if isinstance(trends, list) else []
        row["fetch_status"], row["data_status"] = ResearchSystem._evidence_statuses(
            row, row["provenance"])
        return row

    @staticmethod
    def _evidence_statuses(row: dict, provenance: dict) -> tuple[str, str]:
        fetch_status = str(provenance.get("fetch_status") or "").upper()
        data_status = str(provenance.get("data_status") or "").upper()
        legacy = str(row.get("status") or "")
        trends = row.get("trends")
        if not isinstance(trends, list):
            try:
                trends = json.loads(row.get("trends_json") or "[]")
            except (TypeError, ValueError):
                trends = []
        if fetch_status not in ("OK", "ERROR"):
            fetch_status = "ERROR" if legacy == "INSUFFICIENT_DATA" and not trends and provenance.get("error_type") else "OK"
        if data_status not in ("OK", "NO_MATCHING_TRENDS", "SOURCE_UNAVAILABLE", "NO_DATA"):
            if fetch_status == "ERROR":
                data_status = "SOURCE_UNAVAILABLE"
            elif trends:
                data_status = "OK"
            else:
                data_status = "NO_MATCHING_TRENDS"
        return fetch_status, data_status

    @staticmethod
    def _refresh_attempt(row: dict | None) -> dict:
        if row is None:
            return {"status": "NOT_FETCHED", "attempted_at": "",
                    "evidence_id": None, "error_category": ""}
        return {
            "status": row["fetch_status"],
            "attempted_at": row["fetched_at"],
            "evidence_id": row["evidence_id"],
            "error_category": row["provenance"].get("error_category", ""),
        }

    def _trend_evidence_rows(self) -> list[dict]:
        conn = self._trend_connection()
        try:
            rows = [dict(r) for r in conn.execute(
                """SELECT * FROM trend_evidence
                   WHERE source_id IN (?,?)
                   ORDER BY fetched_at DESC, evidence_id DESC""",
                flow_mod.TRENDS_SOURCE_IDS)]
        finally:
            conn.close()
        return [self._decode_evidence_row(row) for row in rows]

    def get_cached_trends(self, now=None) -> dict:
        """Read persistent trend_evidence cache only; never fetch.

        ``evidence_id``/``cached_evidence_id``/``selectable_evidence_id``
        always identify the latest successful evidence (if any).  A later
        failed refresh is exposed separately as ``refresh_attempt`` and
        never replaces the selectable successful evidence.
        """
        rows = self._trend_evidence_rows()
        latest_attempt = rows[0] if rows else None
        latest_success = next((r for r in rows if r["fetch_status"] == "OK"), None)
        attempt = self._refresh_attempt(latest_attempt)
        base = {
            "source_id": flow_mod.TRENDS_SOURCE_ID,
            "implementation_status": "IMPLEMENTED",
            "access_status": "PUBLIC_NO_LOGIN",
            "cache_hit": latest_success is not None,
            "fetch_performed": False,
            "ttl_seconds": flow_mod.TRENDS_TTL_SECONDS,
            "refresh_attempt": attempt,
            "refresh_attempt_evidence_id": attempt["evidence_id"],
            "refresh_attempt_status": attempt["status"],
            "refresh_attempt_at": attempt["attempted_at"],
            "last_attempt_at": attempt["attempted_at"],
        }
        if latest_success is None:
            unavailable = bool(latest_attempt and latest_attempt["fetch_status"] == "ERROR")
            return {**base, "status": "SOURCE_UNAVAILABLE" if unavailable else "NO_DATA",
                    "trends": [], "evidence_id": None,
                    "cached_evidence_id": None,
                    "selectable_evidence_id": None,
                    "cached_fetched_at": "",
                    "fetch_status": "ERROR" if unavailable else "NOT_FETCHED",
                    "data_status": "SOURCE_UNAVAILABLE" if unavailable else "NO_DATA",
                    "runtime_status": "SOURCE_UNAVAILABLE" if unavailable else "NOT_TESTED",
                    "freshness": "UNKNOWN",
                    "fetched_at": "",
                    "error_category": attempt["error_category"],
                    "_provenance": latest_attempt["provenance"] if latest_attempt else {}}
        freshness = flow_mod.trend_freshness(latest_success["fetched_at"], now=now)
        later_error = bool(latest_attempt and latest_attempt["evidence_id"] != latest_success["evidence_id"]
                           and latest_attempt["fetch_status"] == "ERROR"
                           and latest_attempt["fetched_at"] >= latest_success["fetched_at"])
        return {**base,
                "status": "SOURCE_UNAVAILABLE" if later_error else latest_success["data_status"],
                "trends": latest_success["trends"],
                "evidence_id": latest_success["evidence_id"],
                "cached_evidence_id": latest_success["evidence_id"],
                "selectable_evidence_id": latest_success["evidence_id"],
                "fetch_status": "ERROR" if later_error else "OK",
                "data_status": "SOURCE_UNAVAILABLE" if later_error else latest_success["data_status"],
                "cached_data_status": latest_success["data_status"],
                "runtime_status": "SOURCE_UNAVAILABLE" if later_error else "OK",
                "freshness": freshness,
                "fetched_at": latest_success["fetched_at"],
                "cached_fetched_at": latest_success["fetched_at"],
                "error_category": attempt["error_category"] if later_error else "",
                "_provenance": latest_success["provenance"]}

    @staticmethod
    def _is_sha256(value) -> bool:
        return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None

    def record_trend_evidence(self, result: dict) -> str:
        """Append RSS evidence; replay at same source/hash/time is idempotent.

        New writes are canonicalized through the shared source-ID map:
        a caller-supplied legacy alias is stored as
        ``google_trends_rss``.  Historical alias rows are not updated.
        """
        provenance = dict(result.get("_provenance") or {})
        submitted_source_id = provenance.get("source_id") or flow_mod.TRENDS_SOURCE_ID
        source_id = flow_mod.canonical_trends_source_id(submitted_source_id)
        if source_id is None:
            raise ValueError("trend evidence source is not Google Trends RSS")
        if provenance.get("source_url") != flow_mod.TRENDS_RSS_URL:
            raise ValueError("trend evidence source_url does not match configured RSS URL")
        if not self._is_sha256(provenance.get("content_hash")):
            raise ValueError("trend evidence content_hash is not SHA-256")
        if not self._is_sha256(provenance.get("normalized_hash")):
            raise ValueError("trend evidence normalized_hash is not SHA-256")
        provenance.update(
            source_id=source_id,
            canonical_source_id=flow_mod.TRENDS_SOURCE_ID,
            source_alias=flow_mod.TRENDS_SOURCE_ALIAS,
            submitted_source_id=submitted_source_id,
        )
        provenance.setdefault("fetch_status", result.get("fetch_status", "ERROR"))
        provenance.setdefault("data_status", result.get("data_status", "SOURCE_UNAVAILABLE"))
        evidence_id = new_id("tev")
        fetched_at = result.get("fetched_at") or now_iso()
        conn = self._trend_connection()
        try:
            conn.execute(
                """INSERT OR IGNORE INTO trend_evidence (evidence_id,
                   source_id, source_url, content_hash, fetched_at, status,
                   trends_json, provenance_json) VALUES (?,?,?,?,?,?,?,?)""",
                (evidence_id, source_id, provenance["source_url"],
                 provenance["content_hash"], fetched_at,
                 result.get("data_status") or result.get("status", ""),
                 json.dumps(result.get("trends", []), ensure_ascii=False),
                 json.dumps(provenance, ensure_ascii=False)))
            conn.commit()
            row = conn.execute(
                """SELECT evidence_id FROM trend_evidence
                   WHERE source_id=? AND content_hash=? AND fetched_at=?""",
                (source_id, provenance["content_hash"], fetched_at)).fetchone()
            return row[0] if row else evidence_id
        finally:
            conn.close()

    def refresh_trends(self, opener=None, fetched_at=None) -> dict:
        """Explicit active fetch with single-flight semantics.

        Accepted limitations: an explicit manual refresh may bypass the
        TTL (TTL labels cache freshness), and single-flight coordination
        is per ResearchSystem instance/process only.
        """
        with self._trend_refresh_state_lock:
            event = self._trend_refresh_event
            holder = self._trend_refresh_holder
            leader = event is None
            if leader:
                event = threading.Event()
                holder = {"result": None, "error": None}
                self._trend_refresh_event = event
                self._trend_refresh_holder = holder
        if not leader:
            event.wait()
            if holder["error"] is not None:
                raise holder["error"]
            return copy.deepcopy(holder["result"])
        try:
            fetched = flow_mod.fetch_trends(opener=opener, fetched_at=fetched_at)
            attempt_evidence_id = self.record_trend_evidence(fetched)
            attempt = {
                "status": fetched["fetch_status"],
                "attempted_at": fetched["fetched_at"],
                "evidence_id": attempt_evidence_id,
                "error_category": fetched.get("error_category", ""),
            }
            fetched.update(
                fetch_performed=True,
                cache_hit=False,
                refresh_attempt=attempt,
                refresh_attempt_evidence_id=attempt_evidence_id,
                refresh_attempt_status=attempt["status"],
                refresh_attempt_at=attempt["attempted_at"],
                last_attempt_at=attempt["attempted_at"],
            )
            if fetched["fetch_status"] == "ERROR":
                cached = self.get_cached_trends()
                # The failed attempt remains recorded as ERROR evidence,
                # but selectable trends/evidence stay with the prior
                # successful record (or None when there is none).
                fetched.update(
                    trends=cached["trends"],
                    evidence_id=cached.get("cached_evidence_id"),
                    cached_evidence_id=cached.get("cached_evidence_id"),
                    selectable_evidence_id=cached.get("selectable_evidence_id"),
                    cached_fetched_at=cached.get("cached_fetched_at", ""),
                    cached_data_status=cached.get("cached_data_status", ""),
                    freshness=cached["freshness"],
                )
            else:
                fetched.update(
                    evidence_id=attempt_evidence_id,
                    cached_evidence_id=attempt_evidence_id,
                    selectable_evidence_id=attempt_evidence_id,
                    cached_fetched_at=fetched["fetched_at"],
                    cached_data_status=fetched["data_status"],
                )
            result = fetched
            holder["result"] = copy.deepcopy(result)
            return result
        except Exception as exc:
            holder["error"] = exc
            raise
        finally:
            with self._trend_refresh_state_lock:
                if self._trend_refresh_event is event:
                    self._trend_refresh_event = None
                    self._trend_refresh_holder = None
            event.set()

    def fetch_and_record_trends(self, opener=None, fetched_at=None) -> dict:
        """Compatibility name for an explicit active fetch."""
        return self.refresh_trends(opener=opener, fetched_at=fetched_at)

    def get_trend_evidence(self, evidence_id: str) -> dict | None:
        conn = self._trend_connection()
        try:
            row = conn.execute(
                "SELECT * FROM trend_evidence WHERE evidence_id=?",
                (evidence_id,)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None
        return self._decode_evidence_row(dict(row))

    def _validate_trend_evidence_integrity(self, row: dict, now=None) -> str:
        """Validate structural/DB field consistency only; return freshness.

        This checks stored fields against each other.  It does not
        recompute any digest from raw source data (no raw snapshot is
        stored) and does not verify content or market claims.
        Provenance is read from the DB row; no client-supplied
        provenance is accepted here.
        """
        prov = row.get("provenance") or {}
        if row.get("source_id") not in flow_mod.TRENDS_SOURCE_IDS:
            raise ValueError("trend evidence integrity error: unknown source")
        if not row.get("provenance_valid") or not row.get("trends_valid"):
            raise ValueError("trend evidence integrity error: invalid stored JSON")
        if row.get("source_url") != flow_mod.TRENDS_RSS_URL:
            raise ValueError("trend evidence integrity error: source_url mismatch")
        if prov.get("source_url") not in (None, flow_mod.TRENDS_RSS_URL):
            raise ValueError("trend evidence integrity error: provenance source_url mismatch")
        if prov.get("source_id") not in (None, *flow_mod.TRENDS_SOURCE_IDS):
            raise ValueError("trend evidence integrity error: provenance source mismatch")
        if prov.get("canonical_source_id") not in (None, flow_mod.TRENDS_SOURCE_ID):
            raise ValueError("trend evidence integrity error: canonical source mismatch")
        if not self._is_sha256(row.get("content_hash")):
            raise ValueError("trend evidence integrity error: content_hash format")
        if prov.get("content_hash") not in (None, row["content_hash"]):
            raise ValueError("trend evidence integrity error: content_hash mismatch")
        if not self._is_sha256(prov.get("normalized_hash")):
            raise ValueError("trend evidence integrity error: normalized_hash format")
        row_fetched_at = flow_mod.parse_iso_datetime(row.get("fetched_at"))
        if row_fetched_at is None:
            raise ValueError("trend evidence integrity error: fetched_at format")
        if prov.get("fetched_at") is not None:
            prov_fetched_at = flow_mod.parse_iso_datetime(prov.get("fetched_at"))
            if prov_fetched_at is None or prov_fetched_at != row_fetched_at:
                raise ValueError(
                    "trend evidence integrity error: provenance fetched_at mismatch")
        # Provenance statuses, when recorded, must be valid values and
        # must not contradict the row (derived statuses / status column)
        # or each other.
        valid_combinations = {
            "OK": {"OK", "NO_MATCHING_TRENDS"},
            "ERROR": {"SOURCE_UNAVAILABLE"},
        }
        prov_fetch = prov.get("fetch_status")
        prov_data = prov.get("data_status")
        if prov_fetch is not None:
            prov_fetch = str(prov_fetch).upper()
            if prov_fetch not in valid_combinations:
                raise ValueError(
                    "trend evidence integrity error: provenance fetch_status invalid")
            if prov_fetch != row.get("fetch_status"):
                raise ValueError(
                    "trend evidence integrity error: provenance fetch_status mismatch")
        if prov_data is not None:
            prov_data = str(prov_data).upper()
            if prov_data not in {"OK", "NO_MATCHING_TRENDS", "SOURCE_UNAVAILABLE"}:
                raise ValueError(
                    "trend evidence integrity error: provenance data_status invalid")
            if prov_data != row.get("data_status"):
                raise ValueError(
                    "trend evidence integrity error: provenance data_status mismatch")
        fetch_status = prov_fetch or row.get("fetch_status")
        data_status = prov_data or row.get("data_status")
        if data_status not in valid_combinations.get(fetch_status, set()):
            raise ValueError(
                "trend evidence integrity error: fetch/data status contradiction")
        # Current writers store the data_status in the row status column.
        # The only legacy values produced by earlier writers were "ok"
        # (normalized to OK here) and INSUFFICIENT_DATA.  The latter was
        # used both for a failed fetch and for a successful fetch with no
        # matching trends, so it may only pair with those two empty-data
        # outcomes.  Anything else is unknown/corrupt, not a new status.
        row_status = str(row.get("status") or "").upper()
        if row_status not in {
                "OK", "NO_MATCHING_TRENDS", "SOURCE_UNAVAILABLE",
                "INSUFFICIENT_DATA"}:
            raise ValueError(
                "trend evidence integrity error: row status invalid")
        if fetch_status == "ERROR" and (
                data_status != "SOURCE_UNAVAILABLE" or row.get("trends")):
            raise ValueError(
                "trend evidence integrity error: ERROR fetch with trends")
        if "SOURCE_UNAVAILABLE" in {row_status, data_status} \
                and row.get("trends"):
            raise ValueError(
                "trend evidence integrity error: SOURCE_UNAVAILABLE with trends")
        if row_status in {"OK", "NO_MATCHING_TRENDS", "SOURCE_UNAVAILABLE"} \
                and row_status != data_status:
            raise ValueError(
                "trend evidence integrity error: row status contradiction")
        if row_status == "INSUFFICIENT_DATA" and data_status not in {
                "NO_MATCHING_TRENDS", "SOURCE_UNAVAILABLE"}:
            raise ValueError(
                "trend evidence integrity error: row status contradiction")
        if data_status == "OK" and not row.get("trends"):
            raise ValueError(
                "trend evidence integrity error: data_status OK without trends")
        if data_status == "NO_MATCHING_TRENDS" and row.get("trends"):
            raise ValueError(
                "trend evidence integrity error: NO_MATCHING_TRENDS with trends")
        return flow_mod.trend_freshness(row["fetched_at"], now=now)

    def validate_trend_evidence_reference(self, evidence_id: str, keyword: str, now=None) -> dict:
        row = self.get_trend_evidence(evidence_id)
        if row is None:
            raise ValueError("invalid Google Trends evidence reference")
        freshness = self._validate_trend_evidence_integrity(row, now=now)
        if row["fetch_status"] != "OK":
            raise ValueError("Google Trends evidence is not a successful fetch")
        wanted = flow_mod.normalize_keyword(keyword)
        if not any(flow_mod.normalize_keyword(t.get("keyword", "")) == wanted
                   for t in row["trends"] if isinstance(t, dict)):
            raise ValueError("keyword is not present in Google Trends evidence")
        prov = row["provenance"]
        return {
            "evidence_id": row["evidence_id"],
            "source_id": row["source_id"],
            "canonical_source_id": flow_mod.TRENDS_SOURCE_ID,
            "source_url": row["source_url"],
            "fetched_at": row["fetched_at"],
            "content_hash": row["content_hash"],
            "normalized_hash": prov["normalized_hash"],
            # VERIFIED means only structural/DB field consistency of
            # this stored record.  No digest is recomputed from raw
            # source data (none is stored), and neither content nor
            # market claims are verified; it is not approval.
            "reference_status": "VERIFIED",
            "evidence_integrity_status": "VERIFIED",
            "verification_scope": (
                "STRUCTURAL_DB_FIELD_CONSISTENCY_ONLY_"
                "NO_RAW_DIGEST_RECOMPUTATION_"
                "NO_CONTENT_OR_MARKET_VERIFICATION"),
            "digest_recomputed_from_raw_source": False,
            "content_verified": False,
            "market_verified": False,
            "fetch_status": row["fetch_status"],
            "data_status": row["data_status"],
            "freshness": freshness,
        }

    def build_content(self, series_id: str, episode_id: str,
                      product_id: str | None = None) -> dict:
        """Content only from approved Series/Episode (+ optional Product)."""
        series = self.store.get_snapshot(EntityType.SERIES, series_id)
        episode = self.store.get_snapshot(EntityType.EPISODE, episode_id)
        product = (self.store.get_snapshot(EntityType.PRODUCT, product_id)
                   if product_id else None)
        if not series or not episode or (product_id and not product):
            raise KeyError("series/episode/product not found")
        # Viewer pain lives in the flow_plan log (mock proposals);
        # merge it so Content shows pain/desire/resolution angle.
        import json as _json
        plan_item, candidate = {}, {}
        for row in self.store.list_logs():
            payload = row.get("payload") or _json.loads(
                row.get("payload_json") or "{}")
            if row.get("record_type") == "flow_plan":
                for item in payload.get("episode_plan", []):
                    if item.get("title") == episode.get("title"):
                        plan_item = item
                for cand in payload.get("product_candidates", []):
                    if product_id and cand.get("product_id") == product_id:
                        candidate = cand
        package = flow_mod.build_content_package(
            series, {**episode, **plan_item},
            {**product, **candidate, "name": product.get("title")}
            if product else None)
        log = ResearchLog(
            entity_type=EntityType.EPISODE, entity_id=episode_id,
            data_layer=DataLayer.ANALYSIS, record_type="content_package",
            payload={"content_package": package, "snapshot": {}},
            dedupe_key=f"content:{episode_id}:{product_id or 'none'}:{new_id('c')}",
            module="flow", source="mock")
        self.store.commit_log_and_snapshot(log)
        return package

    def rank_episodes(self, episodes: list | None = None) -> list:
        """Episode ranking by editorial_score only (never commercial)."""
        if episodes is None:
            episodes = self.store.list_snapshots(EntityType.EPISODE)
        return self.mu.rank_episodes(episodes)

    # -- workflows: Goal -> Mu assigns -> Claude researches -> Mu validates,
    #    normalizes, evaluates, distributes -> waiting for user approval -----
    def run_workflow(self, entity_type: EntityType, entity_id: str,
                     force_fail_module: str | None = None, keyword="",
                     keyword_origin="MANUAL", evidence_references=None) -> dict:
        snap = self.store.get_snapshot(entity_type, entity_id)
        if not snap:
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        if entity_type == EntityType.EPISODE:
            series = self.store.get_snapshot(EntityType.SERIES, snap.get("series_id", ""))
            if not series or series.get("approval_status") != "approved":
                raise WorkflowBlocked(
                    "Episode workflow requires an approved Series first")
        workflow = f"{entity_type.value}_workflow"
        run_id = self.ops.create_run(workflow, entity_type.value, entity_id)
        title = snap["title"]
        try:
            with self.ops.writer_lock():
                accepted, evidence_ids, parent = self._research_rounds(
                    run_id, workflow, entity_type, entity_id, title,
                    snap.get("last_applied_log_id", ""), force_fail_module,
                    keyword=keyword, keyword_origin=keyword_origin,
                    evidence_references=evidence_references)
                if accepted is None:
                    self.ops.update_run(run_id, "paused",
                                        "insufficient evidence after bounded rounds")
                    return self.store.get_snapshot(entity_type, entity_id)
                parent = self._run_mu_step(
                    run_id, entity_type, entity_id, "mu_normalize", parent,
                    payload={**self.mu.normalize(entity_type.value, title, accepted),
                             "task_id": accepted.task_id},
                    snapshot={"research_status": "evidence_ready",
                              "workflow_status": "running",
                              "evidence_count": len(accepted.sources)},
                    force_fail_module=force_fail_module)
                product_count = len(self.links.list_products_for_episode(entity_id)) \
                    if entity_type == EntityType.EPISODE else 0
                evaluation = self.mu.evaluate(
                    entity_type.value, title, accepted, product_count, evidence_ids)
                self._run_mu_step(
                    run_id, entity_type, entity_id, "mu_evaluate", parent,
                    payload=evaluation["payload"], snapshot=evaluation["snapshot"],
                    force_fail_module=force_fail_module)
            self.ops.update_run(run_id, "waiting_approval")
        except Exception as exc:
            self.ops.update_run(run_id, "failed", str(exc))
            self._record_workflow_error(entity_type, entity_id, str(exc))
            raise
        return self.store.get_snapshot(entity_type, entity_id)

    def _research_rounds(self, run_id, workflow, entity_type, entity_id, title,
                         parent_log_id, force_fail_module, keyword="",
                         keyword_origin="MANUAL", evidence_references=None):
        """Mu assigns ResearchTask -> Claude executes -> Mu validates.
        Insufficient evidence triggers a bounded supplemental task."""
        spec = MODULES["claude_research"]
        task = self.mu.create_task(
            workflow, entity_type.value, entity_id, title, keyword=keyword,
            keyword_origin=keyword_origin,
            evidence_references=evidence_references)
        evidence_ids = []
        while True:
            execution_id = self.ops.create_execution(
                run_id, spec.name, spec.version, entity_type.value, entity_id,
                f"{run_id}:claude_research:r{task.round}:{entity_id}")
            try:
                if force_fail_module == "claude_research":
                    raise RuntimeError("forced failure in module claude_research (test injection)")
                result = self.claude.execute(task, title)
            except Exception as exc:
                self.ops.update_execution(execution_id, "failed", str(exc))
                raise
            # RAW_SOURCE: task assignment + Claude result + sources, traceable.
            raw_log = ResearchLog(
                entity_type=entity_type, entity_id=entity_id,
                data_layer=DataLayer.RAW_SOURCE, record_type="claude_research_result",
                payload={"research_task": task.to_dict(),
                         "research_result": result.to_dict(),
                         "snapshot": {"research_status": "collecting",
                                      "workflow_status": "running",
                                      "evidence_count": len(result.sources)}},
                dedupe_key=f"{run_id}:claude_research:r{task.round}:{entity_id}",
                module=spec.name, module_version=spec.version,
                source="mock_claude_research", parent_log_id=parent_log_id,
            )
            spec.check_output(spec.layer, raw_log.payload["snapshot"])
            self.ops.checkpoint(run_id, execution_id, entity_type.value, entity_id,
                                "prepared", raw_log.dedupe_key, raw_log.log_id)
            self.store.append_log_verified(raw_log)
            self.ops.checkpoint(run_id, execution_id, entity_type.value, entity_id,
                                "log_verified", raw_log.dedupe_key, raw_log.log_id)
            self.store.apply_snapshot(entity_type, entity_id)
            self.ops.update_execution(execution_id, "succeeded")
            evidence_ids.append(raw_log.log_id)
            parent_log_id = raw_log.log_id

            validation = self.mu.validate(task, result, title)
            exhausted = task.round >= task.max_rounds
            if validation["accepted"]:
                self._log_mu_analysis(
                    run_id, entity_type, entity_id, "mu_validation", parent_log_id,
                    {"task_id": task.task_id, "validation": validation,
                     "confirmed_evidence_log_ids": [parent_log_id]},
                    {"research_status": "evidence_ready", "workflow_status": "running"})
                return result, evidence_ids, parent_log_id
            if exhausted:
                # Bounded: stop safely, do not distribute insufficient data as
                # fact. Mark explicitly as insufficient_data: missing evidence
                # is NOT a low/negative quality evaluation, so score is
                # cleared and recommendation says insufficient_data.
                self._log_mu_analysis(
                    run_id, entity_type, entity_id, "mu_validation", parent_log_id,
                    {"task_id": task.task_id, "validation": validation,
                     "confirmed_evidence_log_ids": [],
                     "outcome": "insufficient_data"},
                    {"research_status": "needs_more_research",
                     "workflow_status": "paused",
                     "data_quality": "insufficient_data",
                     "score": None,
                     "recommendation": "insufficient_data",
                     "summary": "Chưa đủ bằng chứng để đánh giá "
                                "(insufficient_data) — đây không phải đánh giá "
                                "chất lượng thấp; cần research bổ sung."})
                return None, evidence_ids, parent_log_id
            task = self.mu.supplemental_task(task, validation["missing_data"])
            parent_log_id = self._log_mu_analysis(
                run_id, entity_type, entity_id, "mu_supplemental_request", parent_log_id,
                {"validation": validation, "supplemental_task": task.to_dict()},
                {"research_status": "collecting", "workflow_status": "running"})

    def _log_mu_analysis(self, run_id, entity_type, entity_id, record_type,
                         parent_log_id, payload, snapshot) -> str:
        log = ResearchLog(
            entity_type=entity_type, entity_id=entity_id,
            data_layer=DataLayer.ANALYSIS, record_type=record_type,
            payload={**payload, "snapshot": snapshot},
            dedupe_key=f"{run_id}:{record_type}:{new_id('m')}",
            module="mu_orchestrator", source="mu_orchestrator",
            parent_log_id=parent_log_id,
        )
        self.store.commit_log_and_snapshot(log)
        return log.log_id

    def _run_mu_step(self, run_id, entity_type, entity_id, step, parent_log_id,
                     payload, snapshot, force_fail_module=None) -> str:
        spec = MODULES[step]
        execution_id = self.ops.create_execution(
            run_id, spec.name, spec.version, entity_type.value, entity_id,
            f"{run_id}:{step}:{entity_id}")
        attempt = 0
        while True:
            attempt += 1
            try:
                if force_fail_module == step:
                    raise RuntimeError(f"forced failure in module {step} (test injection)")
                spec.check_output(spec.layer, snapshot)
                log = ResearchLog(
                    entity_type=entity_type, entity_id=entity_id,
                    data_layer=spec.layer, record_type=spec.name,
                    payload={**payload, "snapshot": snapshot},
                    dedupe_key=f"{run_id}:{step}:{entity_id}",
                    module=spec.name, module_version=spec.version,
                    source=spec.agent, parent_log_id=parent_log_id,
                )
                self.ops.checkpoint(run_id, execution_id, entity_type.value,
                                    entity_id, "prepared", log.dedupe_key, log.log_id)
                self.store.append_log_verified(log)
                self.ops.checkpoint(run_id, execution_id, entity_type.value,
                                    entity_id, "log_verified", log.dedupe_key, log.log_id)
                self.store.apply_snapshot(entity_type, entity_id)
                self.ops.checkpoint(run_id, execution_id, entity_type.value,
                                    entity_id, "snapshot_applied", log.dedupe_key, log.log_id)
                self.ops.update_execution(execution_id, "succeeded", attempt=attempt)
                return log.log_id
            except PermissionDenied:
                self.ops.update_execution(execution_id, "failed", "permission denied", attempt)
                raise
            except Exception as exc:
                if attempt > spec.max_retries:
                    self.ops.update_execution(execution_id, "failed", str(exc), attempt)
                    raise
                self.ops.update_execution(execution_id, "retrying", str(exc), attempt)

    def rerun_module(self, entity_type: EntityType, entity_id: str, step: str) -> dict:
        """Rerun one Mu module independently: new execution, new log/version,
        RAW data preserved, other workflows untouched."""
        snap = self.store.get_snapshot(entity_type, entity_id)
        if not snap:
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        if step not in ("mu_normalize", "mu_evaluate"):
            raise ValueError("only mu_normalize/mu_evaluate can be rerun directly; "
                             "claude_research reruns via the full workflow")
        run_id = self.ops.create_run(f"rerun_{step}", entity_type.value, entity_id)
        title = snap["title"]
        with self.ops.writer_lock():
            if step == "mu_normalize":
                payload, snapshot = {"normalized": {"topic": title, "rerun": True}}, \
                    {"research_status": "evidence_ready", "workflow_status": "running"}
            else:
                product_count = len(self.links.list_products_for_episode(entity_id)) \
                    if entity_type == EntityType.EPISODE else 0
                evaluation = self.mu.evaluate(entity_type.value, title, None, product_count)
                payload, snapshot = evaluation["payload"], evaluation["snapshot"]
            self._run_mu_step(run_id, entity_type, entity_id, step,
                              snap.get("last_applied_log_id", ""), payload, snapshot)
        self.ops.update_run(run_id, "completed")
        return self.store.get_snapshot(entity_type, entity_id)

    def _record_workflow_error(self, entity_type, entity_id, error):
        try:
            log = ResearchLog(
                entity_type=entity_type, entity_id=entity_id,
                data_layer=DataLayer.ANALYSIS, record_type="workflow_error",
                payload={"error": error,
                         "snapshot": {"workflow_status": "failed", "error": error}},
                dedupe_key=f"wf-error:{entity_id}:{new_id('e')}",
                module="engine", source="engine",
            )
            self.store.commit_log_and_snapshot(log)
        except Exception:
            pass  # operational run record already holds the error

    # Convenience wrappers
    def run_series(self, series_id, **kw):
        return self.run_workflow(EntityType.SERIES, series_id, **kw)

    def run_episode(self, episode_id, **kw):
        return self.run_workflow(EntityType.EPISODE, episode_id, **kw)

    def run_product(self, product_id, **kw):
        return self.run_workflow(EntityType.PRODUCT, product_id, **kw)

    def decide(self, actor, entity_type, entity_id, decision, note=""):
        return self.approvals.decide(actor, entity_type, entity_id, decision, note)
