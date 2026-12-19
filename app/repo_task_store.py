"""SQLite persistence for GitHub-backed ChatGPT research tasks."""
from __future__ import annotations
import json
import sqlite3
from pathlib import Path
from datetime import datetime, timezone

class RepoTaskStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(self.db_path) as db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS repo_research_tasks (
                    task_id TEXT PRIMARY KEY,
                    issue_number INTEGER NOT NULL,
                    issue_url TEXT NOT NULL,
                    keyword TEXT NOT NULL,
                    status TEXT NOT NULL,
                    result_json TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )
            """)

    def save(self, task: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """INSERT INTO repo_research_tasks
                (task_id,issue_number,issue_url,keyword,status,created_at,updated_at)
                VALUES (?,?,?,?,?,?,?)""",
                (task["task_id"], int(task["issue_number"]), task["issue_url"],
                 task["keyword"], task["status"], now, now))

    def get(self, task_id: str) -> dict | None:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT * FROM repo_research_tasks WHERE task_id=?",
                (task_id,)).fetchone()
        if not row:
            return None
        item = dict(row)
        item["result"] = json.loads(item.pop("result_json")) if item.get("result_json") else None
        return item

    def list(self, limit: int = 50) -> list[dict]:
        with sqlite3.connect(self.db_path) as db:
            db.row_factory = sqlite3.Row
            rows = db.execute(
                "SELECT * FROM repo_research_tasks ORDER BY created_at DESC LIMIT ?",
                (limit,)).fetchall()
        out = []
        for row in rows:
            item = dict(row)
            item["result"] = json.loads(item.pop("result_json")) if item.get("result_json") else None
            out.append(item)
        return out

    def update_result(self, task_id: str, result: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with sqlite3.connect(self.db_path) as db:
            db.execute(
                """UPDATE repo_research_tasks SET status=?, result_json=?, updated_at=?
                WHERE task_id=?""",
                (result.get("status", "INVALID_RESPONSE"),
                 json.dumps(result, ensure_ascii=False), now, task_id))
