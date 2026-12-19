"""GitHub/Agents integration — repo pre-integrated, app runs by itself.

The public repo URL is baked in: anyone opening the app sees the repo,
recent commits, issues, PRs and comments without logging in (public
read). Writing (creating issues for Nong/Claude) needs a one-time
GitHub login/token, referenced via secure storage (env:/vault:) —
never stored plaintext. The app pins the last Nong-approved commit;
newer code is shown but never auto-run before review.
"""
from __future__ import annotations

import json
import os
import re
import sqlite3
import urllib.error
import urllib.request
from pathlib import Path

from .repo_research import build_task, render_task_body, result_from_comments, TaskContractError

REPO_OWNER = "thosandopamine"
REPO_NAME = "autonomous-research-system"
REPO_URL = f"https://github.com/{REPO_OWNER}/{REPO_NAME}"
API_BASE = f"https://api.github.com/repos/{REPO_OWNER}/{REPO_NAME}"
# Last commit reviewed/approved in the Cạp Cạp <-> Nong loop. Updated
# only after review; the app never auto-runs unpinned code.
PINNED_COMMIT = "37c1b76c53ec94aeac34a411b1fcacc18b526be2"
_SECRET_REF_RE = re.compile(r"^(env|vault):[A-Za-z0-9_.\-]{2,64}$")


class GitHubError(Exception):
    pass


def _default_fetch(url: str, token: str = "", method: str = "GET",
                   payload: dict | None = None) -> object:
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Accept": "application/vnd.github+json",
        "User-Agent": "autonomous-research-system",
        **({"Authorization": f"Bearer {token}"} if token else {}),
        **({"Content-Type": "application/json"} if data else {}),
    })
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        raise GitHubError(f"GitHub request failed: {exc}") from exc


