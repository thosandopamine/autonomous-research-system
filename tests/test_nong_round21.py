"""Nong round-2.1 findings: bundle import path traversal (P1),
login rate limit/lockout (P2), stale-.venv dependency sync in
run.sh/run.bat (P2), GitHub Actions CI running pytest on push."""
import hashlib
import io
import json
import sqlite3
import sys
import zipfile
from pathlib import Path

import pytest

from app.auth import AuthError, LoginLockedError, OwnerAuth
from app.engine import ResearchSystem
from app.export_service import ExportService, safe_bundle_target

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import sync_deps  # noqa: E402


# -- P1: bundle import path traversal ------------------------------------

def _bundle_with(entries: dict[str, bytes]) -> bytes:
    manifest = {
        "schema_version": 4,
        "files": [{"path": name, "size_bytes": len(data),
                   "sha256": hashlib.sha256(data).hexdigest()}
                  for name, data in entries.items()],
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, data in entries.items():
            if name:  # zipfile on some Python versions rejects empty names
                zf.writestr(name, data)
        zf.writestr("manifest.json", json.dumps(manifest))
    return buf.getvalue()


@pytest.mark.parametrize("evil", [
    "../outside.txt",
    "../new-home-evil/file",
    "a/../../outside.txt",
    "..\\outside.txt",
    "C:\\outside.txt",
    "//server/share/file",
    "",
    ".",
    "manifest.json",
])
def test_import_bundle_rejects_traversal(tmp_path, evil):
    dest = tmp_path / "new-home"
    bundle = _bundle_with({"ok.txt": b"fine", evil: b"pwned"})
    with pytest.raises(ValueError, match="unsafe bundle path"):
        ExportService.import_bundle(bundle, dest)
    # Nothing written at all (validate-before-write), nothing escaped.
    assert not (tmp_path / "outside.txt").exists()
    assert not (tmp_path / "new-home-evil").exists()
    assert not dest.exists() or not any(dest.rglob("*"))


def test_import_bundle_rejects_absolute_path(tmp_path):
    dest = tmp_path / "new-home"
    absolute = str(tmp_path / "abs-outside.txt")
    bundle = _bundle_with({absolute: b"pwned"})
    with pytest.raises(ValueError, match="unsafe bundle path"):
        ExportService.import_bundle(bundle, dest)
    assert not (tmp_path / "abs-outside.txt").exists()


def test_safe_bundle_target_valid_paths(tmp_path):
    dest = tmp_path / "new-home"
    assert safe_bundle_target(dest, "app/main.py") == \
        (dest / "app" / "main.py").resolve()
    assert safe_bundle_target(dest, "./run.sh") == \
        (dest / "run.sh").resolve()
    # Sibling-prefix escape the old startswith() check allowed.
    with pytest.raises(ValueError, match="unsafe bundle path"):
        safe_bundle_target(dest, "../new-home-evil/file")
    # Symlink inside dest pointing outside is also refused.
    dest.mkdir()
    (dest / "link").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="unsafe bundle path"):
        safe_bundle_target(dest, "link/escape.txt")


def test_import_bundle_valid_nested_paths(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path / "data")
    system.start_from_keyword("Traversal regression")
    bundle = ExportService(system.adapter.db_path).export_bundle()
    installed = ExportService.import_bundle(bundle, tmp_path / "new-home")
    assert installed["owner_setup_required"]
    assert (tmp_path / "new-home" / "app" / "main.py").exists()
    assert (tmp_path / "new-home" / "scripts" / "sync_deps.py").exists()
    assert (tmp_path / "new-home" / ".github" / "workflows"
            / "ci.yml").exists()
    # Login throttle state never leaves in a bundle.
    conn = sqlite3.connect(tmp_path / "new-home" / "data" / "app.sqlite3")
    assert conn.execute("SELECT COUNT(*) FROM owner_login_throttle"
                        ).fetchone()[0] == 0
    conn.close()


def test_schema_v3_database_migrates_to_v4(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path / "data")
    db = system.adapter.db_path
    system.close_storage()
    conn = sqlite3.connect(db)  # simulate a pre-v4 database
    conn.execute("DROP TABLE owner_login_throttle")
    conn.execute("DELETE FROM schema_migrations WHERE version IN (4,5)")
    conn.execute("INSERT OR IGNORE INTO schema_migrations VALUES "
                 "(3, 'old-checksum', '2026-12-19')")
    conn.commit(); conn.close()
    migrated = ResearchSystem.from_data_dir(tmp_path / "data")
    assert migrated.adapter.health_check()["schema_version"] == 5
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT name FROM sqlite_master WHERE "
                        "name='owner_login_throttle'").fetchone()
    conn.close()
    # Pre-migration backup was taken before upgrading.
    assert list((tmp_path / "data" / "backups").glob(
        "pre-migration-v3-to-v5-*.sqlite3"))


