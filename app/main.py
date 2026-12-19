"""FastAPI UI — pastel duck style, sheet-like presentation.

SQLite is the sole business-data source (Architecture Freeze); Sheets is
an export format only. Research is still MOCK until Phase 3 real sources /
Phase 4 real Claude. Sharing = taking the app itself.
"""
from __future__ import annotations

import html
import os
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .auth import AuthError, OwnerAuth
from .automation import PolicyEngine
from .connections import ConnectionCenter, ConnectionError_
from .backup import BackupError, BackupService
from .engine import ResearchSystem, WorkflowBlocked
from .export_service import ExportService
from .models import EntityType
from .modules import PermissionDenied

DATA_DIR = Path(os.environ.get(
    "ARS_DATA_DIR", Path(__file__).resolve().parent.parent / "runtime"))
system = ResearchSystem.from_data_dir(DATA_DIR)
DB_PATH = DATA_DIR / "app.sqlite3"
policies = PolicyEngine(DB_PATH)
exports = ExportService(DB_PATH)
backups = BackupService(DB_PATH, DATA_DIR / "backups")
owner_auth = OwnerAuth(DB_PATH)
connections = ConnectionCenter(DB_PATH)
connections.seed_sources()
app = FastAPI(title="Autonomous Research System (SQLite)")

CSS = """
body{font-family:system-ui,sans-serif;background:#fff8f0;color:#3e3048;margin:0}
.layout{display:flex;min-height:100vh}
aside{width:250px;background:#fff;border-radius:0 32px 32px 0;padding:28px 18px;box-sizing:border-box}
.duck{font-size:64px;text-align:center}.brand{text-align:center;font-weight:800;font-size:24px}
.sub{text-align:center;color:#8c7d9b;font-size:13px;margin-bottom:22px}
nav a{display:block;padding:12px 16px;border-radius:18px;color:#3e3048;text-decoration:none;margin:4px 0}
nav a:hover,nav a.active{background:#ffe4ec}nav a.active{font-weight:700}
main{flex:1;padding:36px 44px;box-sizing:border-box;max-width:1250px}
h1{margin:0 0 6px}.muted{color:#8c7d9b}
.card{background:#fff;border-radius:24px;padding:22px;margin:16px 0;box-shadow:0 4px 18px #f3e2ee}
.cards{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:16px}
.big{font-size:40px;font-weight:800}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:18px;overflow:hidden}
th{background:#fff0f6;color:#8c7d9b;text-align:left;padding:12px}
td{padding:12px;border-top:2px solid #f8ecf3}
.badge{border-radius:999px;padding:4px 12px;font-weight:700;text-decoration:none;color:#3e3048}
.approved{background:#c9f2dd}.pending{background:#fff0c8}
.rejected{background:#ffd3dd}.revision_requested{background:#e6defc}
button{background:#ff8fab;color:#fff;border:0;border-radius:16px;padding:10px 18px;font-weight:700;cursor:pointer}
button.soft{background:#ffe4ec;color:#3e3048}
input,select{border:2px solid #f3d9e8;border-radius:14px;padding:10px;margin:4px}
a.btn{display:inline-block;background:#8cc8ff;color:#fff;border-radius:16px;padding:10px 18px;font-weight:700;text-decoration:none;margin:4px}
"""
NAV = [("/", "Tổng quan"), ("/series", "Series"), ("/episodes", "Episodes"),
       ("/products", "Products"), ("/approvals", "Approval Center"),
       ("/automation", "Automation"), ("/connections", "Connection Center"),
       ("/sources", "Source Registry"), ("/export", "Export Center"),
       ("/monitor", "System Monitor / Backup")]


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def csrf_field(request):
    token = request.cookies.get("ars_csrf", "")
    return f"<input type='hidden' name='csrf_token' value='{esc(token)}'>"


def require_owner(request, csrf_token=""):
    """Authenticated owner username or an HTML login response."""
    try:
        return owner_auth.authenticate(
            request.cookies.get("ars_session"), csrf_token,
            require_csrf=True), None
    except AuthError as exc:
        body = (f"<div class='card'>{esc(exc)}. "
                "<a href='/login'>Đăng nhập chủ app</a></div>")
        return None, page("Cần đăng nhập", body, "/automation")


