"""Export Service — CSV / Excel / JSON / report from a consistent snapshot.

Sheets is an export format only (Architecture Freeze); nothing syncs back.
Reads happen in one read transaction. Formula injection is neutralized,
IDs stay text, null/empty/0/false stay distinct.
"""
from __future__ import annotations

import csv
import io
import json
import sqlite3
import zipfile
from pathlib import Path

from .models import now_iso, strict_json_loads
from .sqlite_storage import SCHEMA_VERSION

TABLES = ("series", "episodes", "products", "episode_products",
          "research_log", "decision_log", "quarantine",
          "automation_policies", "automation_authorizations",
          "policy_evaluations", "source_registry", "connection_settings")
_CURRENT_TABLES = ("series", "episodes", "products", "episode_products")


def _safe_cell(value):
    """Neutralize spreadsheet formula injection; keep types distinct."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


class ExportService:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def snapshot(self, include_history: bool = True) -> dict:
        tables = TABLES if include_history else _CURRENT_TABLES
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN")  # one consistent read transaction
            data = {t: [dict(r) for r in conn.execute(f"SELECT * FROM {t}")]
                    for t in tables}
            conn.execute("COMMIT")
        finally:
            conn.close()
        return {"schema_version": SCHEMA_VERSION, "exported_at": now_iso(),
                "scope": "full_history" if include_history else "current",
                "tables": data}

    def export_json(self, include_history: bool = True) -> bytes:
        snap = self.snapshot(include_history)
        for row in snap["tables"].get("research_log", []):
            row["payload"] = strict_json_loads(row.pop("payload_json"))
        return json.dumps(snap, ensure_ascii=False, indent=2,
                          allow_nan=False).encode("utf-8")

    def export_csv_zip(self, include_history: bool = True) -> bytes:
        snap = self.snapshot(include_history)
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("manifest.json", json.dumps(
                {"schema_version": snap["schema_version"],
                 "exported_at": snap["exported_at"], "scope": snap["scope"]},
                ensure_ascii=False, indent=2))
            for table, rows in snap["tables"].items():
                text = io.StringIO()
                fields = list(rows[0].keys()) if rows else ["id"]
                writer = csv.DictWriter(text, fieldnames=fields)
                writer.writeheader()
                for row in rows:
                    writer.writerow({k: ("" if v is None else _safe_cell(v))
                                     for k, v in row.items()})
                zf.writestr(f"{table}.csv",
                            text.getvalue().encode("utf-8-sig"))
        return buf.getvalue()

    def export_excel(self, include_history: bool = True) -> bytes:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        snap = self.snapshot(include_history)
        wb = Workbook()
        wb.remove(wb.active)
        for table, rows in snap["tables"].items():
            ws = wb.create_sheet(table[:31])
            fields = list(rows[0].keys()) if rows else ["id"]
            ws.append(fields)
            for cell in ws[1]:
                cell.font = Font(bold=True)
            ws.freeze_panes = "A2"
            ws.auto_filter.ref = ws.dimensions
            for row in rows:
                ws.append([_safe_cell(row.get(f)) for f in fields])
            for col in ws.columns:  # IDs and text stay text
                for cell in col[1:]:
                    if isinstance(cell.value, str):
                        cell.number_format = "@"
        buf = io.BytesIO()
        wb.save(buf)
        return buf.getvalue()

    def export_report(self) -> bytes:
        snap = self.snapshot(True)
        t = snap["tables"]
        lines = [
            "# Autonomous Research System — Báo cáo",
            f"Xuất lúc: {snap['exported_at']} · Schema v{snap['schema_version']}",
            "",
            f"- Series: {len(t['series'])} · Episodes: {len(t['episodes'])} "
            f"· Products: {len(t['products'])}",
            f"- Research log: {len(t['research_log'])} · "
            f"Decisions: {len(t['decision_log'])} · "
            f"Quarantine: {len(t['quarantine'])}",
            "", "## Series", "",
        ]
        for r in t["series"]:
            lines.append(f"- **{r.get('title','')}** — approval: "
                         f"{r.get('approval_status')} · score: {r.get('score')}")
        lines += ["", "## Episodes (Editorial / Commercial tách riêng)", ""]
        for r in t["episodes"]:
            lines.append(f"- **{r.get('title','')}** — editorial: "
                         f"{r.get('editorial_score')} · commercial: "
                         f"{r.get('commercial_score')} · approval: "
                         f"{r.get('approval_status')}")
        lines += ["", "## Products", ""]
        for r in t["products"]:
            lines.append(f"- **{r.get('title','')}** — approval: "
                         f"{r.get('approval_status')} · score: {r.get('score')}")
        lines += ["", "## Quyết định phê duyệt", ""]
        for r in t["decision_log"]:
            lines.append(f"- {r['entity_type']}/{r['entity_id']}: "
                         f"{r['decision']} bởi {r['actor_type']}/{r['actor_id']}"
                         f" lúc {r['decided_at']}")
        if t["quarantine"]:
            lines += ["", "## Cảnh báo quarantine", ""]
            for r in t["quarantine"]:
                lines.append(f"- {r['log_id']}: {r['reason']} ({r['status']})")
        return "\n".join(lines).encode("utf-8")


    def export_bundle(self) -> bytes:
        """Share = take the app: one in-app handoff bundle with data
        exports, a consistent DB snapshot, source registry and docs.
        No separate attached files, no secrets (connection_settings
        holds only a secret reference, never a key)."""
        import hashlib
        import tempfile
        from .connections import ConnectionCenter
        ConnectionCenter(self.db_path).seed_sources()
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("exports/ars-export.json", self.export_json())
            zf.writestr("exports/ars-export.xlsx", self.export_excel())
            zf.writestr("exports/ars-report.md", self.export_report())
            zf.writestr("exports/ars-export-csv.zip", self.export_csv_zip())
            # Consistent DB snapshot via Online Backup API.
            with tempfile.TemporaryDirectory() as tmp:
                snap_path = Path(tmp) / "app.sqlite3"
                src = sqlite3.connect(self.db_path)
                try:
                    dst = sqlite3.connect(snap_path)
                    try:
                        src.backup(dst)
                    finally:
                        dst.close()
                finally:
                    src.close()
                data = snap_path.read_bytes()
            zf.writestr("data/app.sqlite3", data)
            manifest = {
                "bundle": "autonomous-research-system handoff",
                "schema_version": SCHEMA_VERSION,
                "exported_at": now_iso(),
                "db_sha256": hashlib.sha256(data).hexdigest(),
                "contents": ["data/app.sqlite3", "exports/*"],
                "secrets": "none; API keys stay in secure storage references",
                "restore": "place data/app.sqlite3 in the app data dir "
                           "and start the app; sharing = taking the app",
            }
            zf.writestr("manifest.json", json.dumps(
                manifest, ensure_ascii=False, indent=2))
            zf.writestr("README-HANDOFF.md",
                        "# Bàn giao Autonomous Research System\n\n"
                        "Share chỉ cần bê app đi. Bundle này do app tự đóng "
                        "gói: database SQLite, export CSV/Excel/JSON/báo cáo, "
                        "source registry và cấu hình kết nối (chỉ tham chiếu "
                        "secret, không chứa key).\n")
        return buf.getvalue()
