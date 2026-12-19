"""Autonomous engine, approval service, and Episode-Product repository.

Approval rule (Architecture Freeze): DECISION logs are the source of truth
for approval history/status. A human DECISION comes only from a valid user
action via ApprovalService. An automation DECISION comes only from the
Policy Engine under Káo's pre-authorized policy, recorded with
actor_type=automation (never under the user's identity). Muse, Claude and
all AI modules are permission-blocked from deciding or approving.
"""
from __future__ import annotations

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
    def start_from_keyword(self, keyword: str) -> dict:
        """Single user input. Creates a Series from the keyword and runs the
        Series workflow to waiting_approval. Nothing is auto-approved."""
        keyword = (keyword or "").strip()
        if not keyword:
            raise ValueError("keyword must not be empty")
        series_id = self.create_series(
            keyword, idea=f"Keyword intake: {keyword}")
        # Káo flow: keep original + normalized keyword and mock Series
        # proposals (fact/idea/cultural-claim separated) in the log;
        # provenance stays internal, main tables show no source links.
        log = ResearchLog(
            entity_type=EntityType.SERIES, entity_id=series_id,
            data_layer=DataLayer.ANALYSIS, record_type="keyword_proposals",
            payload={"keyword_original": keyword,
                     "keyword_normalized": flow_mod.normalize_keyword(keyword),
                     "series_proposals": flow_mod.propose_series(keyword),
                     "character": flow_mod.propose_character(keyword),
                     "data_origin": "mock", "snapshot": {}},
            dedupe_key=f"keyword-proposals:{series_id}",
            module="flow", source="mock")
        self.store.commit_log_and_snapshot(log)
        result = self.run_series(series_id)
        result["keyword_original"] = keyword
        result["keyword_normalized"] = flow_mod.normalize_keyword(keyword)
        result["series_proposals"] = flow_mod.propose_series(keyword)
        return result

    def continue_after_series_approval(self, series_id: str) -> dict:
        """After the USER approves a Series, auto-develop Episode and Product
        candidates, link them via the repository, and run their workflows to
        waiting_approval. Idempotent: re-approval/retry reuses the existing
        auto candidates instead of duplicating them. Approves nothing."""
        series = self.store.get_snapshot(EntityType.SERIES, series_id)
        if not series:
            raise KeyError(f"series {series_id} not found")
        if series.get("approval_status") != "approved":
            raise WorkflowBlocked(
                "continue_after_series_approval requires a user-approved Series")
        title = series["title"]
        episode_title = f"{title} — Episode ứng viên 1"
        episode = next(
            (e for e in self.store.list_snapshots(EntityType.EPISODE)
             if e.get("series_id") == series_id and e.get("title") == episode_title),
            None)
        episode_id = episode["id"] if episode else self.create_episode(
            series_id, episode_title,
            idea=f"Tự động phát triển từ Series đã duyệt: {title}")
        product_title = f"Sản phẩm ứng viên cho {title}"
        linked_ids = {l.product_id
                      for l in self.links.list_products_for_episode(episode_id)}
        product = next(
            (p for p in self.store.list_snapshots(EntityType.PRODUCT)
             if p.get("title") == product_title and p["id"] in linked_ids),
            None)
        product_id = product["id"] if product else self.create_product(
            product_title, idea=f"Tự động đề xuất tích hợp vào {episode_title}")
        self.links.link(episode_id, product_id)  # idempotent candidate link
        # Káo flow enrichment (mock): episode plan, character profile,
        # winning-product sheet rows with Win Score/completeness.
        already = any(r.get("record_type") == "flow_plan"
                      for r in self.store.list_logs(
                          EntityType.SERIES, series_id))
        flow_log = None if already else ResearchLog(
            entity_type=EntityType.SERIES, entity_id=series_id,
            data_layer=DataLayer.ANALYSIS, record_type="flow_plan",
            payload={"episode_plan": flow_mod.propose_episodes(title),
                     "character": flow_mod.propose_character(title),
                     "product_candidates": flow_mod.propose_products(
                         episode_title),
                     "data_origin": "mock", "snapshot": {}},
            dedupe_key=f"flow-plan:{series_id}:{episode_id}:{product_id}",
            module="flow", source="mock")
        if flow_log is not None:
            self.store.commit_log_and_snapshot(flow_log)
        for entity_type, entity_id in ((EntityType.EPISODE, episode_id),
                                       (EntityType.PRODUCT, product_id)):
            snap = self.store.get_snapshot(entity_type, entity_id)
            if snap.get("workflow_status") in ("queued", "failed"):
                self.run_workflow(entity_type, entity_id)
        return {
            "series": self.store.get_snapshot(EntityType.SERIES, series_id),
            "episode": self.store.get_snapshot(EntityType.EPISODE, episode_id),
            "product": self.store.get_snapshot(EntityType.PRODUCT, product_id),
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
        package = flow_mod.build_content_package(
            series, episode,
            {**product, "name": product.get("title")} if product else None)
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
                     force_fail_module: str | None = None) -> dict:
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
                    snap.get("last_applied_log_id", ""), force_fail_module)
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
                         parent_log_id, force_fail_module):
        """Mu assigns ResearchTask -> Claude executes -> Mu validates.
        Insufficient evidence triggers a bounded supplemental task."""
        spec = MODULES["claude_research"]
        task = self.mu.create_task(workflow, entity_type.value, entity_id, title)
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