def page(title, body, active="/"):
    nav = "".join(
        f"<a href='{h}' class='{'active' if h == active else ''}'>{label}</a>"
        for h, label in NAV)
    return HTMLResponse(
        f"<!doctype html><html lang='vi'><meta charset='utf-8'>"
        f"<title>{esc(title)} · Cạp Cạp Research</title><style>{CSS}</style>"
        f"<body><div class='layout'><aside><div class='duck'>🐤</div>"
        f"<div class='brand'>Cạp Cạp</div><div class='sub'>Research System<br>"
        f"SQLite • tự động • dễ thương</div><nav>{nav}</nav></aside>"
        f"<main><h1>{esc(title)}</h1>{body}</main></div></body></html>")


def badge(entity_type, row):
    status = row.get("approval_status", "pending")
    return (f"<a class='badge {esc(status)}' "
            f"href='/decisions/{entity_type.value}/{esc(row['id'])}'>"
            f"{esc(status)}</a>")


def entity_table(entity_type):
    rows = system.store.list_snapshots(entity_type)
    if entity_type == EntityType.EPISODE:
        rows = system.rank_episodes(rows)
    if not rows:
        return "<div class='card muted'>(chưa có dữ liệu)</div>"
    out = ["<table><tr><th>Tiêu đề</th><th>Research</th><th>Workflow</th>"
           "<th>Approval</th><th>Score</th><th></th></tr>"]
    for r in rows:
        extra = ""
        if entity_type == EntityType.EPISODE:
            extra = (f"<br><span class='muted'>Editorial {esc(r.get('editorial_score'))}"
                     f" · Commercial {esc(r.get('commercial_score'))}</span>")
        out.append(
            f"<tr><td><b>{esc(r.get('title'))}</b>{extra}<br>"
            f"<span class='muted'>{esc(r['id'])}</span></td>"
            f"<td>{esc(r.get('research_status'))}</td>"
            f"<td>{esc(r.get('workflow_status'))}</td>"
            f"<td>{badge(entity_type, r)}</td><td>{esc(r.get('score', ''))}</td>"
            f"<td><form method='post' action='/run/{entity_type.value}/{esc(r['id'])}'>"
            "<button class='soft'>Chạy workflow</button></form></td></tr>")
    out.append("</table>")
    return "".join(out)


@app.get("/login", response_class=HTMLResponse)
def login_page():
    if not owner_auth.is_setup():
        body = """<div class='card'><h3>Thiết lập chủ app (một lần)</h3>
        <form method='post' action='/setup-owner'>
        <input name='username' placeholder='Tên đăng nhập' required>
        <input name='password' type='password' placeholder='Mật khẩu (≥8 ký tự)' required>
        <button>Tạo tài khoản chủ app</button></form></div>"""
    else:
        body = """<div class='card'><h3>Đăng nhập chủ app</h3>
        <form method='post' action='/login'>
        <input name='username' placeholder='Tên đăng nhập' required>
        <input name='password' type='password' placeholder='Mật khẩu' required>
        <button>Đăng nhập</button></form></div>"""
    return page("Đăng nhập", body, "/login")


@app.post("/setup-owner")
def setup_owner(username: str = Form(...), password: str = Form(...)):
    try:
        owner_auth.setup_owner(username, password)
    except AuthError as exc:
        return page("Không thiết lập được", f"<div class='card'>{esc(exc)}</div>",
                    "/login")
    return RedirectResponse("/login", status_code=303)


@app.post("/login")
def login(username: str = Form(...), password: str = Form(...)):
    try:
        session = owner_auth.login(username, password)
    except AuthError as exc:
        return page("Đăng nhập thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/login")
    resp = RedirectResponse("/automation", status_code=303)
    resp.set_cookie("ars_session", session["session_token"],
                    httponly=True, samesite="lax")
    resp.set_cookie("ars_csrf", session["csrf_token"], samesite="lax")
    return resp


@app.post("/logout")
def logout(request: Request):
    owner_auth.logout(request.cookies.get("ars_session"))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("ars_session"); resp.delete_cookie("ars_csrf")
    return resp


