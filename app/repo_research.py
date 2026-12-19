"""Anonymous GitHub issue task contract for the CapCap Research Agent bridge."""
from __future__ import annotations
import json, re, secrets
from datetime import datetime, timezone
from typing import Any

TASK_SCHEMA_VERSION = "1.0"
TASK_MARKER = "<!-- CAPCAP_RESEARCH_TASK_V1 -->"
RESULT_MARKER_PREFIX = "<!-- CAPCAP_RESEARCH_RESULT_V1 "
REQUIRED_SERIES_FIELDS = ("series_title", "series_premise", "story_world", "characters", "relationships", "central_conflict", "values_and_learning", "emotional_core", "series_arc", "cultural_claims")
REQUIRED_EPISODE_FIELDS = ("episode_no", "title", "premise", "character_goal", "conflict", "development", "turning_point", "emotional_payoff", "learning_value", "series_connection", "cultural_claims", "product_integration")
REQUIRED_CONTENT_FIELDS = ("episode_no", "hook", "outline", "full_script", "caption", "hashtags", "cta", "product_integration")
_PRIVATE_PATTERNS = (
    re.compile(r"(?i)\\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\\.[A-Z]{2,}\\b"),
    re.compile(r"(?i)\\b(?:bearer\\s+)[A-Za-z0-9._~+/=-]{12,}"),
    re.compile(r"(?i)\\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9_-]{16,})\\b"),
    re.compile(r"(?i)-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"(?<!\\d)(?:\\+?84|0)(?:\\d[ .-]?){8,10}(?!\\d)"),
)

class TaskContractError(ValueError):
    pass

def contains_personal_data(value: Any) -> bool:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return any(pattern.search(text) for pattern in _PRIVATE_PATTERNS)

def build_task(keyword: str, task_id: str | None = None) -> dict:
    clean = " ".join((keyword or "").strip().split())
    if not clean: raise TaskContractError("keyword_required")
    if len(clean) > 180: raise TaskContractError("keyword_too_long")
    if contains_personal_data(clean): raise TaskContractError("personal_data_rejected")
    return {
        "schema_version": TASK_SCHEMA_VERSION, "task_id": task_id or secrets.token_urlsafe(18),
        "task_type": "SERIES_EPISODES_CONTENT", "status": "QUEUED", "keyword": clean,
        "language": "vi",
        "objective": "Research and create an original, reusable series concept, episode plan, and episode content package. Do not invent cultural facts or sources. Product integration is optional.",
        "required_output": {"series": list(REQUIRED_SERIES_FIELDS), "episodes": list(REQUIRED_EPISODE_FIELDS), "content": list(REQUIRED_CONTENT_FIELDS)},
        "constraints": {"no_personal_data": True, "no_mock_or_fallback": True, "no_fabricated_facts_or_sources": True, "separate_verified_facts_from_creative_proposals": True, "product_integration": "optional; NONE is valid", "final_approval": "human_owner_only"},
        "created_at": datetime.now(timezone.utc).isoformat(),
    }

def render_task_body(task: dict) -> str:
    fence = chr(96) * 3
    return (TASK_MARKER + "\\n## Anonymous CapCap research task\\n\\n"
        "Process this task as the Research Agent. Return a complete result using the exact JSON contract below in a GitHub issue comment. Do not use mock content or claim completion if required evidence is missing.\\n\\n"
        "### Task payload\\n" + fence + "json\\n" + json.dumps(task, ensure_ascii=False, indent=2) + "\\n" + fence + "\\n\\n"
        "### Result comment contract\\nBegin the comment with "
        + RESULT_MARKER_PREFIX + "task_id=" + task["task_id"] + " status=COMPLETED --> "
        "then provide one JSON code block with keys task_id, status, series, episodes, content, sources, limitations. If unable to complete, use status MODEL_UNAVAILABLE or INCOMPLETE and explain the limitation without fabricating output. Do not include user identity, account details, credentials, or conversation history.")

def parse_result_comment(body: str, expected_task_id: str) -> dict | None:
    if not isinstance(body, str): return None
    marker_re = re.compile(r"<!--\\s*CAPCAP_RESEARCH_RESULT_V1\\s+task_id=([A-Za-z0-9_-]{8,80})\\s+status=(COMPLETED|INCOMPLETE|MODEL_UNAVAILABLE|FAILED)\\s*-->")
    marker = marker_re.search(body)
    if not marker or marker.group(1) != expected_task_id: return None
    fence = chr(96) * 3
    code = re.search(re.escape(fence) + r"json\\s*(\\{.*?\\})\\s*" + re.escape(fence), body, re.S)
    if not code: return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "missing_json_result"}
    try: payload = json.loads(code.group(1))
    except (TypeError, json.JSONDecodeError): return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "invalid_json"}
    if not isinstance(payload, dict) or payload.get("task_id") != expected_task_id:
        return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "task_id_mismatch"}
    if payload.get("status") != marker.group(2):
        return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "status_marker_mismatch"}
    if contains_personal_data(payload):
        return {"task_id": expected_task_id, "status": "REJECTED", "error": "personal_data_detected"}
    if marker.group(2) == "COMPLETED":
        for key in ("series", "episodes", "content", "sources", "limitations"):
            if key not in payload: return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "missing_" + key}
        if not isinstance(payload["series"], dict) or not isinstance(payload["episodes"], list) or not isinstance(payload["content"], list) or not isinstance(payload["sources"], list):
            return {"task_id": expected_task_id, "status": "INVALID_RESPONSE", "error": "invalid_result_shape"}
    return payload

def result_from_comments(comments: list[dict], task_id: str) -> dict:
    for comment in reversed(comments or []):
        result = parse_result_comment(comment.get("body", ""), task_id)
        if result is not None: return result
    return {"task_id": task_id, "status": "WAITING_FOR_CHATGPT"}