# -- P2: login rate limit / lockout ---------------------------------------

@pytest.fixture()
def auth(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path / "data")
    owner = OwnerAuth(system.adapter.db_path, max_login_failures=5,
                      login_window_seconds=900, login_lockout_seconds=900)
    owner.setup_owner("kao", "mat-khau-dai")
    return owner


def _fail(auth, n, username="kao", ip=""):
    for _ in range(n):
        with pytest.raises(AuthError):
            auth.login(username, "sai-mat-khau", client_ip=ip)


def test_login_lockout_after_max_failures(auth):
    _fail(auth, 4)
    # Still allowed below the limit; success clears the counter.
    assert auth.login("kao", "mat-khau-dai")["username"] == "kao"
    _fail(auth, 5)
    # Locked: even the correct password is refused, with retry hint.
    with pytest.raises(LoginLockedError) as exc:
        auth.login("kao", "mat-khau-dai")
    assert 0 < exc.value.retry_after_seconds <= 900
    # Lockout expiry (simulated) lets the owner back in and clears state.
    conn = sqlite3.connect(auth.db_path)
    conn.execute("UPDATE owner_login_throttle SET locked_until="
                 "'2000-01-01T00:00:00+00:00'")
    conn.commit(); conn.close()
    assert auth.login("kao", "mat-khau-dai")["username"] == "kao"
    conn = sqlite3.connect(auth.db_path)
    assert conn.execute("SELECT COUNT(*) FROM owner_login_throttle"
                        ).fetchone()[0] == 0
    conn.close()


def test_login_lockout_by_ip_and_unknown_user(auth):
    # Rotating usernames from one IP still locks that IP.
    for i in range(5):
        with pytest.raises(AuthError):
            auth.login(f"user{i}", "sai", client_ip="203.0.113.7")
    with pytest.raises(LoginLockedError):
        auth.login("kao", "mat-khau-dai", client_ip="203.0.113.7")
    # A different IP is unaffected.
    assert auth.login("kao", "mat-khau-dai",
                      client_ip="198.51.100.9")["username"] == "kao"


# -- P2: stale .venv dependency sync ---------------------------------------

def _fake_runner(calls):
    def run(cmd, check=False):
        calls.append(cmd)
        if "-m" in cmd and "venv" in cmd:  # simulate venv creation
            root = Path(cmd[-1]).parent
            python = sync_deps.venv_python(root)
            python.parent.mkdir(parents=True, exist_ok=True)
            python.write_text("")
        return None
    return run


def test_sync_deps_installs_when_lock_changed(tmp_path):
    (tmp_path / "requirements.lock").write_text("fastapi==1\n")
    python = sync_deps.venv_python(tmp_path)
    python.parent.mkdir(parents=True)
    python.write_text("")
    calls = []
    # No stamp (pre-existing stale .venv): installs and stamps.
    assert sync_deps.sync(tmp_path, runner=_fake_runner(calls)) == "installed"
    assert any("pip" in c for c in calls)
    assert sync_deps.read_stamp(tmp_path) == sync_deps.lock_hash(tmp_path)
    # Unchanged lock: no reinstall.
    calls.clear()
    assert sync_deps.sync(tmp_path, runner=_fake_runner(calls)) == "up-to-date"
    assert calls == []
    # Lock changed: reinstalls.
    (tmp_path / "requirements.lock").write_text("fastapi==2\n")
    assert sync_deps.sync(tmp_path, runner=_fake_runner(calls)) == "installed"
    assert sync_deps.read_stamp(tmp_path) == sync_deps.lock_hash(tmp_path)


def test_sync_deps_creates_venv_and_failed_install_not_stamped(tmp_path):
    (tmp_path / "requirements.lock").write_text("fastapi==1\n")
    calls = []
    assert sync_deps.sync(tmp_path, runner=_fake_runner(calls)) == \
        "created+installed"
    assert any("venv" in c for c in calls)
    # Failed pip install raises and leaves the stamp stale for retry.
    (tmp_path / "requirements.lock").write_text("fastapi==2\n")
    def failing(cmd, check=False):
        raise RuntimeError("pip failed")
    with pytest.raises(RuntimeError):
        sync_deps.sync(tmp_path, runner=failing)
    assert sync_deps.needs_install(tmp_path)


def test_runners_sync_dependencies():
    for name in ("run.sh", "run.bat"):
        text = (ROOT / name).read_text()
        assert "sync_deps.py" in text, name
        # Old behaviour (install only when .venv missing) is gone.
        assert "pip install" not in text, name


# -- CI workflow -------------------------------------------------------------

def test_ci_workflow_runs_pytest_on_push():
    text = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
    assert "push:" in text
    assert "actions/checkout@" in text
    assert "actions/setup-python@" in text
    assert "pip install -r requirements.lock" in text
    assert "pytest" in text
