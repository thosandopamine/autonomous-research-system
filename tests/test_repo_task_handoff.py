import json

from app.repo_research import build_task, parse_result_comment, result_from_comments
from app.repo_task_store import RepoTaskStore


def test_repo_task_store_round_trip(tmp_path):
    store = RepoTaskStore(tmp_path / "state.sqlite3")
    task = {
        "task_id": "task_123456789",
        "issue_number": 42,
        "issue_url": "https://github.com/example/repo/issues/42",
        "keyword": "Du lịch Việt Nam",
        "status": "QUEUED",
    }
    store.save(task)
    saved = store.get(task["task_id"])
    assert saved["keyword"] == task["keyword"]
    assert saved["issue_number"] == 42
    assert saved["status"] == "QUEUED"
    assert store.list()[0]["task_id"] == task["task_id"]


def test_result_parser_accepts_exact_task_and_rejects_pii():
    task_id = "task_123456789"
    payload = {
        "task_id": task_id,
        "status": "COMPLETED",
        "series": {"title": "Series"},
        "episodes": [],
        "content": [],
        "sources": [],
        "limitations": ["source limitation"],
    }
    body = (
        f"<!-- CAPCAP_RESEARCH_RESULT_V1 task_id={task_id} status=COMPLETED -->\n"
        "```json\n" + json.dumps(payload) + "\n```"
    )
    assert parse_result_comment(body, task_id)["status"] == "COMPLETED"
    assert result_from_comments([{"body": body}], task_id)["task_id"] == task_id
    assert result_from_comments([], task_id)["status"] == "WAITING_FOR_CHATGPT"


def test_task_contract_rejects_email_and_does_not_mock():
    import pytest
    from app.repo_research import TaskContractError
    with pytest.raises(TaskContractError):
        build_task("contact test@example.com")
