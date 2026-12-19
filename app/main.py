"""FastAPI UI — pastel duck style, sheet-like presentation.

SQLite is the sole business-data source (Architecture Freeze); Sheets is
an export format only. Research is still MOCK until Phase 3 real sources /
Phase 4 real Claude. Sharing = taking the app itself.
"""
from __future__ import annotations

import hashlib
import hmac
import html
import json
import os
import secrets
from urllib.parse import quote
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from .auth import AuthError, LoginLockedError, OwnerAuth
from .automation import PolicyEngine
from .connections import ConnectionCenter, ConnectionError_, muse_login_entry
from . import flow as flow_mod
from .backup import BackupError, BackupService
from .engine import ResearchSystem, WorkflowBlocked
from .export_service import ExportService
from .github_integration import GitHubError, GitHubIntegration
from .repo_task_store import RepoTaskStore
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
github = GitHubIntegration(DB_PATH)
repo_tasks = RepoTaskStore(DB_PATH)


@asynccontextmanager
async def lifespan(_app):
    """Backup scheduler lifecycle: start once on startup (backing up
    immediately if overdue), stop cleanly on shutdown."""
    interval = float(os.environ.get("ARS_BACKUP_INTERVAL_SECONDS", "86400"))
    try:
        backups.backup_if_overdue(interval)
    except Exception as exc:  # surfaced in monitor, never blocks startup
        backups.last_scheduler_error = str(exc)
    backups.start_scheduler(interval)
    yield
    backups.stop_scheduler()


app = FastAPI(title="Autonomous Research System (SQLite)",
              lifespan=lifespan)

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
NAV = [("/", "Tổng quan"), ("/trends", "Trends"), ("/series", "Series"), ("/episodes", "Episodes"),
       ("/characters", "Characters"), ("/products", "Products"), ("/content", "Content"), ("/approvals", "Approval Center"),
       ("/automation", "Automation"), ("/connections", "Connection Center"),
       ("/sources", "Source Registry"), ("/github", "GitHub / Agents"), ("/repo-tasks", "Repo Research Tasks"),
       ("/export", "Export Center"),
       ("/monitor", "System Monitor / Backup")]


def esc(v) -> str:
    return html.escape(str(v if v is not None else ""))


def csrf_field(request):
    token = request.cookies.get("ars_csrf", "")
    return f"<input type='hidden' name='csrf_token' value='{esc(token)}'>"


def require_owner(request, csrf_token=""):
    """Authenticated owner Principal or an HTML login response.
    EVERY state-changing POST goes through this + CSRF."""
    try:
        return owner_auth.authenticate_principal(
            request.cookies.get("ars_session"), csrf_token,
            require_csrf=True), None
    except AuthError as exc:
        body = (f"<div class='card'>{esc(exc)}. "
                "<a href='/login'>Đăng nhập chủ app</a></div>")
        return None, page("Cần đăng nhập", body, "/automation")


def cookie_secure(request) -> bool:
    """Secure cookies on HTTPS. Plain HTTP is only for explicit local
    development (ARS_ALLOW_INSECURE_HTTP_LOCAL=1); otherwise cookies
    are still marked Secure so they never travel over HTTP."""
    if os.environ.get("ARS_COOKIE_SECURE") == "1":
        return True
    if request.url.scheme == "https":
        return True
    return os.environ.get("ARS_ALLOW_INSECURE_HTTP_LOCAL") != "1"


def preauth_csrf_ok(request, csrf_token) -> bool:
    """CSRF for pre-auth POSTs (/setup-owner, /login): double-submit
    token issued by GET /login, compared in constant time."""
    cookie = request.cookies.get("ars_preauth_csrf", "")
    return bool(cookie and csrf_token) and hmac.compare_digest(
        hashlib.sha256(cookie.encode()).hexdigest(),
        hashlib.sha256(str(csrf_token).encode()).hexdigest())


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


