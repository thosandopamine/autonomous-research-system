"""FastAPI server-rendered UI (Phase 2: real Sheets test sheet, mock research).

Claude = Research Agent (mock), Mu = Orchestrator/Data Operator, user approves.

Four areas: Overview, Research Results, Approval Center, System Monitor.
Research data is still MOCK (Mock Claude, data_origin=mock). Storage is the
Fake Sheets Adapter by default, or a real Google Sheets TEST spreadsheet when
ARS_STORAGE=google_sheets and ARS_SPREADSHEET_ID are set (Master writes are
refused unless ARS_ALLOW_MASTER=1 is set explicitly). No real AI API.
"""
from __future__ import annotations

import html
import os
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .engine import ResearchSystem, WorkflowBlocked
from .models import EntityType
from .modules import PermissionDenied

DATA_DIR = Path(os.environ.get(
    "ARS_DATA_DIR", Path(__file__).resolve().parent.parent / "runtime"))
if os.environ.get("ARS_STORAGE") == "google_sheets":
    system = ResearchSystem.from_google_sheets(
        os.environ["ARS_SPREADSHEET_ID"], DATA_DIR,
        allow_master=os.environ.get("ARS_ALLOW_MASTER") == "1")
    STORAGE_LABEL = "Google Sheets thật (spreadsheet test), research vẫn MOCK"
else:
    system = ResearchSystem.from_data_dir(DATA_DIR)
    STORAGE_LABEL = "Fake Sheets Adapter, research MOCK"
app = FastAPI(title="Autonomous Research System v1.0 (Phase 2)")

NAV = f"""<nav>
<a href="/">Overview</a> | <a href="/results">Research Results</a> |
<a href="/approvals">Approval Center</a> | <a href="/monitor">System Monitor</a>
</nav><p><b>Phase 2:</b> {{STORAGE_LABEL}}; Mock Claude (Research Agent),
Mu (Orchestrator). Điểm số mock chỉ là bằng chứng điều phối, không phải
chất lượng research.</p><hr>"""


def page(body: str) -> HTMLResponse:
    return HTMLResponse(
        f"<!doctype html><html lang='vi'><meta charset='utf-8'>"
        f"<title>Autonomous Research System</title><body>{NAV}{body}</body></html>")


def esc(value) -> str:
    return html.escape(str(value if value is not None else ""))


def entity_table(entity_type: EntityType) -> str:
    rows = system.store.list_snapshots(entity_type)
    if entity_type == EntityType.EPISODE:
        rows = system.rank_episodes(rows)  # editorial_score only, never commercial
    if not rows:
        return "<p>(chưa có dữ liệu)</p>"
    out = ["<table border='1' cellspacing='0' cellpadding='4'><tr>"
           "<th>ID</th><th>Tiêu đề</th><th>Research</th><th>Workflow</th>"
           "<th>Approval</th><th>Score</th><th>Version</th><th>Thao tác</th></tr>"]
    for r in rows:
        out.append(
            f"<tr><td>{esc(r['id'])}</td><td>{esc(r.get('title'))}</td>"
            f"<td>{esc(r.get('research_status'))}</td>"
            f"<td>{esc(r.get('workflow_status'))}</td>"
            f"<td>{esc(r.get('approval_status'))}</td>"
            f"<td>{esc(r.get('score', ''))}</td><td>{esc(r.get('version'))}</td>"
            f"<td><form method='post' action='/run/{entity_type.value}/{esc(r['id'])}'>"
            f"<button>Chạy workflow</button></form></td></tr>")
    out.append("</table>")
    return "".join(out)


@app.get("/", response_class=HTMLResponse)
def overview():
    counts = {t.value: len(system.store.list_snapshots(t)) for t in EntityType}
    logs = system.store.list_logs()
    waiting = sum(
        1 for t in EntityType for r in system.store.list_snapshots(t)
        if r.get("workflow_status") == "waiting_approval")
    body = f"""<h1>Overview</h1>
    <p>Series: {counts['series']} · Episode: {counts['episode']} ·
    Product: {counts['product']} · RESEARCH_LOG: {len(logs)} bản ghi ·
    Đang chờ duyệt: {waiting}</p>
    <h2>Bắt đầu bằng một từ khóa / chủ đề</h2>
    <p>Chỉ cần nhập từ khóa: hệ thống tự phát triển Series và chạy research
    tới điểm chờ duyệt. Sau khi bạn duyệt Series, hệ thống tự tạo Episode và
    Product ứng viên, liên kết và chạy workflow của chúng tới điểm chờ duyệt.
    Không có gì được tự duyệt.</p>
    <form method="post" action="/keyword">
      <input name="keyword" placeholder="Từ khóa / chủ đề, ví dụ: Tết cổ truyền" required>
      <button>Bắt đầu research</button></form>"""
    return page(body)