@app.get("/", response_class=HTMLResponse)
def overview():
    counts = {t.value: len(system.store.list_snapshots(t)) for t in EntityType}
    waiting = sum(1 for t in EntityType for r in system.store.list_snapshots(t)
                  if r.get("approval_status") == "pending"
                  and r.get("workflow_status") == "waiting_approval")
    cards = "".join(
        f"<div class='card'><div class='muted'>{label}</div>"
        f"<div class='big'>{value}</div></div>"
        for label, value in [("Series", counts["series"]),
                             ("Episodes", counts["episode"]),
                             ("Products", counts["product"]),
                             ("Chờ Káo duyệt", waiting)])
    body = f"""<p class='muted'>Nhập keyword, Cạp Cạp lo phần còn lại.
    Research hiện là MOCK; nguồn thật Phase 3, Claude thật Phase 4.</p>
    <div class='card'><form method='post' action='/keyword'>
    <input name='keyword' size='48' placeholder='Nhập keyword… ví dụ: Tết cổ truyền' required>
    <button>Bắt đầu nghiên cứu</button></form></div>
    <div class='cards'>{cards}</div>
    <div class='card'><b>Luồng dễ hiểu</b><p class='muted'>Keyword → Claude
    nghiên cứu → Mu kiểm chứng, chuẩn hóa → bộ lọc tự động hoặc Káo duyệt.</p></div>"""
    return page("Tổng quan", body, "/")


@app.get("/series", response_class=HTMLResponse)
def series_page():
    return page("Series", "<p class='muted'>Mỗi Series là một mạch nghiên cứu lớn.</p>"
                + entity_table(EntityType.SERIES), "/series")


@app.get("/episodes", response_class=HTMLResponse)
def episodes_page():
    body = ("<p class='muted'>Editorial và Commercial luôn tách riêng; "
            "xếp hạng chỉ theo Editorial.</p>" + entity_table(EntityType.EPISODE))
    for r in system.rank_episodes():
        body += (f"<div class='card'><b>{esc(r.get('title'))}</b>"
                 f"<p>Editorial {esc(r.get('editorial_score'))}: "
                 f"{esc(r.get('editorial_summary'))}</p>"
                 f"<p>Commercial {esc(r.get('commercial_score'))}: "
                 f"{esc(r.get('commercial_summary'))} · "
                 f"{esc(r.get('integration_position'))} · "
                 f"{esc(r.get('affiliate_opportunity'))}</p></div>")
    return page("Episodes", body, "/episodes")


@app.get("/products", response_class=HTMLResponse)
def products_page():
    return page("Products", "<p class='muted'>Sản phẩm liên kết nhiều Episode; "
                "duyệt độc lập với Episode.</p>" + entity_table(EntityType.PRODUCT),
                "/products")


@app.get("/results", response_class=HTMLResponse)
def results():
    return RedirectResponse("/series", status_code=303)


@app.get("/approvals", response_class=HTMLResponse)
def approvals(request: Request):
    body = ("<p class='muted'>Káo duyệt kết quả; automation chỉ duyệt theo "
            "bộ lọc Káo đã ủy quyền. Mỗi quyết định là một DECISION log.</p>")
    for t, label in [(EntityType.SERIES, "Series"),
                     (EntityType.EPISODE, "Nội dung Episode"),
                     (EntityType.PRODUCT, "Product")]:
        body += f"<h2>{label}</h2>"
        rows = system.store.list_snapshots(t)
        if not rows:
            body += "<div class='card muted'>(chưa có dữ liệu)</div>"
        for r in rows:
            body += f"""<div class='card'><b>{esc(r.get('title'))}</b>
            {badge(t, r)} <span class='muted'>{esc(r.get('workflow_status'))}
            · score {esc(r.get('score', ''))}</span>
            <form method='post' action='/decide/{t.value}/{esc(r['id'])}'>{csrf_field(request)}
            <select name='decision'><option value='approved'>Duyệt</option>
            <option value='revision_requested'>Yêu cầu sửa</option>
            <option value='rejected'>Từ chối</option></select>
            <input name='note' placeholder='Ghi chú'><button>Gửi quyết định</button></form>
            <form method='post' action='/automation/evaluate/{t.value}/{esc(r['id'])}'>{csrf_field(request)}
            <button class='soft'>Chạy bộ lọc tự động</button></form></div>"""
    return page("Approval Center", body, "/approvals")