def entity_table(entity_type, request=None):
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
            f"{csrf_field(request) if request else ''}"
            "<button class='soft'>Chạy workflow</button></form></td></tr>")
    out.append("</table>")
    return "".join(out)


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request):
    token = secrets.token_urlsafe(32)
    field = f"<input type='hidden' name='csrf_token' value='{token}'>"
    if not owner_auth.is_setup():
        body = f"""<div class='card'><h3>Thiết lập chủ app (một lần)</h3>
        <form method='post' action='/setup-owner'>{field}
        <input name='username' placeholder='Tên đăng nhập' required>
        <input name='password' type='password' placeholder='Mật khẩu (≥8 ký tự)' required>
        <button>Tạo tài khoản chủ app</button></form></div>"""
    else:
        body = f"""<div class='card'><h3>Đăng nhập chủ app</h3>
        <form method='post' action='/login'>{field}
        <input name='username' placeholder='Tên đăng nhập' required>
        <input name='password' type='password' placeholder='Mật khẩu' required>
        <button>Đăng nhập</button></form></div>"""
    resp = page("Đăng nhập", body, "/login")
    resp.set_cookie("ars_preauth_csrf", token, httponly=True,
                    samesite="lax", secure=cookie_secure(request))
    return resp


@app.post("/setup-owner")
def setup_owner(request: Request, username: str = Form(...),
                password: str = Form(...), csrf_token: str = Form("")):
    # Bootstrap route: no owner exists yet, so CSRF + one-time setup
    # guard; once set up, setup is refused by OwnerAuth.
    if not preauth_csrf_ok(request, csrf_token):
        return page("CSRF không hợp lệ",
                    "<div class='card'>CSRF token missing or invalid. "
                    "<a href='/login'>Thử lại</a></div>", "/login")
    try:
        owner_auth.setup_owner(username, password)
    except AuthError as exc:
        return page("Không thiết lập được", f"<div class='card'>{esc(exc)}</div>",
                    "/login")
    return RedirectResponse("/login", status_code=303)


@app.post("/login")
def login(request: Request, username: str = Form(...),
          password: str = Form(...), csrf_token: str = Form("")):
    if not preauth_csrf_ok(request, csrf_token):
        return page("CSRF không hợp lệ",
                    "<div class='card'>CSRF token missing or invalid. "
                    "<a href='/login'>Thử lại</a></div>", "/login")
    try:
        session = owner_auth.login(
            username, password,
            client_ip=request.client.host if request.client else "")
    except LoginLockedError as exc:
        resp = page("Đăng nhập bị khóa tạm thời",
                    f"<div class='card'>{esc(exc)}</div>", "/login")
        resp.status_code = 429
        resp.headers["Retry-After"] = str(exc.retry_after_seconds)
        return resp
    except AuthError as exc:
        return page("Đăng nhập thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/login")
    resp = RedirectResponse("/automation", status_code=303)
    secure = cookie_secure(request)
    resp.set_cookie("ars_session", session["session_token"],
                    httponly=True, samesite="lax", secure=secure)
    resp.set_cookie("ars_csrf", session["csrf_token"], samesite="lax",
                    secure=secure)
    resp.delete_cookie("ars_preauth_csrf")
    return resp