@app.get("/results", response_class=HTMLResponse)
def results():
    body = "<h1>Research Results</h1>"
    for t, label in [(EntityType.SERIES, "Series"), (EntityType.EPISODE, "Episodes"),
                     (EntityType.PRODUCT, "Products")]:
        body += f"<h2>{label}</h2>" + entity_table(t)
    body += ("<h2>Chi tiết Episode: Editorial vs Commercial</h2>"
             "<p>Xếp hạng Episode chỉ theo editorial_score; "
             "commercial_score không ảnh hưởng thứ hạng biên tập.</p>")
    for r in system.rank_episodes():
        body += (f"<p><b>{esc(r.get('title'))}</b><br>"
                 f"Editorial: score {esc(r.get('editorial_score', ''))} — "
                 f"{esc(r.get('editorial_summary', ''))} "
                 f"({esc(r.get('editorial_angle', ''))})<br>"
                 f"Commercial: score {esc(r.get('commercial_score', ''))} — "
                 f"{esc(r.get('commercial_summary', ''))} · vị trí: "
                 f"{esc(r.get('integration_position', ''))} · cách tích hợp: "
                 f"{esc(r.get('integration_method', ''))} · affiliate: "
                 f"{esc(r.get('affiliate_opportunity', ''))}</p>")
    logs = system.store.list_logs()[-30:]
    body += "<h2>RESEARCH_LOG (30 bản ghi gần nhất)</h2><table border='1' cellspacing='0' cellpadding='4'>"
    body += "<tr><th>Layer</th><th>Entity</th><th>Type</th><th>Module</th><th>Thời gian</th></tr>"
    for log in logs:
        body += (f"<tr><td>{esc(log['data_layer'])}</td>"
                 f"<td>{esc(log['entity_type'])}/{esc(log['entity_id'])}</td>"
                 f"<td>{esc(log['record_type'])}</td><td>{esc(log['module'])}</td>"
                 f"<td>{esc(log['created_at'])}</td></tr>")
    body += "</table>"
    return page(body)


@app.get("/approvals", response_class=HTMLResponse)
def approvals():
    body = ("<h1>Approval Center</h1><p>Chỉ người dùng mới duyệt được. "
            "Mỗi quyết định tạo một bản ghi DECISION trong RESEARCH_LOG — "
            "nguồn dữ liệu chuẩn cho trạng thái duyệt.</p>")
    for t, label in [(EntityType.SERIES, "Series"), (EntityType.EPISODE, "Nội dung Episode"),
                     (EntityType.PRODUCT, "Product")]:
        body += f"<h2>{label}</h2>"
        for r in system.store.list_snapshots(t):
            extra = ""
            if t == EntityType.EPISODE:
                extra = (f"<br>Editorial score: {esc(r.get('editorial_score', ''))} — "
                         f"{esc(r.get('editorial_summary', ''))}"
                         f"<br>Commercial score: {esc(r.get('commercial_score', ''))} — "
                         f"{esc(r.get('commercial_summary', ''))}")
            body += f"""<p><b>{esc(r.get('title'))}</b> ({esc(r['id'])}) —
            approval: {esc(r.get('approval_status'))},
            workflow: {esc(r.get('workflow_status'))}{extra}
            <form method="post" action="/decide/{t.value}/{esc(r['id'])}">
              <select name="decision">
                <option value="approved">Duyệt</option>
                <option value="rejected">Từ chối</option>
                <option value="revision_requested">Yêu cầu chỉnh sửa</option>
              </select>
              <input name="note" placeholder="Ghi chú">
              <button>Gửi quyết định</button></form></p>"""
    return page(body)


@app.get("/monitor", response_class=HTMLResponse)
def monitor():
    body = "<h1>System Monitor</h1><h2>Workflow runs</h2><ul>"
    for run in system.ops.list_runs(20):
        body += (f"<li>{esc(run['workflow'])} · {esc(run['entity_id'])} · "
                 f"{esc(run['status'])} {esc(run['error'])}</li>")
    body += "</ul><h2>Module executions</h2><ul>"
    for ex in system.ops.list_executions(30):
        body += (f"<li>{esc(ex['module'])} v{esc(ex['module_version'])} · "
                 f"{esc(ex['status'])} · attempt {esc(ex['attempt'])} {esc(ex['error'])}</li>")
    body += "</ul><h2>Checkpoints</h2><ul>"
    for ck in system.ops.list_checkpoints(30):
        body += f"<li>{esc(ck['stage'])} · {esc(ck['entity_id'])} · {esc(ck['dedupe_key'])}</li>"
    body += "</ul>"
    return page(body)


@app.post("/keyword")
def start_keyword(keyword: str = Form(...)):
    """Keyword-only intake: the only entity-creation entry point in the UI."""
    try:
        system.start_from_keyword(keyword)
    except ValueError as exc:
        return page(f"<h1>Không bắt đầu được</h1><p>{esc(exc)}</p>")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/run/{entity_type}/{entity_id}")
def run(entity_type: str, entity_id: str):
    try:
        system.run_workflow(EntityType(entity_type), entity_id)
    except (WorkflowBlocked, KeyError) as exc:
        return page(f"<h1>Không chạy được</h1><p>{esc(exc)}</p>")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/decide/{entity_type}/{entity_id}")
def decide(entity_type: str, entity_id: str,
           decision: str = Form(...), note: str = Form("")):
    # UI action by the signed-in user: actor is always "user" here.
    # AI modules have no route to this service.
    try:
        system.decide("user", EntityType(entity_type), entity_id, decision, note)
    except (PermissionDenied, KeyError, ValueError) as exc:
        return page(f"<h1>Quyết định không hợp lệ</h1><p>{esc(exc)}</p>")
    if entity_type == EntityType.SERIES.value and decision == "approved":
        # User approved the Series: auto-develop Episode/Product candidates.
        # The DECISION is already committed; a development error must not
        # be reported as a failed decision.
        try:
            system.continue_after_series_approval(entity_id)
        except Exception as exc:
            return page("<h1>Đã ghi quyết định duyệt Series</h1>"
                        f"<p>Nhưng phát triển Episode/Product ứng viên lỗi: {esc(exc)}</p>")
    return RedirectResponse("/approvals", status_code=303)