class GitHubIntegration:
    def __init__(self, db_path: str | Path, fetch=None):
        self.db_path = Path(db_path)
        self._fetch = fetch or _default_fetch

    # -- write-auth config (secret reference only) -------------------------
    def _setting(self, key: str) -> str:
        conn = sqlite3.connect(self.db_path)
        try:
            row = conn.execute(
                "SELECT value FROM automation_settings WHERE key=?",
                (key,)).fetchone()
            return row[0] if row else ""
        finally:
            conn.close()

    def configure_write_auth(self, secret_ref: str,
                             account_label: str = "") -> dict:
        secret_ref = (secret_ref or "").strip()
        if secret_ref and not _SECRET_REF_RE.match(secret_ref):
            raise GitHubError(
                "GitHub token must be a secure-storage reference like "
                "env:GITHUB_TOKEN or vault:github; never paste the token")
        conn = sqlite3.connect(self.db_path)
        try:
            for key, value in (("github_secret_ref", secret_ref),
                               ("github_account_label",
                                (account_label or "").strip()[:80])):
                conn.execute(
                    "INSERT INTO automation_settings VALUES (?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                    (key, value))
            conn.commit()
        finally:
            conn.close()
        return self.status()

    def _token(self) -> str:
        ref = self._setting("github_secret_ref")
        if ref.startswith("env:"):
            return os.environ.get(ref[4:], "")
        return ""  # vault resolution happens at runtime, not stored here

    def status(self) -> dict:
        return {
            "repo_url": REPO_URL,
            "repo": f"{REPO_OWNER}/{REPO_NAME}",
            "visibility": "public",
            "pinned_commit": PINNED_COMMIT,
            "read_access": "public_no_login",
            "write_configured": bool(self._setting("github_secret_ref")),
            "write_credential_present": bool(self._token()),
            "account_label": self._setting("github_account_label"),
        }

    # -- public read (no login) ---------------------------------------------
    def overview(self, limit: int = 5) -> dict:
        """Repo + commits + issues + PRs + recent comments. Offline or
        API failure degrades gracefully to the pinned state."""
        result = {**self.status(), "online": False, "error": "",
                  "commits": [], "issues": [], "pull_requests": [],
                  "comments": [], "latest_commit": ""}
        try:
            repo = self._fetch(API_BASE)
            commits = self._fetch(f"{API_BASE}/commits?per_page={limit}")
            issues = self._fetch(
                f"{API_BASE}/issues?state=all&per_page={limit}")
            pulls = self._fetch(f"{API_BASE}/pulls?state=all&per_page={limit}")
            comments = self._fetch(
                f"{API_BASE}/issues/comments?per_page={limit}")
        except GitHubError as exc:
            result["error"] = str(exc)
            return result
        result["online"] = True
        result["description"] = (repo or {}).get("description") or ""
        result["commits"] = [{
            "sha": c.get("sha", "")[:12],
            "message": (c.get("commit", {}).get("message", "")
                        .splitlines() or [""])[0],
            "author": c.get("commit", {}).get("author", {}).get("name", ""),
            "date": c.get("commit", {}).get("author", {}).get("date", ""),
            "url": c.get("html_url", ""),
            "pinned": c.get("sha", "") == PINNED_COMMIT,
        } for c in commits or []]
        if result["commits"]:
            result["latest_commit"] = (commits[0].get("sha", "")
                                       if commits else "")
        result["pinned_is_latest"] = \
            result["latest_commit"] == PINNED_COMMIT
        result["issues"] = [{
            "number": i.get("number"), "title": i.get("title", ""),
            "state": i.get("state", ""), "url": i.get("html_url", ""),
            "author": i.get("user", {}).get("login", ""),
        } for i in issues or [] if "pull_request" not in i]
        result["pull_requests"] = [{
            "number": p.get("number"), "title": p.get("title", ""),
            "state": p.get("state", ""), "url": p.get("html_url", ""),
            "author": p.get("user", {}).get("login", ""),
        } for p in pulls or []]
        result["comments"] = [{
            "author": c.get("user", {}).get("login", ""),
            "body": (c.get("body", "") or "")[:280],
            "url": c.get("html_url", ""),
            "created_at": c.get("created_at", ""),
        } for c in comments or []]
        return result

    # -- write (one-time login/token required) -------------------------------
    def create_issue(self, title: str, body: str) -> dict:
        token = self._token()
        if not token:
            raise GitHubError(
                "GitHub write needs a one-time login: configure a token "
                "reference (env:GITHUB_TOKEN / vault:github) first; "
                "public read works without login")
        created = self._fetch(f"{API_BASE}/issues", token=token,
                              method="POST",
                              payload={"title": title, "body": body})
        return {"number": created.get("number"),
                "url": created.get("html_url", ""),
                "title": created.get("title", title)}


    # -- anonymous Research Agent task queue -------------------------------
    def create_research_task(self, keyword: str) -> dict:
        """Publish a PII-screened task to GitHub. No model is invoked here."""
        try:
            task = build_task(keyword)
        except TaskContractError as exc:
            raise GitHubError(str(exc)) from exc
        token = self._token()
        if not token:
            raise GitHubError("MODEL_UNAVAILABLE: GitHub task dispatch is not configured")
        created = self._fetch(
            f"{API_BASE}/issues", token=token, method="POST",
            payload={
                "title": f"[CAPCAP RESEARCH] {task['keyword'][:120]}",
                "body": render_task_body(task),
                "labels": ["research-task", "chatgpt-agent"],
            })
        return {
            "task_id": task["task_id"],
            "issue_number": created.get("number"),
            "issue_url": created.get("html_url", ""),
            "keyword": task["keyword"],
            "status": "QUEUED",
        }

    def fetch_research_result(self, issue_number: int, task_id: str) -> dict:
        """Read comments and accept only a result with the exact task ID."""
        if not isinstance(issue_number, int) or issue_number < 1:
            raise GitHubError("invalid_issue_number")
        comments = self._fetch(f"{API_BASE}/issues/{issue_number}/comments")
        if not isinstance(comments, list):
            raise GitHubError("invalid_comments_response")
        return result_from_comments(comments, task_id)