@app.post("/logout")
def logout(request: Request, csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    owner_auth.logout(request.cookies.get("ars_session"))
    resp = RedirectResponse("/login", status_code=303)
    resp.delete_cookie("ars_session"); resp.delete_cookie("ars_csrf")
    return resp


@app.get("/", response_class=HTMLResponse)
def overview(request: Request):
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
    trend_result = system.fetch_and_record_trends()
    trend_rows = flow_mod.public_trend_rows(trend_result)
    if trend_rows:
        trends_html = "".join(
            f"<div class='card'><b>{esc(t['keyword'])}</b> "
            f"<span class='muted'>{esc(t['trend_metric'] or 'INSUFFICIENT_DATA')}"
            f" · relevance {esc(t['commercial_relevance'])}</span>"
            f"<form method='post' action='/keyword'>{csrf_field(request)}"
            f"<input type='hidden' name='keyword' value='{esc(t['keyword'])}'>"
            "<button class='soft'>Chọn trend này</button></form></div>"
            for t in trend_rows)
    else:
        trends_html = ("<div class='card muted'>INSUFFICIENT_DATA — chưa có "
                       "trend thương mại nào sau lọc; không bù trend giả.</div>")
    body = f"""<h2>3 trends đang thịnh (đã lọc)</h2>{trends_html}
    <p class='muted'>Nhập keyword, Cạp Cạp lo phần còn lại.
    Research hiện là MOCK; nguồn thật Phase 3, Claude thật Phase 4.</p>
    <div class='card'><form method='post' action='/keyword'>{csrf_field(request)}
    <input name='keyword' size='48' placeholder='Nhập keyword… ví dụ: Tết cổ truyền' required>
    <button>Bắt đầu nghiên cứu</button></form></div>
    <div class='cards'>{cards}</div>
    <div class='card'><b>Luồng dễ hiểu</b><p class='muted'>Keyword → Claude
    nghiên cứu → Mu kiểm chứng, chuẩn hóa → bộ lọc tự động hoặc Káo duyệt.</p></div>"""
    return page("Tổng quan", body, "/")


def sheet_table(rows, columns):
    """Sheet-like table: rows/columns, no source links."""
    if not rows:
        return "<div class='card muted'>(chưa có dữ liệu — INSUFFICIENT_DATA)</div>"
    head = "".join(f"<th>{esc(c)}</th>" for c in columns)
    body_rows = ""
    for r in rows:
        cells = ""
        for c in columns:
            v = r.get(c)
            if c == "image" and v:
                cells += (f"<td><img src='{esc(v)}' alt='' "
                          "style='max-width:72px;border-radius:12px'></td>")
            else:
                cells += f"<td>{esc(v if v is not None else '— thiếu')}</td>"
        body_rows += f"<tr>{cells}</tr>"
    return f"<table><tr>{head}</tr>{body_rows}</table>"


def _with_pain(row):
    """Flatten audience_pain for Sheet columns; missing stays missing."""
    pain = row.get("audience_pain") or {}
    return {**row, "main_pain": pain.get("main_pain"),
            "viewer_desire": pain.get("viewer_desire"),
            "resolution_angle": pain.get("resolution_angle"),
            "pain_evidence_status": pain.get("pain_evidence_status")}


def _flow_payloads(record_type):
    out = []
    import json as _json
    for row in system.store.list_logs():
        payload = row.get("payload") or _json.loads(
            row.get("payload_json") or "{}")
        if row.get("record_type") == record_type:
            out.append(payload)
    return out


@app.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request, sort: str = "commercial_relevance",
                q: str = "", evidence_status: str = ""):
    result = system.fetch_and_record_trends()
    filters = {k: v for k, v in (("q", q), ("evidence_status", evidence_status)) if v}
    rows = flow_mod.sheet_rows(flow_mod.public_trend_rows(result),
                               sort_by=sort, filters=filters)
    body = ("<p class='muted'>Tối đa 3 trends đã lọc; thiếu thì hiện ít hơn, "
            "không bù trend giả. Sắp xếp: ?sort=commercial_relevance</p>"
            + sheet_table(rows, ["keyword", "trend_metric", "trend_direction",
                                 "commercial_relevance", "evidence_status",
                                 "filter_reason"]))
    return page("Trends", body, "/trends")


@app.get("/characters", response_class=HTMLResponse)
def characters_page(request: Request, sort: str = "name", q: str = ""):
    rows = [p["character"] for p in _flow_payloads("flow_plan")
            if p.get("character")]
    rows = flow_mod.sheet_rows(rows, sort_by=sort,
                               filters={"q": q} if q else None)
    return page("Characters", "<p class='muted'>Hồ sơ nhân vật/mascot "
                "xuyên suốt series (MOCK).</p>"
                + sheet_table(rows, ["name", "series", "personality", "role"]),
                "/characters")


@app.get("/content", response_class=HTMLResponse)
def content_page(request: Request, sort: str = "series_title", q: str = ""):
    rows = [p["content_package"] for p in _flow_payloads("content_package")]
    flat = [{**_with_pain(r),
             "schedule_status": (r.get("schedule") or {}).get("status")}
            for r in rows]
    flat = flow_mod.sheet_rows(flat, sort_by=sort,
                               filters={"q": q} if q else None)
    return page("Content", "<p class='muted'>Chỉ từ Series/Episode/Product "
                "đã duyệt; lịch đăng là PROPOSED_SCHEDULE. Nội dung xoay "
                "quanh nỗi đau người xem của tập; thiếu ghi thiếu.</p>"
                + sheet_table(flat, ["series_title", "episode_title",
                                     "main_pain", "viewer_desire",
                                     "resolution_angle",
                                     "pain_evidence_status",
                                     "product_name", "product_pain_fit",
                                     "product_pain_match_status",
                                     "hook", "caption",
                                     "schedule_status"]), "/content")