@app.get("/decisions/{entity_type}/{entity_id}", response_class=HTMLResponse)
def decisions(entity_type: str, entity_id: str):
    rows = system.adapter.list_decisions(entity_type, entity_id) \
        if hasattr(system.adapter, "list_decisions") else []
    body = f"<p class='muted'>{esc(entity_type)}/{esc(entity_id)}</p>"
    if not rows:
        body += "<div class='card muted'>Chưa có DECISION nào.</div>"
    for r in rows:
        body += (f"<div class='card'><b>{esc(r['decision'])}</b> bởi "
                 f"{esc(r['actor_type'])}/{esc(r['actor_id'])} lúc "
                 f"{esc(r['decided_at'])}<br><span class='muted'>policy "
                 f"{esc(r.get('policy_id'))} v{esc(r.get('policy_version'))}"
                 f" · {esc(r.get('reason'))}</span></div>")
    return page("Decision History", body, "/approvals")


@app.get("/automation", response_class=HTMLResponse)
def automation_page(request: Request):
    body = ("<p class='muted'>Bộ lọc do Káo đặt: qua lọc thì tự duyệt/tự chạy "
            "theo ủy quyền, không qua thì chờ duyệt tay. Mặc định shadow mode.</p>")
    body += f"""<div class='card'><h3>Tạo bộ lọc</h3>
    <form method='post' action='/automation/policy'>{csrf_field(request)}
    <select name='entity_type'><option>series</option><option>episode</option>
    <option>product</option></select>
    <input name='min_score' type='number' placeholder='Điểm tối thiểu'>
    <input name='min_evidence_count' type='number' placeholder='Bằng chứng tối thiểu'>
    <label><input type='checkbox' name='auto_approve' value='1'> Tự duyệt</label>
    <label><input type='checkbox' name='auto_run' value='1'> Tự chạy tiếp</label>
    <button>Tạo policy (shadow)</button></form></div>"""
    for p in policies.list_policies():
        body += f"""<div class='card'><b>{esc(p['policy_id'])}</b>
        {esc(p['entity_type'])} · mode {esc(p['mode'])} ·
        enabled {esc(p['enabled'])} · điều kiện {esc(p['conditions'])}
        <form method='post' action='/automation/policy/{esc(p['policy_id'])}/authorize'>
        {csrf_field(request)}
        <label><input type='checkbox' name='scope_auto_approve' value='1'> auto_approve</label>
        <label><input type='checkbox' name='scope_auto_run' value='1'> auto_run</label>
        <input name='effective_until' placeholder='Hết hạn ISO (tuỳ chọn)'>
        <button class='soft'>Cấp quyền live (cần đăng nhập)</button></form>
        <form method='post' action='/automation/policy/{esc(p['policy_id'])}/disable'>
        {csrf_field(request)}<button class='soft'>Tắt policy</button></form></div>"""
    body += f"""<div class='card'><h3>Kill switch</h3>
    <form method='post' action='/automation/kill-switch'>{csrf_field(request)}
    <select name='scope'><option>global</option><option>series</option>
    <option>episode</option><option>product</option></select>
    <select name='on'><option value='1'>Bật (dừng automation)</option>
    <option value='0'>Tắt</option></select><button>Áp dụng</button></form></div>
    <h2>Đánh giá gần nhất</h2>"""
    for e in policies.list_evaluations(20):
        body += (f"<div class='card'>{esc(e['entity_type'])}/{esc(e['entity_id'])}"
                 f" · <b>{esc(e['outcome'])}</b> · {esc(e['mode'])} · "
                 f"{esc(e['action_taken'])} <span class='muted'>{esc(e['reason'])}</span></div>")
    return page("Automation", body, "/automation")


@app.get("/export", response_class=HTMLResponse)
def export_page():
    body = """<p class='muted'>Xuất file từ dữ liệu trong app; Sheet chỉ là
    định dạng xuất, không đồng bộ ngược.</p><div class='card'>
    <a class='btn' href='/export/excel'>Excel (.xlsx)</a>
    <a class='btn' href='/export/csv'>CSV (.zip)</a>
    <a class='btn' href='/export/json'>JSON</a>
    <a class='btn' href='/export/report'>Báo cáo (.md)</a>
    <a class='btn' href='/export/bundle'>Bundle bàn giao (share = bê app đi)</a></div>"""
    return page("Export Center", body, "/export")


