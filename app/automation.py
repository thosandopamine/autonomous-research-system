"""Automation Policy Engine — Káo's filters, shadow mode by default.

Rules evaluate PASS / FAIL / UNKNOWN; UNKNOWN is never PASS. A policy is
disabled + shadow until Káo grants live authorization per entity/action.
Auto-approve and auto-run are separate grants. Kill switches fail closed.
Every evaluation is recorded; a live PASS with authorization creates an
automation DECISION (actor_type=automation) via ApprovalService.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from .models import EntityType, canonical_hash, new_id, now_iso

RULE_FIELDS = {
    "min_editorial_score": ("editorial_score", "min"),
    "min_commercial_score": ("commercial_score", "min"),
    "min_score": ("score", "min"),
    "min_evidence_count": ("evidence_count", "min"),
    "required_data_quality": ("data_quality", "eq"),
    "allowed_categories": ("category", "in"),
    # Káo product filter (Nong sample): win/rating/commission/completeness/fit
    "min_win_score": ("win_score", "min"),
    "min_rating": ("rating", "min"),
    "min_commission_rate": ("commission_rate", "min"),
    "min_data_completeness": ("data_completeness", "min"),
    "min_episode_fit": ("episode_fit", "min"),
    "required_evidence_status": ("evidence_status", "eq"),
}
AUTO_MODES = ("AUTO_APPROVE", "AUTO_EXECUTE", "MANUAL_REVIEW")


class PolicyEngine:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    # -- policy CRUD ---------------------------------------------------------
    def create_policy(self, entity_type: str, conditions: dict,
                      auto_approve: bool = False, auto_run: bool = False,
                      policy_id: str | None = None) -> dict:
        EntityType(entity_type)
        unknown = set(conditions) - set(RULE_FIELDS)
        if unknown:
            raise ValueError(f"unknown filter rules: {sorted(unknown)}")
        policy_id = policy_id or new_id("pol")
        body = {"policy_id": policy_id, "entity_type": entity_type,
                "conditions": conditions, "auto_approve": auto_approve,
                "auto_run": auto_run}
        policy_hash = canonical_hash(body)
        now = now_iso()
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO automation_policies (policy_id, entity_type,
                   version, policy_hash, enabled, mode, auto_approve, auto_run,
                   conditions_json, created_at, updated_at)
                   VALUES (?,?,1,?,0,'shadow',?,?,?,?,?)""",
                (policy_id, entity_type, policy_hash, int(auto_approve),
                 int(auto_run), json.dumps(conditions, ensure_ascii=False),
                 now, now))
            conn.commit()
        finally:
            conn.close()
        return self.get_policy(policy_id)

    def get_policy(self, policy_id: str) -> dict | None:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM automation_policies WHERE policy_id=?",
                (policy_id,)).fetchone()
            return self._decode(row) if row else None
        finally:
            conn.close()

    def list_policies(self, entity_type: str | None = None) -> list[dict]:
        conn = self._conn()
        try:
            rows = conn.execute(
                "SELECT * FROM automation_policies" +
                (" WHERE entity_type=?" if entity_type else "") +
                " ORDER BY created_at",
                (entity_type,) if entity_type else ()).fetchall()
            return [self._decode(r) for r in rows]
        finally:
            conn.close()

    @staticmethod
    def _decode(row) -> dict:
        data = dict(row)
        data["conditions"] = json.loads(data.pop("conditions_json") or "{}")
        for key in ("enabled", "auto_approve", "auto_run"):
            data[key] = bool(data[key])
        return data

    @staticmethod
    def _policy_body(policy: dict) -> dict:
        return {"policy_id": policy["policy_id"],
                "entity_type": policy["entity_type"],
                "conditions": policy["conditions"],
                "auto_approve": bool(policy["auto_approve"]),
                "auto_run": bool(policy["auto_run"])}

    def recomputed_hash(self, policy: dict) -> str:
        return canonical_hash(self._policy_body(policy))

    def update_policy(self, policy_id: str, conditions: dict | None = None,
                      auto_approve: bool | None = None,
                      auto_run: bool | None = None) -> dict:
        """Any policy change bumps version, recomputes hash, and voids the
        previous authorization (back to disabled+shadow, fail closed)."""
        policy = self.get_policy(policy_id)
        if policy is None:
            raise KeyError(f"policy {policy_id} not found")
        if conditions is not None:
            unknown = set(conditions) - set(RULE_FIELDS)
            if unknown:
                raise ValueError(f"unknown filter rules: {sorted(unknown)}")
            policy["conditions"] = conditions
        if auto_approve is not None:
            policy["auto_approve"] = auto_approve
        if auto_run is not None:
            policy["auto_run"] = auto_run
        new_hash = self.recomputed_hash(policy)
        conn = self._conn()
        try:
            conn.execute(
                """UPDATE automation_policies SET version=version+1,
                   policy_hash=?, conditions_json=?, auto_approve=?,
                   auto_run=?, enabled=0, mode='shadow',
                   authorization_id='', approved_by='', approved_at='',
                   authorized_scope='', effective_from='',
                   effective_until='', updated_at=? WHERE policy_id=?""",
                (new_hash, json.dumps(policy["conditions"], ensure_ascii=False),
                 int(policy["auto_approve"]), int(policy["auto_run"]),
                 now_iso(), policy_id))
            conn.execute(
                "UPDATE automation_authorizations SET revoked_at=? "
                "WHERE policy_id=? AND revoked_at=''",
                (now_iso(), policy_id))
            conn.commit()
        finally:
            conn.close()
        return self.get_policy(policy_id)

    def authorize(self, policy_id: str, *, principal=None,
                  approved_by=None,
                  scopes: list[str] | None = None, mode: str = "live",
                  effective_from: str = "", effective_until: str = "") -> dict:
        """Record Káo's grant. Requires an authenticated Principal whose
        session is re-verified against owner_sessions; a free-form
        approved_by string is rejected outright. Scopes are granted
        separately: auto_approve and/or auto_run."""
        if mode not in ("shadow", "live"):
            raise ValueError("mode must be shadow or live")
        if approved_by is not None:
            raise ValueError(
                "approved_by free-form strings are not accepted; pass an "
                "authenticated Principal from OwnerAuth")
        from .auth import AuthError, OwnerAuth
        try:
            principal = OwnerAuth(self.db_path).verify_principal(principal)
        except AuthError as exc:
            raise ValueError(str(exc)) from exc
        approved_by = principal.username
        policy = self.get_policy(policy_id)
        if policy is None:
            raise KeyError(f"policy {policy_id} not found")
        if self.recomputed_hash(policy) != policy["policy_hash"]:
            raise ValueError("policy hash mismatch; refusing to authorize "
                             "a tampered policy")
        if scopes is None:
            scopes = [name for name in ("auto_approve", "auto_run")
                      if policy[name]]
        scopes = sorted(set(scopes))
        if not scopes or not set(scopes) <= {"auto_approve", "auto_run"}:
            raise ValueError("scopes must grant auto_approve and/or auto_run")
        for name in scopes:
            if not policy[name]:
                raise ValueError(
                    f"policy does not enable {name}; cannot grant that scope")
        authorization_id = new_id("auth")
        now = now_iso()
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO automation_authorizations (authorization_id,
                   policy_id, policy_version, policy_hash, entity_type,
                   scopes_json, mode, approved_by, approved_at,
                   effective_from, effective_until)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (authorization_id, policy_id, policy["version"],
                 policy["policy_hash"], policy["entity_type"],
                 json.dumps(scopes), mode, approved_by, now,
                 effective_from or now, effective_until))
            conn.execute(
                """UPDATE automation_policies SET enabled=1, mode=?,
                   authorization_id=?, approved_by=?, approved_at=?,
                   authorized_scope=?, effective_from=?, effective_until=?,
                   updated_at=? WHERE policy_id=?""",
                (mode, authorization_id, approved_by, now,
                 json.dumps(scopes), effective_from or now, effective_until,
                 now, policy_id))
            conn.commit()
        finally:
            conn.close()
        return self.get_policy(policy_id)

    def _valid_authorization(self, policy: dict) -> tuple[dict | None, str]:
        """Re-verify hash + authorization record + effective window.
        Any mismatch fails closed with a reason."""
        if self.recomputed_hash(policy) != policy["policy_hash"]:
            return None, "policy_hash_tampered"
        if not policy.get("authorization_id"):
            return None, "no_authorization"
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM automation_authorizations "
                "WHERE authorization_id=?",
                (policy["authorization_id"],)).fetchone()
        finally:
            conn.close()
        if row is None:
            return None, "authorization_record_missing"
        auth = dict(row)
        auth["scopes"] = json.loads(auth.pop("scopes_json") or "[]")
        if auth["revoked_at"]:
            return None, "authorization_revoked"
        if auth["policy_id"] != policy["policy_id"] or                 auth["policy_version"] != policy["version"] or                 auth["policy_hash"] != policy["policy_hash"] or                 auth["entity_type"] != policy["entity_type"]:
            return None, "authorization_policy_mismatch"
        now = datetime.now(timezone.utc)
        for field, is_start in (("effective_from", True),
                                ("effective_until", False)):
            value = auth.get(field) or ""
            if not value:
                continue
            try:
                moment = datetime.fromisoformat(value)
            except ValueError:
                return None, f"authorization_{field}_invalid"
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=timezone.utc)
            if is_start and now < moment:
                return None, "authorization_not_yet_effective"
            if not is_start and now > moment:
                return None, "authorization_expired"
        return auth, ""

    def disable_policy(self, policy_id: str) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "UPDATE automation_policies SET enabled=0, mode='shadow', "
                "updated_at=? WHERE policy_id=?", (now_iso(), policy_id))
            conn.commit()
        finally:
            conn.close()

    # -- kill switch ---------------------------------------------------------
    def set_kill_switch(self, scope: str, on: bool) -> None:
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO automation_settings VALUES (?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (f"kill_switch:{scope}", "1" if on else "0"))
            conn.commit()
        finally:
            conn.close()

    def kill_switch_on(self, entity_type: str) -> bool:
        conn = self._conn()
        try:
            rows = dict(conn.execute(
                "SELECT key, value FROM automation_settings WHERE key IN (?,?)",
                ("kill_switch:global", f"kill_switch:{entity_type}")))
            return rows.get("kill_switch:global") == "1" or \
                rows.get(f"kill_switch:{entity_type}") == "1"
        finally:
            conn.close()

    # -- evaluation ------------------------------------------------------------
    def evaluate(self, policy: dict, snapshot: dict) -> dict:
        results = {}
        for rule, threshold in policy["conditions"].items():
            field, kind = RULE_FIELDS[rule]
            value = snapshot.get(field)
            if value is None or value == "":
                results[rule] = {"result": "UNKNOWN", "value": value,
                                 "threshold": threshold}
            elif kind == "min":
                results[rule] = {
                    "result": "PASS" if float(value) >= float(threshold) else "FAIL",
                    "value": value, "threshold": threshold}
            elif kind == "eq":
                results[rule] = {
                    "result": "PASS" if value == threshold else "FAIL",
                    "value": value, "threshold": threshold}
            else:  # in
                results[rule] = {
                    "result": "PASS" if value in threshold else "FAIL",
                    "value": value, "threshold": threshold}
        values = [r["result"] for r in results.values()]
        outcome = ("FAIL" if "FAIL" in values else
                   "UNKNOWN" if "UNKNOWN" in values or not values else "PASS")
        return {"outcome": outcome, "rule_results": results}

    def evaluate_and_act(self, system, entity_type: EntityType,
                         entity_id: str) -> dict:
        """Evaluate enabled policies; act per separate scope grant.
        Hash/authorization/effective-window re-verified every time;
        any mismatch fails closed to manual review."""
        snapshot = system.store.get_snapshot(entity_type, entity_id)
        if not snapshot:
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        evidence_ids = system.store.verified_evidence_log_ids(
            entity_type, entity_id)
        # Mock guard (P0): any mock-origin research/product data blocks
        # BOTH auto-approve and auto-execute, whatever the rules say.
        entity_logs = system.store.list_logs(entity_type, entity_id)
        _mock_record_types = {"claude_research_result", "flow_plan",
                              "keyword_proposals", "product_candidate",
                              "content_package"}
        mock_data = (
            snapshot.get("data_origin") == "mock"
            or any(r.get("data_origin") == "mock"
                   and r.get("record_type") in _mock_record_types
                   for r in entity_logs))
        mock_reason = "mock_data_blocked:manual_review_only" if mock_data else ""
        # Pain enforcement (direct, not via optional policy rules):
        # a Product auto-approves/auto-executes ONLY with consistent
        # pain_fit >= 70 AND pain_match_status == MATCH read from the
        # product candidate data / projection. Missing or inconsistent
        # pain data => UNKNOWN/BLOCKED, never auto.
        pain_blocked, pain_reason, pain_detail = False, "", {}
        if entity_type == EntityType.PRODUCT:
            pain_blocked, pain_reason, pain_detail = \
                self._pain_gate(snapshot, entity_logs)
        outcomes = []
        for policy in self.list_policies(entity_type.value):
            evaluation = self.evaluate(policy, snapshot)
            action, decision_log_id, reason = "none", "", ""
            auth, auth_problem = self._valid_authorization(policy)
            scopes = set(auth["scopes"]) if auth else set()
            base_blocked = (
                mock_data or pain_blocked
                or not policy["enabled"] or policy["mode"] != "live"
                or auth is None or self.kill_switch_on(entity_type.value)
                or snapshot.get("data_quality") == "insufficient_data"
                # INCOMPLETE win score / insufficient evidence: fail closed
                or snapshot.get("win_score_status") == "INCOMPLETE"
                or snapshot.get("evidence_status") == "INSUFFICIENT_DATA")
            if evaluation["outcome"] == "PASS" and not base_blocked:
                if "auto_approve" in scopes and policy["auto_approve"] and \
                        snapshot.get("approval_status") == "pending":
                    decided = system.approvals.decide_automation(
                        entity_type, entity_id, "approved",
                        policy_id=policy["policy_id"],
                        policy_version=policy["version"],
                        policy_hash=policy["policy_hash"],
                        authorization_id=policy["authorization_id"],
                        rule_results=evaluation["rule_results"],
                        evidence_log_ids=evidence_ids,
                        reason="automation filter PASS")
                    action = "auto_approved"
                    decision_log_id = decided.get("latest_decision_log_id", "")
                    snapshot = decided
                if "auto_run" in scopes and policy["auto_run"] and \
                        snapshot.get("approval_status") == "approved":
                    ran = self._auto_run(system, entity_type, entity_id,
                                         snapshot)
                    if ran:
                        action = (action + "+auto_run").strip("+")
                        snapshot = system.store.get_snapshot(
                            entity_type, entity_id)
                if action == "none":
                    reason = ("no granted scope applies "
                              f"(scopes={sorted(scopes)}, "
                              f"approval={snapshot.get('approval_status')})")
            elif auth_problem:
                reason = auth_problem
            elif pain_blocked and evaluation["outcome"] == "PASS":
                reason = pain_reason
            elif mock_reason and evaluation["outcome"] == "PASS":
                reason = mock_reason
            elif evaluation["outcome"] == "PASS":
                reason = "shadow/disabled/kill-switch: manual review"
            self._record_evaluation(policy, entity_type, entity_id, snapshot,
                                    evaluation, action, decision_log_id,
                                    reason, evidence_ids)
            outcomes.append({"policy_id": policy["policy_id"],
                             "outcome": ("UNKNOWN" if pain_blocked
                                         and evaluation["outcome"] == "PASS"
                                         else evaluation["outcome"]),
                             "pain_gate": pain_detail,
                             "rule_results": evaluation["rule_results"],
                             "action": action, "reason": reason,
                             "mode": policy["mode"],
                             "evidence_log_ids": evidence_ids})
        return {"entity_type": entity_type.value, "entity_id": entity_id,
                "evaluations": outcomes,
                "snapshot": system.store.get_snapshot(entity_type, entity_id)}

    @staticmethod
    def _pain_gate(snapshot: dict, entity_logs: list) -> tuple:
        """(blocked, reason, detail) from consistent product data.

        Sources, in order: latest product_candidate log payload, then
        snapshot/projection fields when present. Conflicting values
        between sources block (inconsistent data is not evidence).
        """
        candidate = {}
        for row in entity_logs:
            if row.get("record_type") == "product_candidate":
                payload = row.get("payload")
                if not isinstance(payload, dict):
                    try:
                        payload = json.loads(row.get("payload_json") or "{}")
                    except (ValueError, TypeError):
                        payload = {}
                if isinstance(payload.get("candidate"), dict):
                    candidate = payload["candidate"]
        detail = {"pain_fit": None, "pain_match_status": None,
                  "threshold": 70}

        def _seen_key(value):
            # str(huge int) itself raises past Python's digit limit.
            if isinstance(value, int) and not isinstance(value, bool) \
                    and value.bit_length() > 1024:
                return ("huge_int", value > 0, value.bit_length())
            return str(value)

        values = {}
        for field in ("pain_fit", "pain_match_status"):
            seen = {_seen_key(src[field]) for src in (candidate, snapshot)
                    if src.get(field) is not None}
            if len(seen) > 1:
                detail[field] = sorted(str(k) for k in seen)
                return True, f"pain_data_inconsistent:{field}", detail
            values[field] = candidate.get(field, snapshot.get(field))
            detail[field] = values[field]
        pain_fit, status = values["pain_fit"], values["pain_match_status"]
        if pain_fit is None or status is None:
            return True, "pain_data_missing:UNKNOWN_blocked", detail
        if isinstance(pain_fit, bool) or not isinstance(
                pain_fit, (int, float)):
            return True, "pain_fit_invalid:UNKNOWN_blocked", detail
        try:
            fit = float(pain_fit)
        except OverflowError:
            # Huge int (e.g. 10**10000): invalid, BLOCKED, no crash.
            detail["pain_fit"] = "overflow"
            return True, "pain_fit_invalid:UNKNOWN_blocked", detail
        if not math.isfinite(fit) or not 0 <= fit <= 100:
            return True, "pain_fit_invalid:UNKNOWN_blocked", detail
        expected = "MATCH" if fit >= 70 else "MISMATCH"
        if status != expected:
            return True, "pain_status_inconsistent_with_fit", detail
        if fit < 70 or status != "MATCH":
            return True, "pain_mismatch_below_threshold:BLOCKED", detail
        return False, "", detail

    @staticmethod
    def _auto_run(system, entity_type, entity_id, snapshot) -> bool:
        """Unified auto_run for Series/Episode/Product."""
        if entity_type == EntityType.SERIES:
            system.continue_after_series_approval(entity_id)
            return True
        if snapshot.get("workflow_status") in ("queued", "failed"):
            system.run_workflow(entity_type, entity_id)
            return True
        return False

    def _record_evaluation(self, policy, entity_type, entity_id, snapshot,
                           evaluation, action, decision_log_id, reason,
                           evidence_ids=None):
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO policy_evaluations (evaluation_id, policy_id,
                   policy_version, policy_hash, entity_type, entity_id,
                   input_version, input_log_ids_json, rule_results_json,
                   outcome, mode, action_taken, decision_log_id, reason,
                   created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (new_id("eval"), policy["policy_id"], policy["version"],
                 policy["policy_hash"], entity_type.value, entity_id,
                 int(snapshot.get("version") or 0),
                 json.dumps(evidence_ids or []),
                 json.dumps(evaluation["rule_results"], ensure_ascii=False),
                 evaluation["outcome"], policy["mode"], action,
                 decision_log_id, reason, now_iso()))
            conn.commit()
        finally:
            conn.close()

    def list_evaluations(self, limit: int = 50) -> list[dict]:
        conn = self._conn()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM policy_evaluations ORDER BY created_at DESC "
                "LIMIT ?", (limit,))]
        finally:
            conn.close()