@app.get("/series", response_class=HTMLResponse)
def series_page(request: Request, sort: str = "editorial_score", q: str = ""):
    proposals = []
    for snap in system.store.list_snapshots(EntityType.SERIES):
        proposals += system.list_series_proposals(snap["id"])
    proposals = flow_mod.sheet_rows(
        [_with_pain(p) for p in proposals], sort_by=sort,
        filters={"q": q} if q else None)
    body = ("<p class='muted'>Đề xuất Series (MOCK, chưa kiểm chứng) để "
            "Káo xem và duyệt ở Approval Center/bảng dưới. Lọc ?q= · "
            "sắp xếp ?sort=editorial_score</p>"
            + sheet_table(proposals, ["proposal_id", "title", "target_audience",
                                      "main_pain", "viewer_desire",
                                      "resolution_angle",
                                      "editorial_angle", "editorial_score",
                                      "commercial_fit", "cultural_risk",
                                      "decision_status", "data_origin"])
            + "".join(
                f"<div class='card'><b>{esc(p.get('title'))}</b> "
                f"<span class='muted'>{esc(p.get('proposal_id'))}</span>"
                f"<form method='post' action='/series/{esc(p.get('series_id'))}"
                f"/select-proposal'>{csrf_field(request)}"
                f"<input type='hidden' name='proposal_id' "
                f"value='{esc(p.get('proposal_id'))}'>"
                "<button class='soft'>Chọn & duyệt proposal này</button>"
                "</form></div>" for p in proposals)
            + entity_table(EntityType.SERIES, request))
    return page("Series", body, "/series")


