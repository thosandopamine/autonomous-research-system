"""Automation Policy Engine — Káo's filters, shadow mode by default.

Rules evaluate PASS / FAIL / UNKNOWN; UNKNOWN is never PASS. A policy is
disabled + shadow until Káo grants live authorization per entity/action.
Auto-approve and auto-run are separate grants. Kill switches fail closed.
Every evaluation is recorded; a live PASS with authorization creates an
automation DECISION (actor_type=automation) via ApprovalService.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from .models import EntityType, canonical_hash, new_id, now_iso

RULE_FIELDS = {
    "min_editorial_score": ("editorial_score", "min"),
    "min_commercial_score": ("commercial_score", "min"),
    "min_score": ("score", "min"),
    "min_evidence_count": ("evidence_count", "min"),
    "required_data_quality": ("data_quality", "eq"),
    "allowed_categories": ("category", "in"),
}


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

    def authorize(self, policy_id: str, approved_by: str = "user",
                  mode: str = "live") -> dict:
        """Káo grants live authorization; shadow is the safe default."""
        if mode not in ("shadow", "live"):
            raise ValueError("mode must be shadow or live")
        authorization_id = new_id("auth")
        conn = self._conn()
        try:
            cur = conn.execute(
                """UPDATE automation_policies SET enabled=1, mode=?,
                   authorization_id=?, approved_by=?, approved_at=?,
                   authorized_scope=entity_type, updated_at=?
                   WHERE policy_id=?""",
                (mode, authorization_id, approved_by, now_iso(), now_iso(),
                 policy_id))
            conn.commit()
            if cur.rowcount == 0:
                raise KeyError(f"policy {policy_id} not found")
        finally:
            conn.close()
        return self.get_policy(policy_id)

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
        """Evaluate enabled policies for one entity; act only when live,
        authorized, PASS, and the specific grant (approve/run) is set."""
        snapshot = system.store.get_snapshot(entity_type, entity_id)
        if not snapshot:
            raise KeyError(f"{entity_type.value} {entity_id} not found")
        outcomes = []
        for policy in self.list_policies(entity_type.value):
            evaluation = self.evaluate(policy, snapshot)
            action, decision_log_id, reason = "none", "", ""
            blocked = (
                not policy["enabled"] or policy["mode"] != "live"
                or not policy["authorization_id"]
                or self.kill_switch_on(entity_type.value)
                or snapshot.get("approval_status") != "pending"
                or snapshot.get("data_quality") == "insufficient_data")
            if evaluation["outcome"] == "PASS" and not blocked:
                if policy["auto_approve"]:
                    decided = system.approvals.decide_automation(
                        entity_type, entity_id, "approved",
                        policy_id=policy["policy_id"],
                        policy_version=policy["version"],
                        policy_hash=policy["policy_hash"],
                        authorization_id=policy["authorization_id"],
                        rule_results=evaluation["rule_results"],
                        evidence_log_ids=[snapshot.get("last_applied_log_id", "")],
                        reason="automation filter PASS")
                    action = "auto_approved"
                    decision_log_id = decided.get("latest_decision_log_id", "")
                    snapshot = decided
                if policy["auto_run"] and \
                        snapshot.get("approval_status") == "approved" and \
                        entity_type == EntityType.SERIES:
                    system.continue_after_series_approval(entity_id)
                    action = (action + "+auto_run").strip("+")
            elif evaluation["outcome"] == "PASS" and blocked:
                reason = "shadow/disabled/unauthorized/kill-switch: manual review"
            self._record_evaluation(policy, entity_type, entity_id, snapshot,
                                    evaluation, action, decision_log_id, reason)
            outcomes.append({"policy_id": policy["policy_id"],
                             "outcome": evaluation["outcome"],
                             "rule_results": evaluation["rule_results"],
                             "action": action, "reason": reason,
                             "mode": policy["mode"]})
        return {"entity_type": entity_type.value, "entity_id": entity_id,
                "evaluations": outcomes,
                "snapshot": system.store.get_snapshot(entity_type, entity_id)}

    def _record_evaluation(self, policy, entity_type, entity_id, snapshot,
                           evaluation, action, decision_log_id, reason):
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
                 json.dumps([snapshot.get("last_applied_log_id", "")]),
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
