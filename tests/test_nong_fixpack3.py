"""Fix Pack 3 (Nong): vault fail-closed permissions/symlinks and
pain_fit domain [0,100] finite numeric only."""
import math
import os
import stat

import pytest

from app import flow
from app.automation import PolicyEngine
from app.engine import ResearchSystem
from app.session_vault import ProviderSessionManager, VaultError


def _manager(tmp_path):
    system = ResearchSystem.from_data_dir(tmp_path)
    return system, system.adapter.db_path


def test_vault_dir_chmod_failure_fails_closed(tmp_path, monkeypatch):
    _, db = _manager(tmp_path)
    real_chmod = os.chmod

    def fail_dir(path, mode, *a, **kw):
        if str(path) == str(db.parent):
            raise PermissionError("no chmod")
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", fail_dir)
    with pytest.raises(VaultError, match="directory permissions"):
        ProviderSessionManager(db)


def test_vault_key_chmod_failure_fails_closed(tmp_path, monkeypatch):
    _, db = _manager(tmp_path)
    ProviderSessionManager(db)  # creates key
    key = db.parent / ".vault_key"
    real_chmod = os.chmod

    def fail_key(path, mode, *a, **kw):
        if str(path) == str(key):
            raise PermissionError("no chmod")
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", fail_key)
    with pytest.raises(VaultError, match="key permissions"):
        ProviderSessionManager(db)


def test_vault_permissions_verified_after_chmod(tmp_path, monkeypatch):
    _, db = _manager(tmp_path)
    os.chmod(db.parent, 0o755)
    monkeypatch.setattr(os, "chmod", lambda *a, **kw: None)  # no-op chmod
    with pytest.raises(VaultError, match="directory permissions too open"):
        ProviderSessionManager(db)


def test_vault_key_permissions_verified_after_chmod(tmp_path, monkeypatch):
    _, db = _manager(tmp_path)
    ProviderSessionManager(db)
    key = db.parent / ".vault_key"
    os.chmod(key, 0o644)
    real_chmod = os.chmod

    def noop_key(path, mode, *a, **kw):
        if str(path) == str(key):
            return None
        return real_chmod(path, mode, *a, **kw)

    monkeypatch.setattr(os, "chmod", noop_key)
    with pytest.raises(VaultError, match="key file permissions too open"):
        ProviderSessionManager(db)


def test_vault_rejects_symlink_dir_and_key(tmp_path):
    _, db = _manager(tmp_path)
    real_dir = tmp_path / "real"
    real_dir.mkdir()
    link_dir = tmp_path / "linkdir"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    with pytest.raises(VaultError, match="not a real directory"):
        ProviderSessionManager(db, vault_key_path=link_dir / ".vault_key")

    target = tmp_path / "elsewhere_key"
    target.write_text("x")
    key_link = tmp_path / "vault" / ".vault_key"
    key_link.parent.mkdir()
    key_link.symlink_to(target)
    with pytest.raises(VaultError, match="not a regular file"):
        ProviderSessionManager(db, vault_key_path=key_link)


def test_vault_modes_exact(tmp_path):
    _, db = _manager(tmp_path)
    ProviderSessionManager(db)
    assert stat.S_IMODE(db.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE((db.parent / ".vault_key").stat().st_mode) == 0o600


INVALID_PAIN = [-1, 100.1, 9999, math.nan, math.inf, -math.inf,
                True, False, "85", "high", [], {}]


@pytest.mark.parametrize("pain_fit", INVALID_PAIN)
def test_pain_fit_domain_flow(pain_fit):
    assert flow.valid_pain_fit(pain_fit) is None
    assert flow.pain_match_status(pain_fit) == "UNKNOWN"
    metrics = flow.product_metrics({
        "name": "x", "price": 100000, "commission_rate": 15,
        "purchase_count": 9000, "rating": 4.9, "review_count": 900,
        "shop": "S", "episode_fit": 90, "pain_fit": pain_fit,
        "data_origin": "real", "evidence_status": "VERIFIED"})
    assert metrics["pain_fit"] is None
    assert metrics["pain_match_status"] == "UNKNOWN"
    assert "pain_fit" in metrics["missing_fields"]
    scored = flow.score_product(metrics)
    assert scored["win_score"] is None
    assert scored["win_score_status"] == "INCOMPLETE"
    assert not scored["auto_filter_eligible"]
    assert scored["pain_guard"] == "pain_fit_invalid:UNKNOWN_blocked"


@pytest.mark.parametrize("pain_fit", INVALID_PAIN)
def test_pain_fit_domain_automation_gate(pain_fit):
    snapshot = {"pain_fit": pain_fit, "pain_match_status": "MATCH"}
    blocked, reason, _ = PolicyEngine._pain_gate(snapshot, [])
    assert blocked
    assert reason == "pain_fit_invalid:UNKNOWN_blocked"


@pytest.mark.parametrize("pain_fit,status", [(0, "MISMATCH"), (69.9, "MISMATCH"),
                                              (70, "MATCH"), (100, "MATCH")])
def test_pain_fit_domain_boundaries(pain_fit, status):
    assert flow.valid_pain_fit(pain_fit) == pain_fit
    assert flow.pain_match_status(pain_fit) == status