@app.get("/episodes", response_class=HTMLResponse)
def episodes_page(request: Request, sort: str = "editorial_score",
                  q: str = ""):
    plan_rows = []
    for payload in _flow_payloads("flow_plan"):
        plan_rows += payload.get("episode_plan", [])
    plan_rows = flow_mod.sheet_rows(
        [_with_pain(r) for r in plan_rows], sort_by=sort,
        filters={"q": q} if q else None)
    body = ("<p class='muted'>Editorial và Commercial luôn tách riêng; "
            "xếp hạng chỉ theo Editorial. Mỗi tập một nỗi đau chính của "
            "người xem (MOCK, chưa kiểm chứng); thiếu ghi thiếu. "
            "Lọc ?q= · sắp xếp ?sort=</p>"
            + sheet_table(plan_rows, ["episode_no", "title", "topic",
                                      "main_pain", "viewer_desire",
                                      "resolution_angle",
                                      "pain_evidence_status",
                                      "editorial_score", "data_origin"])
            + entity_table(EntityType.EPISODE, request))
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
def products_page(request: Request, sort: str = "win_score",
                  min_win_score: float = 0, q: str = "",
                  evidence_status: str = ""):
    candidates = []
    for p in _flow_payloads("product_candidate"):
        if p.get("candidate"):
            candidates.append(p["candidate"])
    if not candidates:
        for p in _flow_payloads("flow_plan"):
            candidates += p.get("product_candidates", [])
    filters = {}
    if min_win_score:
        filters["win_score"] = min_win_score
    if q:
        filters["q"] = q
    if evidence_status:
        filters["evidence_status"] = evidence_status
    rows = flow_mod.sheet_rows(candidates, sort_by=sort, filters=filters)
    body = ("<p class='muted'>Bảng sản phẩm tiềm năng kiểu Sheet (đã lọc "
            "một lần, Káo xem kỹ rồi duyệt tay hoặc tự động qua bộ lọc). "
            "Thiếu dữ liệu ghi thiếu; Win Score INCOMPLETE không tự qua lọc. "
            "Lọc: ?min_win_score=75 · Sắp xếp: ?sort=rating</p>"
            + sheet_table(rows, ["image", "name", "price", "currency",
                                 "commission_rate",
                                 "commission_amount_expected",
                                 "purchase_count", "rating", "review_count",
                                 "shop", "episode_fit", "pain_fit",
                                 "pain_match_status", "addressed_pain",
                                 "win_score",
                                 "win_score_status", "data_completeness",
                                 "evidence_status", "data_origin", "reason",
                                 "decision_status"])
            + "".join(
                f"<div class='card'><b>{esc(r.get('name'))}</b> "
                f"<span class='muted'>MOCK/UNVERIFIED — duyệt tay gắn "
                f"DECISION, không tự động</span>"
                f"<form method='post' action='/decide/product/"
                f"{esc(r.get('product_id'))}'>{csrf_field(request)}"
                "<select name='decision'><option>approved</option>"
                "<option>rejected</option><option>revision_requested</option>"
                "</select><button class='soft'>Ghi quyết định</button>"
                "</form></div>"
                for r in rows if r.get("product_id"))
            + entity_table(EntityType.PRODUCT, request))
    return page("Products", body, "/products")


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
def automation_page(request: Request, sort: str = "created_at", q: str = "", outcome: str = ""):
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
    evaluations = flow_mod.sheet_rows(
        policies.list_evaluations(50), sort_by=sort,
        filters={k: v for k, v in (("q", q), ("outcome", outcome)) if v})
    for e in evaluations[:20]:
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
    login_entry = muse_login_entry()
    try:
        principal = owner_auth.authenticate_principal(
            request.cookies.get("ars_session"), None, require_csrf=False)
        vault_status = connections.provider_session_status(principal.username)
    except Exception:
        vault_status = {}
    vault_html = "".join(
        f"<div class='card'><b>{esc(k)}</b>: {esc(v['status'])}"
        f"<br><span class='muted'>{esc(v['official_mechanism']['limitation'])}"
        "</span></div>" for k, v in vault_status.items())
    body = f"""<div class='card'><b>Đăng nhập Muse ngay trong app</b>
    <p class='muted'>Giới hạn thật: Muse/Claude chưa cấp OAuth/OIDC công
    khai để app local quản lý phiên web; đường chính thức của Claude là
    API key, đăng nhập trình duyệt thuộc về trình duyệt. App không giả
    lập CONNECTED, không thu/lưu mật khẩu. Token từ luồng chính thức
    được lưu mã hóa trong kho app, tách theo người dùng, đăng nhập một
    lần rồi thôi; chỉ hỏi lại khi xóa dữ liệu app/đăng xuất/phiên bị
    thu hồi. Người được share app thao tác y như vậy với tài khoản
    của họ.</p>
    <a class='btn' href='{esc(login_entry['login_url'])}' target='_blank'
    rel='noopener'>Đăng nhập Muse</a>
    <a class='btn' href='{esc(login_entry['claude_login_url'])}'
    target='_blank' rel='noopener'>Đăng nhập Claude</a></div>
    <p class='muted'>Chọn kiểu kết nối Claude: trình duyệt Muse
    (đăng nhập một lần rồi tự chạy), API (key chỉ qua tham chiếu kho an toàn),
    hoặc mock/thủ công. Research hiện vẫn MOCK.</p>
    <div class='card'><b>Trạng thái:</b> mode {esc(status['mode'])} ·
    {esc(status['status'])} · tài khoản {esc(status['account_label'])}
    · secret_ref {esc(status['secret_ref'])}<br>
    <span class='muted'>configured {esc(status['configured'])} ·
    credential_present {esc(status['credential_present'])} ·
    authenticated {esc(status['authenticated'])} ·
    connection_test_passed {esc(status['connection_test_passed'])} ·
    research_enabled {esc(status['research_enabled'])} ·
    test gần nhất {esc(status['last_test_at'])}
    {esc(status['last_test_result'])}</span>
    <form method='post' action='/connections/test'>{csrf_field(request)}
    <button class='soft'>Kiểm tra kết nối</button></form></div>
    <div class='card'><h3>Cấu hình kết nối</h3>
    <form method='post' action='/connections'>{csrf_field(request)}
    <select name='mode'><option value='mock'>Mock</option>
    <option value='manual'>Thủ công</option>
    <option value='browser'>Trình duyệt Muse</option>
    <option value='api'>API</option></select>
    <input name='account_label' placeholder='Nhãn tài khoản Claude'>
    <input name='secret_ref' placeholder='env:ANTHROPIC_API_KEY hoặc vault:claude'>
    <p class='muted'>Không có ô tự khai “đã đăng nhập”: Muse/Claude
    chưa cấp OAuth/OIDC công khai cho app local quản lý phiên web.
    Phiên chỉ được lưu mã hóa (Fernet) sau xác thực chính thức.</p>
    <button>Lưu kết nối (cần đăng nhập chủ app)</button></form>
    <p class='muted'>Không bao giờ dán API key vào đây; chỉ nhập tham chiếu
    tới kho an toàn.</p></div>"""
    return page("Connection Center", body + vault_html, "/connections")