def _download(data, filename, media):
    return Response(data, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{filename}"'})


@app.get("/export/excel")
def export_excel():
    return _download(exports.export_excel(), "ars-export.xlsx",
                     "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/export/csv")
def export_csv():
    return _download(exports.export_csv_zip(), "ars-export-csv.zip", "application/zip")


@app.get("/export/json")
def export_json():
    return _download(exports.export_json(), "ars-export.json", "application/json")


@app.get("/export/bundle")
def export_bundle():
    return _download(exports.export_bundle(), "ars-handoff-bundle.zip",
                     "application/zip")


@app.get("/export/report")
def export_report():
    return _download(exports.export_report(), "ars-report.md", "text/markdown")


@app.get("/connections", response_class=HTMLResponse)
def connections_page(request: Request):
    status = connections.status()
    body = f"""<p class='muted'>Chọn kiểu kết nối Claude: trình duyệt Muse
    (đăng nhập một lần rồi tự chạy), API (key chỉ qua tham chiếu kho an toàn),
    hoặc mock/thủ công. Research hiện vẫn MOCK.</p>
    <div class='card'><b>Trạng thái:</b> mode {esc(status['mode'])} ·
    {esc(status['status'])} · tài khoản {esc(status['account_label'])}
    · secret_ref {esc(status['secret_ref'])}</div>
    <div class='card'><h3>Cấu hình kết nối</h3>
    <form method='post' action='/connections'>{csrf_field(request)}
    <select name='mode'><option value='mock'>Mock</option>
    <option value='manual'>Thủ công</option>
    <option value='browser'>Trình duyệt Muse</option>
    <option value='api'>API</option></select>
    <input name='account_label' placeholder='Nhãn tài khoản Claude'>
    <input name='secret_ref' placeholder='env:ANTHROPIC_API_KEY hoặc vault:claude'>
    <label><input type='checkbox' name='browser_logged_in' value='1'>
    Đã đăng nhập Claude trong trình duyệt Muse</label>
    <button>Lưu kết nối (cần đăng nhập chủ app)</button></form>
    <p class='muted'>Không bao giờ dán API key vào đây; chỉ nhập tham chiếu
    tới kho an toàn.</p></div>"""
    return page("Connection Center", body, "/connections")


@app.post("/connections")
def configure_connection(request: Request, mode: str = Form(...),
                         account_label: str = Form(""),
                         secret_ref: str = Form(""),
                         browser_logged_in: str = Form(""),
                         csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        connections.configure(mode, account_label, secret_ref,
                              browser_logged_in=browser_logged_in == "1")
    except ConnectionError_ as exc:
        return page("Cấu hình không hợp lệ",
                    f"<div class='card'>{esc(exc)}</div>", "/connections")
    return RedirectResponse("/connections", status_code=303)


@app.get("/sources", response_class=HTMLResponse)
def sources_page():
    body = ("<p class='muted'>Nguồn thật cho Claude (Phase 3): ưu tiên "
            "TikTok/Facebook cho affiliate + content. Chưa scrape, chưa nối "
            "thật; connector chỉ xây khi quyền truy cập rõ ràng.</p>")
    rows = "".join(
        f"<tr><td><b>{esc(s['name'])}</b><br><span class='muted'>"
        f"{esc(s['purpose'])}</span></td><td>{esc(s['access_method'])}</td>"
        f"<td>{esc(s['api_status'])}</td><td>{esc(s['terms'])}</td>"
        f"<td>{esc(s['retention'])}</td><td>{esc(s['status'])}</td></tr>"
        for s in connections.list_sources())
    body += ("<table><tr><th>Nguồn</th><th>Truy cập</th><th>API</th>"
             "<th>Điều khoản</th><th>Lưu trữ</th><th>Trạng thái</th></tr>"
             + rows + "</table>")
    return page("Source Registry", body, "/sources")


@app.get("/monitor", response_class=HTMLResponse)
def monitor(request: Request):
    health = system.adapter.health_check() \
        if hasattr(system.adapter, "health_check") else {}
    body = f"<div class='card'><b>Storage</b><p class='muted'>{esc(health)}</p></div>"
    body += f"""<div class='card'><h3>Backup</h3>
    <form method='post' action='/backup'>{csrf_field(request)}<button>Tạo backup</button></form>"""
    for b in backups.list_backups():
        body += (f"<p>{esc(b.get('created_at'))} · {esc(b.get('snapshot_id'))}"
                 f" · integrity {esc(b.get('integrity'))}</p>"
                 f"<form method='post' action='/restore'>{csrf_field(request)}"
                 f"<input type='hidden' name='path' value='{esc(b['path'])}'>"
                 "<button class='soft'>Khôi phục bản này</button></form>")
    body += "</div><h2>Workflow runs</h2>"
    for run in system.ops.list_runs(20):
        body += (f"<div class='card'>{esc(run['workflow'])} · "
                 f"{esc(run['entity_id'])} · {esc(run['status'])} "
                 f"{esc(run['error'])}</div>")
    return page("System Monitor / Backup", body, "/monitor")


@app.post("/keyword")
def start_keyword(keyword: str = Form(...)):
    try:
        system.start_from_keyword(keyword)
    except ValueError as exc:
        return page("Không bắt đầu được", f"<div class='card'>{esc(exc)}</div>")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/run/{entity_type}/{entity_id}")
def run(entity_type: str, entity_id: str):
    try:
        system.run_workflow(EntityType(entity_type), entity_id)
    except (WorkflowBlocked, KeyError) as exc:
        return page("Không chạy được", f"<div class='card'>{esc(exc)}</div>")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/decide/{entity_type}/{entity_id}")
def decide(request: Request, entity_type: str, entity_id: str,
           decision: str = Form(...), note: str = Form(""),
           csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        system.decide("user", EntityType(entity_type), entity_id, decision, note)
    except (PermissionDenied, KeyError, ValueError) as exc:
        return page("Quyết định không hợp lệ",
                    f"<div class='card'>{esc(exc)}</div>", "/approvals")
    if entity_type == EntityType.SERIES.value and decision == "approved":
        try:
            system.continue_after_series_approval(entity_id)
        except Exception as exc:
            return page("Đã ghi quyết định",
                        f"<div class='card'>Phát triển ứng viên lỗi: {esc(exc)}</div>",
                        "/approvals")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/automation/policy")
def create_policy(request: Request, entity_type: str = Form(...),
                  min_score: str = Form(""),
                  min_evidence_count: str = Form(""),
                  auto_approve: str = Form(""), auto_run: str = Form(""),
                  csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    conditions = {}
    if min_score:
        conditions["min_score"] = float(min_score)
    if min_evidence_count:
        conditions["min_evidence_count"] = int(min_evidence_count)
    policies.create_policy(entity_type, conditions,
                           auto_approve=auto_approve == "1",
                           auto_run=auto_run == "1")
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/policy/{policy_id}/authorize")
def authorize_policy(request: Request, policy_id: str,
                     scope_auto_approve: str = Form(""),
                     scope_auto_run: str = Form(""),
                     effective_until: str = Form(""),
                     csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    scopes = [name for name, flag in
              (("auto_approve", scope_auto_approve),
               ("auto_run", scope_auto_run)) if flag == "1"]
    try:
        policies.authorize(policy_id, approved_by=username, scopes=scopes,
                           mode="live", effective_until=effective_until)
    except (KeyError, ValueError) as exc:
        return page("Cấp quyền thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/automation")
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/policy/{policy_id}/disable")
def disable_policy(request: Request, policy_id: str,
                   csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.disable_policy(policy_id)
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/kill-switch")
def kill_switch(request: Request, scope: str = Form(...),
                on: str = Form(...), csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.set_kill_switch(scope, on == "1")
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/evaluate/{entity_type}/{entity_id}")
def evaluate(request: Request, entity_type: str, entity_id: str,
             csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.evaluate_and_act(system, EntityType(entity_type), entity_id)
    return RedirectResponse("/automation", status_code=303)


@app.post("/backup")
def make_backup(request: Request, csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    backups.backup()
    return RedirectResponse("/monitor", status_code=303)


@app.post("/restore")
def restore(request: Request, path: str = Form(...),
            csrf_token: str = Form("")):
    username, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        backups.restore(path, on_restored=system.reload_from_disk)
    except BackupError as exc:
        return page("Khôi phục thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/monitor")
    return RedirectResponse("/monitor", status_code=303)
