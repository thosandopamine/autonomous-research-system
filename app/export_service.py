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
from pathlib import Path, PurePosixPath, PureWindowsPath

from .models import now_iso, strict_json_loads
from .sqlite_storage import SCHEMA_VERSION


def safe_bundle_target(dest_dir: str | Path, entry_path) -> Path:
    """Resolve a bundle entry path strictly inside dest_dir.

    Rejects absolute paths (POSIX or Windows), drive/UNC paths,
    backslash separators, ``..`` components, empty/self paths and
    anything that resolves outside the destination — including
    sibling-prefix escapes such as dest=/tmp/new-home with entry
    ../new-home-evil/file, which a naive startswith() check allows.
    Containment is proven with Path.relative_to() on resolved paths.
    """
    if not isinstance(entry_path, str) or not entry_path.strip():
        raise ValueError(f"unsafe bundle path: {entry_path!r}")
    if "\\" in entry_path or "\x00" in entry_path:
        raise ValueError(f"unsafe bundle path: {entry_path!r}")
    posix = PurePosixPath(entry_path)
    windows = PureWindowsPath(entry_path)
    if posix.is_absolute() or windows.is_absolute() or windows.drive:
        raise ValueError(f"unsafe bundle path: {entry_path!r}")
    parts = [p for p in posix.parts if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(f"unsafe bundle path: {entry_path!r}")
    dest = Path(dest_dir).resolve()
    target = dest.joinpath(*parts).resolve()
    try:
        rel = target.relative_to(dest)
    except ValueError:
        raise ValueError(f"unsafe bundle path: {entry_path!r}") from None
    if not rel.parts:  # entry resolves to the destination itself
        raise ValueError(f"unsafe bundle path: {entry_path!r}")
    return target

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

    def snapshot(self, include_history: bool = True,
                 exclude_tables: tuple = ()) -> dict:
        tables = tuple(t for t in (TABLES if include_history
                                   else _CURRENT_TABLES)
                       if t not in exclude_tables)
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

    def export_json(self, include_history: bool = True,
                    exclude_tables: tuple = ()) -> bytes:
        snap = self.snapshot(include_history, exclude_tables)
        for row in snap["tables"].get("research_log", []):
            row["payload"] = strict_json_loads(row.pop("payload_json"))
        return json.dumps(snap, ensure_ascii=False, indent=2,
                          allow_nan=False).encode("utf-8")

    def export_csv_zip(self, include_history: bool = True,
                       exclude_tables: tuple = ()) -> bytes:
        snap = self.snapshot(include_history, exclude_tables)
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

    def export_excel(self, include_history: bool = True,
                     exclude_tables: tuple = ()) -> bytes:
        from openpyxl import Workbook
        from openpyxl.styles import Font
        snap = self.snapshot(include_history, exclude_tables)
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


    # Tables that must NEVER leave the owner's machine in a bundle:
    # credentials, live sessions and automation grants. The recipient
    # sets up a NEW owner; old sessions/grants are revoked by removal.
    SENSITIVE_TABLES = ("owner_credentials", "owner_sessions",
                        "automation_authorizations", "owner_login_throttle",
                        "provider_sessions")
    _BUNDLE_EXCLUDE = ("automation_authorizations", "connection_settings",
                       "provider_sessions")

    def _sanitized_db_snapshot(self) -> bytes:
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            snap_path = Path(tmp) / "app.sqlite3"
            src = sqlite3.connect(self.db_path)
            try:
                dst = sqlite3.connect(snap_path)
                try:
                    src.backup(dst)  # consistent Online Backup snapshot
                finally:
                    dst.close()
            finally:
                src.close()
            conn = sqlite3.connect(snap_path)
            try:
                for table in self.SENSITIVE_TABLES:
                    conn.execute(f"DELETE FROM {table}")
                # Grants gone => policies fail closed to shadow/disabled.
                conn.execute(
                    "UPDATE automation_policies SET enabled=0, "
                    "mode='shadow', authorization_id='', approved_by='', "
                    "approved_at='', authorized_scope='', "
                    "effective_from='', effective_until=''")
                # Connection config is the recipient's to set up fresh.
                conn.execute("DELETE FROM connection_settings")
                conn.commit()
                conn.execute("VACUUM")
            finally:
                conn.close()
            return snap_path.read_bytes()

    def export_bundle(self) -> bytes:
        """Share = take the app: a COMPLETE portable app bundle.

        Contains application source code, dependency lock, install/run
        scripts, a sanitized consistent DB snapshot (no owner
        credentials/sessions/automation grants — recipient sets up a
        new owner), data exports and docs. Manifest lists every file
        with SHA-256 + size. No separate attached files needed.
        """
        import hashlib
        from .connections import ConnectionCenter
        ConnectionCenter(self.db_path).seed_sources()
        root = Path(__file__).resolve().parent.parent
        files: dict[str, bytes] = {}
        # Portable app: source + lock + runners + docs (whitelist only;
        # never runtime data, .env, or caches).
        for base in ("app", "scripts"):
            for path in sorted((root / base).rglob("*")):
                if path.is_file() and path.suffix in (
                        ".py", ".md", ".txt", ".toml", ".sh", ".bat") \
                        and "__pycache__" not in path.parts:
                    files[f"{base}/{path.relative_to(root / base)}"] = \
                        path.read_bytes()
        for name in ("requirements.txt", "requirements.lock", "run.sh",
                     "run.bat", "README.md", "ARCHITECTURE_FREEZE.md",
                     "config.example.toml", ".github/workflows/ci.yml"):
            path = root / name
            if path.exists():
                files[name] = path.read_bytes()
        files["exports/ars-export.json"] = self.export_json(
            exclude_tables=self._BUNDLE_EXCLUDE)
        files["exports/ars-export.xlsx"] = self.export_excel(
            exclude_tables=self._BUNDLE_EXCLUDE)
        files["exports/ars-report.md"] = self.export_report()
        files["exports/ars-export-csv.zip"] = self.export_csv_zip(
            exclude_tables=self._BUNDLE_EXCLUDE)
        db_data = self._sanitized_db_snapshot()
        files["data/app.sqlite3"] = db_data
        files["README-HANDOFF.md"] = (
            "# Bàn giao Autonomous Research System\n\n"
            "Share chỉ cần bê app đi — bundle này là app hoàn chỉnh.\n\n"
            "## Cài đặt & chạy\n"
            "- Linux/macOS: `./run.sh` · Windows: `run.bat`\n"
            "- Script tự tạo .venv, cài dependency từ requirements.lock, "
            "cài database đóng gói vào runtime/ nếu chưa có, rồi chạy "
            "http://127.0.0.1:8000\n\n"
            "## Bảo mật bàn giao\n"
            "- Bundle KHÔNG chứa tài khoản chủ app, session, hay quyền "
            "automation của người gửi.\n"
            "- Mở /login để thiết lập chủ app MỚI; session cũ đã bị thu "
            "hồi, policy automation về shadow/disabled chờ cấp quyền lại.\n"
            "- API key không nằm trong bundle; cấu hình lại trong "
            "Connection Center bằng tham chiếu kho an toàn.\n"
        ).encode("utf-8")
        manifest = {
            "bundle": "autonomous-research-system portable app",
            "schema_version": SCHEMA_VERSION,
            "exported_at": now_iso(),
            "db_sha256": hashlib.sha256(db_data).hexdigest(),
            "sanitized_tables": list(self.SENSITIVE_TABLES),
            "recipient_setup": "run ./run.sh (or run.bat), open /login, "
                               "create a NEW owner account",
            "secrets": "none; credentials/sessions/grants removed, API "
                       "keys stay in secure storage references",
            "files": [
                {"path": name, "size_bytes": len(data),
                 "sha256": hashlib.sha256(data).hexdigest()}
                for name, data in sorted(files.items())],
        }
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
            for name, data in sorted(files.items()):
                zf.writestr(name, data)
            zf.writestr("manifest.json", json.dumps(
                manifest, ensure_ascii=False, indent=2))
        return buf.getvalue()

    @staticmethod
    def import_bundle(bundle_bytes: bytes, dest_dir: str | Path) -> dict:
        """Install a portable bundle into dest_dir: verify every file
        against the manifest, extract app + data, and confirm the DB
        carries no owner credentials/sessions/grants (recipient must
        set up a new owner). Returns install summary."""
        import hashlib
        dest = Path(dest_dir)
        zf = zipfile.ZipFile(io.BytesIO(bundle_bytes))
        manifest = json.loads(zf.read("manifest.json"))
        # Validate EVERY entry (path containment + manifest hash)
        # before writing anything, so a malicious entry late in the
        # manifest cannot leave a partial install behind.
        verified: list[tuple[Path, bytes]] = []
        seen: set[Path] = set()
        for entry in manifest["files"]:
            target = safe_bundle_target(dest, entry["path"])
            if target in seen or \
                    target == (dest.resolve() / "manifest.json"):
                raise ValueError(f"unsafe bundle path: {entry['path']}")
            seen.add(target)
            data = zf.read(entry["path"])
            if len(data) != entry["size_bytes"] or \
                    hashlib.sha256(data).hexdigest() != entry["sha256"]:
                raise ValueError(
                    f"bundle file failed manifest verification: {entry['path']}")
            verified.append((target, data))
        dest.mkdir(parents=True, exist_ok=True)
        for target, data in verified:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        db_path = dest / "data" / "app.sqlite3"
        conn = sqlite3.connect(db_path)
        try:
            counts = {t: conn.execute(
                f"SELECT COUNT(*) FROM {t}").fetchone()[0]
                for t in ExportService.SENSITIVE_TABLES}
            integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            conn.close()
        if any(counts.values()):
            raise ValueError(f"bundle DB still contains sensitive rows: {counts}")
        if integrity != "ok":
            raise ValueError("bundle DB integrity_check failed")
        return {"installed_to": str(dest), "db_path": str(db_path),
                "files": len(manifest["files"]),
                "schema_version": manifest["schema_version"],
                "owner_setup_required": True}