@app.post("/connections")
def configure_connection(request: Request, mode: str = Form(...),
                         account_label: str = Form(""),
                         secret_ref: str = Form(""),
                         csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        connections.configure(mode, account_label, secret_ref)
    except ConnectionError_ as exc:
        return page("Cấu hình không hợp lệ",
                    f"<div class='card'>{esc(exc)}</div>", "/connections")
    return RedirectResponse("/connections", status_code=303)


@app.post("/connections/test")
def test_connection(request: Request, csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    connections.test_connection()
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
        f"<td>{esc(s['retention'])}</td><td>{esc(s['status'])}</td>"
        f"<td>{esc(s.get('provenance_label'))}<br><span class='muted'>"
        f"{esc(s.get('metric_kind'))} · {esc(s.get('pricing'))}</span></td></tr>"
        for s in connections.list_sources())
    body += ("<p class='muted'>GMV ước tính (PROVIDER_ESTIMATE) tách "
             "riêng khỏi doanh thu thật (PLATFORM/NETWORK_REPORTED). "
             "Nguồn trả phí ở pending_access, chưa mua.</p>")
    body += ("<table><tr><th>Nguồn</th><th>Truy cập</th><th>API</th>"
             "<th>Điều khoản</th><th>Lưu trữ</th><th>Trạng thái</th>"
             "<th>Provenance</th></tr>"
             + rows + "</table>")
    return page("Source Registry", body, "/sources")


@app.get("/github", response_class=HTMLResponse)
def github_page(request: Request):
    """Repo pre-integrated: public read without login; write needs a
    one-time token reference. Pinned commit = last reviewed code."""
    info = github.overview()
    body = f"""<p class='muted'>Repo gắn sẵn trong app — thẩy app vào là
    tự nhận repo, tự chạy theo code đã duyệt. Đọc public không cần đăng
    nhập; ghi (tạo issue giao việc) cần đăng nhập GitHub một lần.</p>
    <div class='card'><b><a href='{esc(info['repo_url'])}'>{esc(info['repo'])}</a></b>
    · {esc(info['visibility'])} · online {esc(info['online'])}
    {esc(info['error'])}<br><span class='muted'>Phiên bản code đã duyệt
    (pinned): {esc(info['pinned_commit'][:12])} · commit mới nhất:
    {esc(info['latest_commit'][:12])} · pinned là mới nhất:
    {esc(info.get('pinned_is_latest'))} · ghi: configured
    {esc(info['write_configured'])}, credential
    {esc(info['write_credential_present'])}</span></div>"""
    body += "<h2>Commits gần nhất</h2>"
    for c in info["commits"] or []:
        body += (f"<div class='card'><b>{esc(c['sha'])}</b> "
                 f"{esc(c['message'])} <span class='muted'>"
                 f"{esc(c['author'])} · {esc(c['date'])}"
                 f"{' · PINNED' if c['pinned'] else ''}</span></div>")
    if not info["commits"]:
        body += "<div class='card muted'>(chưa đọc được — offline hoặc API lỗi; app vẫn chạy theo pinned commit)</div>"
    body += "<h2>Issues</h2>"
    for i in info["issues"]:
        body += (f"<div class='card'>#{esc(i['number'])} "
                 f"<a href='{esc(i['url'])}'>{esc(i['title'])}</a> "
                 f"<span class='muted'>{esc(i['state'])} · {esc(i['author'])}</span></div>")
    body += "<h2>Pull Requests</h2>"
    for pr in info["pull_requests"]:
        body += (f"<div class='card'>#{esc(pr['number'])} "
                 f"<a href='{esc(pr['url'])}'>{esc(pr['title'])}</a> "
                 f"<span class='muted'>{esc(pr['state'])} · {esc(pr['author'])}</span></div>")
    body += "<h2>Comments gần nhất</h2>"
    for c in info["comments"]:
        body += (f"<div class='card'><b>{esc(c['author'])}</b> "
                 f"{esc(c['body'])} <span class='muted'>{esc(c['created_at'])}</span></div>")
    body += f"""<div class='card'><h3>Đăng nhập GitHub để ghi (một lần)</h3>
    <form method='post' action='/github/configure'>{csrf_field(request)}
    <input name='account_label' placeholder='Nhãn tài khoản GitHub'>
    <input name='secret_ref' placeholder='env:GITHUB_TOKEN hoặc vault:github'>
    <button>Lưu tham chiếu token</button></form>
    <p class='muted'>Không dán token vào đây; chỉ tham chiếu kho an toàn.</p></div>
    <div class='card'><h3>Giao việc cho Nong/Claude (tạo issue)</h3>
    <form method='post' action='/github/issues'>{csrf_field(request)}
    <input name='title' size='48' placeholder='Tiêu đề nhiệm vụ' required>
    <input name='body' size='48' placeholder='Nội dung'>
    <button>Tạo issue</button></form></div>"""
    return page("GitHub / Agents", body, "/github")


@app.post("/github/configure")
def github_configure(request: Request, account_label: str = Form(""),
                     secret_ref: str = Form(""),
                     csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        github.configure_write_auth(secret_ref, account_label)
    except GitHubError as exc:
        return page("Cấu hình GitHub không hợp lệ",
                    f"<div class='card'>{esc(exc)}</div>", "/github")
    return RedirectResponse("/github", status_code=303)


@app.post("/github/issues")
def github_create_issue(request: Request, title: str = Form(...),
                        body: str = Form(""), csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        github.create_issue(title, body)
    except GitHubError as exc:
        return page("Chưa tạo được issue",
                    f"<div class='card'>{esc(exc)}</div>", "/github")
    return RedirectResponse("/github", status_code=303)


@app.get("/monitor", response_class=HTMLResponse)
def monitor(request: Request):
    health = system.adapter.health_check() \
        if hasattr(system.adapter, "health_check") else {}
    body = f"<div class='card'><b>Storage</b><p class='muted'>{esc(health)}</p></div>"
    sched = backups.scheduler_status()
    body += (f"<div class='card'><b>Backup scheduler</b><p class='muted'>"
             f"running {esc(sched['running'])} · mỗi "
             f"{esc(sched['interval_seconds'])}s · backup gần nhất "
             f"{esc(sched['last_backup_at'])} · lỗi "
             f"{esc(sched['last_error'])} · {esc(sched['backup_count'])} bản"
             "</p></div>")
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


@app.get("/repo-tasks", response_class=HTMLResponse)
def repo_tasks_page():
    rows = repo_tasks.list()
    body = ("<p class='muted'>Task và kết quả được lưu trên GitHub; "
            "SQLite chỉ giữ task ID để Muse đồng bộ về app. Browser chỉ là điểm gọi ChatGPT.</p>")
    if not rows:
        body += "<div class='card muted'>Chưa có task thực tế.</div>"
    for row in rows:
        body += (f"<div class='card'><b>{esc(row['keyword'])}</b><br>"
                 f"<span class='muted'>{esc(row['task_id'])} · {esc(row['status'])}</span><br>"
                 f"<a href='/repo-tasks/{esc(row['task_id'])}'>Mở task</a> · "
                 f"<a href='{esc(row['issue_url'])}' target='_blank' rel='noopener'>GitHub issue</a></div>")
    return page("Repo Research Tasks", body, "/repo-tasks")


@app.get("/repo-tasks/{task_id}", response_class=HTMLResponse)
def repo_task_detail(task_id: str):
    row = repo_tasks.get(task_id)
    if not row:
        return page("Không tìm thấy task", "<div class='card'>Task ID không tồn tại trong registry.</div>", "/repo-tasks")
    prompt = ("Hãy xử lý nhiệm vụ nghiên cứu trong GitHub issue này: " + row["issue_url"] +
              ". Đọc toàn bộ task payload trong issue. Dùng nguồn thực có thể kiểm chứng; "
              "không tạo dữ liệu mẫu, không bịa nguồn, không dùng dữ liệu cá nhân. "
              "Ghi kết quả vào comment của chính issue theo đúng RESULT COMMENT CONTRACT trong issue, "
              "giữ nguyên task_id và trạng thái thực tế. Nếu không thể truy cập repo hoặc ghi comment, "
              "trả MODEL_UNAVAILABLE/INCOMPLETE, không tuyên bố đã hoàn thành.")
    chat_url = "https://chatgpt.com/?q=" + quote(prompt, safe="")
    result_html = ""
    if row.get("result"):
        result_html = "<h3>Kết quả Muse nhận được</h3><pre>" + esc(json.dumps(row["result"], ensure_ascii=False, indent=2)) + "</pre>"
    body = (f"<div class='card'><b>Task:</b> {esc(row['keyword'])}<br>"
            f"<b>ID:</b> {esc(task_id)}<br><b>Trạng thái:</b> {esc(row['status'])}<br>"
            f"<a class='btn' href='{esc(chat_url)}' target='_blank' rel='noopener'>Gọi ChatGPT một lần</a> "
            f"<a class='btn' href='{esc(row['issue_url'])}' target='_blank' rel='noopener'>Mở GitHub task</a> "
            f"<form method='post' action='/repo-tasks/{esc(task_id)}/refresh' style='display:inline'>"
            "<button class='soft'>Muse kiểm tra kết quả mới</button></form></div>"
            "<p class='muted'>Sau khi ChatGPT ghi comment lên GitHub, bấm Muse kiểm tra kết quả mới. "
            "Không cần giữ tab ChatGPT mở.</p>" + result_html)
    return page("Research Task", body, "/repo-tasks")


@app.post("/repo-tasks/{task_id}/refresh")
def refresh_repo_task(request: Request, task_id: str, csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    row = repo_tasks.get(task_id)
    if not row:
        return page("Không tìm thấy task", "<div class='card'>Task ID không tồn tại.</div>", "/repo-tasks")
    try:
        result = github.fetch_research_result(int(row["issue_number"]), task_id)
        repo_tasks.update_result(task_id, result)
    except GitHubError as exc:
        return page("Chưa đọc được kết quả", f"<div class='card'>{esc(exc)}</div>", "/repo-tasks")
    return RedirectResponse(f"/repo-tasks/{quote(task_id, safe='')}", status_code=303)


@app.post("/keyword")
def start_keyword(request: Request, keyword: str = Form(...),
                  csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        task = github.create_research_task(keyword)
        repo_tasks.save(task)
    except (ValueError, GitHubError) as exc:
        return page("Không giao được task", f"<div class='card'>{esc(exc)}</div>", "/")
    return RedirectResponse(f"/repo-tasks/{quote(task['task_id'], safe='')}", status_code=303)


@app.post("/run/{entity_type}/{entity_id}")
def run(request: Request, entity_type: str, entity_id: str,
        csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        system.run_workflow(EntityType(entity_type), entity_id)
    except (WorkflowBlocked, KeyError) as exc:
        return page("Không chạy được", f"<div class='card'>{esc(exc)}</div>")
    return RedirectResponse("/approvals", status_code=303)


@app.post("/decide/{entity_type}/{entity_id}")
def decide(request: Request, entity_type: str, entity_id: str,
           decision: str = Form(...), note: str = Form(""),
           csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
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


@app.post("/series/{series_id}/select-proposal")
def select_proposal(request: Request, series_id: str,
                    proposal_id: str = Form(...),
                    csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        system.select_series_proposal(series_id, proposal_id)
        system.continue_after_series_approval(series_id)
    except (PermissionDenied, KeyError, ValueError, WorkflowBlocked) as exc:
        return page("Không chọn được proposal",
                    f"<div class='card'>{esc(exc)}</div>", "/series")
    return RedirectResponse("/episodes", status_code=303)


@app.post("/automation/policy")
def create_policy(request: Request, entity_type: str = Form(...),
                  min_score: str = Form(""),
                  min_evidence_count: str = Form(""),
                  auto_approve: str = Form(""), auto_run: str = Form(""),
                  csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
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
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    scopes = [name for name, flag in
              (("auto_approve", scope_auto_approve),
               ("auto_run", scope_auto_run)) if flag == "1"]
    try:
        policies.authorize(policy_id, principal=principal, scopes=scopes,
                           mode="live", effective_until=effective_until)
    except (KeyError, ValueError) as exc:
        return page("Cấp quyền thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/automation")
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/policy/{policy_id}/disable")
def disable_policy(request: Request, policy_id: str,
                   csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.disable_policy(policy_id)
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/kill-switch")
def kill_switch(request: Request, scope: str = Form(...),
                on: str = Form(...), csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.set_kill_switch(scope, on == "1")
    return RedirectResponse("/automation", status_code=303)


@app.post("/automation/evaluate/{entity_type}/{entity_id}")
def evaluate(request: Request, entity_type: str, entity_id: str,
             csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    policies.evaluate_and_act(system, EntityType(entity_type), entity_id)
    return RedirectResponse("/automation", status_code=303)


@app.post("/backup")
def make_backup(request: Request, csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    backups.backup()
    return RedirectResponse("/monitor", status_code=303)


@app.post("/restore")
def restore(request: Request, path: str = Form(...),
            csrf_token: str = Form("")):
    principal, err = require_owner(request, csrf_token)
    if err:
        return err
    try:
        backups.restore(
            path, before_swap=system.close_storage,
            on_restored=system.reload_from_disk,
            health_check=lambda: system.adapter.health_check())
    except Exception as exc:
        return page("Khôi phục thất bại", f"<div class='card'>{esc(exc)}</div>",
                    "/monitor")
    return RedirectResponse("/monitor", status_code=303)
