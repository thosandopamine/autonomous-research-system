"""Sync .venv dependencies with requirements.lock.

Run by run.sh / run.bat before starting the app, so an existing but
stale .venv (created from an older lock file) is updated instead of
silently running with old package versions:

- creates .venv if its interpreter is missing/broken
- hashes requirements.lock (SHA-256) and compares with the stamp
  .venv/.ars-requirements.sha256 written after the last successful
  install
- runs pip install -r requirements.lock only when the hash differs
  (or no stamp exists), then rewrites the stamp on success only
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
from pathlib import Path

STAMP_NAME = ".ars-requirements.sha256"


def venv_python(root: Path) -> Path:
    if sys.platform.startswith("win"):
        return root / ".venv" / "Scripts" / "python.exe"
    return root / ".venv" / "bin" / "python"


def lock_hash(root: Path) -> str:
    return hashlib.sha256(
        (root / "requirements.lock").read_bytes()).hexdigest()


def stamp_path(root: Path) -> Path:
    return root / ".venv" / STAMP_NAME


def read_stamp(root: Path) -> str:
    try:
        return stamp_path(root).read_text().strip()
    except OSError:
        return ""


def needs_install(root: Path) -> bool:
    return read_stamp(root) != lock_hash(root)


def sync(root: Path, runner=subprocess.run) -> str:
    """Ensure .venv exists and matches requirements.lock.

    Returns 'created+installed', 'installed' or 'up-to-date'.
    """
    root = Path(root)
    python = venv_python(root)
    created = False
    if not python.exists():
        runner([sys.executable, "-m", "venv", "--clear",
                str(root / ".venv")], check=True)
        created = True
    if needs_install(root):
        runner([str(python), "-m", "pip", "install", "-r",
                str(root / "requirements.lock")], check=True)
        # Stamp only after a successful install: a failed install
        # must be retried on the next launch, not marked current.
        stamp_path(root).write_text(lock_hash(root) + "\n")
        return "created+installed" if created else "installed"
    return "up-to-date"


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    status = sync(root)
    print(f"Dependencies: {status} (requirements.lock "
          f"sha256={lock_hash(root)[:12]}…)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
