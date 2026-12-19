"""Provider session manager + encrypted internal vault (Nong P0).

Official-mechanism reality check (documented in UI/docs, never faked):
- Claude: the official programmatic route is the Anthropic API with an
  API key. There is no public OAuth/OIDC flow that lets a third-party
  local app own/refresh a claude.ai web session; the browser login
  session belongs to the browser.
- Muse: no public OAuth/OIDC/API-key flow is documented for a
  third-party local app to manage a user's Muse session either.
So this app NEVER simulates CONNECTED from a self-marked checkbox.
What it does provide is a real session manager for tokens obtained
through an official flow (e.g. an API token the user provisions):
tokens are encrypted at rest in an internal vault, isolated per local
user + provider, refresh/revoke/logout are explicit, and expiry or a
missing official refresher fails closed to REAUTH_REQUIRED.
Passwords are never accepted, stored, or logged.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

from .models import now_iso

PROVIDERS = ("muse", "claude")
STATUSES = ("NOT_CONNECTED", "AUTH_PENDING", "CONNECTED", "REFRESHING",
            "REAUTH_REQUIRED", "REVOKED", "CONNECTION_ERROR")

OFFICIAL_MECHANISM = {
    "claude": {
        "official_route": "anthropic_api_key",
        "app_managed_web_session": False,
        "limitation": "Claude không cấp OAuth/OIDC công khai để app local "
                      "quản lý phiên claude.ai; đường chính thức là API key. "
                      "Đăng nhập trình duyệt thuộc về trình duyệt, app không "
                      "giả lập CONNECTED.",
    },
    "muse": {
        "official_route": "browser_login_only",
        "app_managed_web_session": False,
        "limitation": "Muse chưa công bố OAuth/OIDC/API-key cho app bên "
                      "thứ ba quản lý phiên người dùng; app chỉ mở trang "
                      "đăng nhập chính thức và không giả lập CONNECTED.",
    },
}


class VaultError(Exception):
    pass


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text.encode())


class _Cipher:
    """Fernet (AES-128-CBC + HMAC-SHA256, cryptography library).

    Key material lives in a 0600 key file in a 0700 vault directory
    beside the DB, never in DB/bundle/export/log. Legacy v1 blobs
    (pre-Fernet encrypt-then-MAC) remain decryptable for migration;
    new writes are always v2 Fernet tokens.
    """

    @staticmethod
    def _secure_dir(path: Path) -> None:
        """Fail closed: vault dir must be a real (non-symlink) dir
        owned by us with mode exactly 0700 after chmod."""
        try:
            st = path.lstat()
        except FileNotFoundError:
            path.mkdir(parents=True)
            st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise VaultError("vault directory is not a real directory")
        try:
            os.chmod(path, 0o700)
        except OSError as exc:
            raise VaultError(
                "vault directory permissions cannot be secured") from exc
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise VaultError("vault directory changed during setup")
        if stat.S_IMODE(st.st_mode) != 0o700:
            raise VaultError("vault directory permissions too open")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise VaultError("vault directory not owned by current user")

    @staticmethod
    def _secure_key_file(path: Path) -> None:
        """Fail closed: key must be a real regular file, mode 0600."""
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise VaultError("vault key is not a regular file")
        try:
            os.chmod(path, 0o600)
        except OSError as exc:
            raise VaultError(
                "vault key permissions cannot be secured") from exc
        st = path.lstat()
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            raise VaultError("vault key changed during setup")
        if stat.S_IMODE(st.st_mode) != 0o600:
            raise VaultError("vault key file permissions too open")
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            raise VaultError("vault key not owned by current user")

    def __init__(self, key_path: Path):
        self.key_path = Path(key_path)
        self._secure_dir(self.key_path.parent)
        if self.key_path.is_symlink() or self.key_path.exists():
            self._secure_key_file(self.key_path)
            raw = self.key_path.read_bytes().strip()
            try:
                self._fernet = Fernet(raw)
                self._legacy_key = None
            except Exception:
                # Legacy raw 32-byte key: keep for v1 decrypt, derive a
                # Fernet key from it so new writes are Fernet.
                legacy = _unb64(raw.decode())
                if len(legacy) != 32:
                    raise VaultError("vault key file corrupt")
                self._legacy_key = legacy
                self._fernet = Fernet(base64.urlsafe_b64encode(
                    hmac.new(legacy, b"ars-vault-fernet",
                             hashlib.sha256).digest()))
        else:
            key = Fernet.generate_key()
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            fd = os.open(self.key_path, flags, 0o600)
            try:
                os.write(fd, key)
                os.fchmod(fd, 0o600)
                if stat.S_IMODE(os.fstat(fd).st_mode) != 0o600:
                    raise VaultError("vault key file permissions too open")
                os.fsync(fd)
            finally:
                os.close(fd)
            self._secure_key_file(self.key_path)
            self._fernet = Fernet(key)
            self._legacy_key = None

    def encrypt(self, plaintext: str) -> str:
        if not plaintext:
            return ""
        return "v2:" + self._fernet.encrypt(plaintext.encode()).decode()

    def decrypt(self, blob: str) -> str:
        if not blob:
            return ""
        if blob.startswith("v2:"):
            try:
                return self._fernet.decrypt(blob[3:].encode()).decode()
            except InvalidToken as exc:
                raise VaultError("vault blob tampered or wrong key") from exc
        if blob.startswith("v1:") and self._legacy_key is not None:
            enc = hmac.new(self._legacy_key, b"ars-vault-enc",
                           hashlib.sha256).digest()
            mac = hmac.new(self._legacy_key, b"ars-vault-mac",
                           hashlib.sha256).digest()
            raw = _unb64(blob[3:])
            nonce, tag, cipher = raw[:16], raw[16:48], raw[48:]
            expected = hmac.new(mac, nonce + cipher, hashlib.sha256).digest()
            if not hmac.compare_digest(tag, expected):
                raise VaultError("vault blob tampered or wrong key")
            stream, counter = b"", 0
            while len(stream) < len(cipher):
                stream += hmac.new(enc, nonce + counter.to_bytes(4, "big"),
                                   hashlib.sha256).digest()
                counter += 1
            return bytes(a ^ b for a, b in zip(cipher, stream)).decode()
        raise VaultError("unknown vault blob version")


class _VerifiedGrant:
    """Internal proof tokens came from an official auth flow.

    Only complete_official_auth()/provision_api_key()/refresh() can
    mint one (module-private constructor token); arbitrary callers
    cannot store a token and self-mark CONNECTED.
    """
    _TOKEN = object()

    def __init__(self, token, method: str):
        if token is not _VerifiedGrant._TOKEN:
            raise VaultError("tokens are accepted only via official auth")
        self.method = method


class ProviderSessionManager:
    """Persistent per-user provider sessions in the encrypted vault.

    refresher/revoker are injectable official-flow callables:
    refresher(refresh_token) -> {access_token, refresh_token?, expires_at}
    revoker(access_token) -> None. Without an official refresher an
    expired session becomes REAUTH_REQUIRED (fail closed, honest).
    """

    def __init__(self, db_path: str | Path, vault_key_path: str | Path | None = None,
                 refresher=None, revoker=None):
        self.db_path = Path(db_path)
        self.cipher = _Cipher(Path(vault_key_path) if vault_key_path
                              else self.db_path.parent / ".vault_key")
        self.refresher = refresher
        self.revoker = revoker

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    @staticmethod
    def _check(user_id: str, provider: str) -> None:
        if not (user_id or "").strip():
            raise VaultError("user_id required (session isolation)")
        if provider not in PROVIDERS:
            raise VaultError(f"unknown provider {provider!r}")

    def complete_official_auth(self, user_id: str, provider: str, *,
                               verifier, account_label: str = "") -> dict:
        """Complete an OFFICIAL auth flow and store its tokens.

        ``verifier`` is the provider-flow callable (OAuth callback
        exchange / official token endpoint) returning
        {access_token, refresh_token?, expires_at?, scopes?,
        account_label?}. Without a verifier result there is no
        session and never a self-marked CONNECTED. Muse/Claude web
        login has no such public flow for local apps today, so the UI
        states that limit instead of faking it.
        """
        self._check(user_id, provider)
        if not callable(verifier):
            raise VaultError(
                "official auth verifier required; arbitrary tokens are "
                "not accepted")
        try:
            grant = verifier()
        except Exception as exc:
            raise VaultError(f"official auth failed: {type(exc).__name__}") from exc
        if not grant or not grant.get("access_token"):
            raise VaultError("official auth returned no access token")
        return self._store_verified_session(
            _VerifiedGrant(_VerifiedGrant._TOKEN, "official_auth"),
            user_id, provider, access_token=grant["access_token"],
            refresh_token=grant.get("refresh_token", ""),
            expires_at=grant.get("expires_at", ""),
            account_label=grant.get("account_label", account_label),
            scopes=grant.get("scopes"))

    def provision_api_key(self, user_id: str, provider: str, *,
                          api_key: str, validator,
                          account_label: str = "") -> dict:
        """Store an API key ONLY after official validation succeeds
        (e.g. provider API identity check). No validator, no session."""
        self._check(user_id, provider)
        if not api_key or not callable(validator):
            raise VaultError("api key + official validator required")
        try:
            ok = validator(api_key)
        except Exception as exc:
            raise VaultError(
                f"api key validation failed: {type(exc).__name__}") from exc
        if not ok:
            raise VaultError("api key rejected by official validation")
        return self._store_verified_session(
            _VerifiedGrant(_VerifiedGrant._TOKEN, "api_key_validated"),
            user_id, provider, access_token=api_key,
            account_label=account_label, scopes=["api"])

    def store_session(self, *args, **kwargs):
        raise VaultError(
            "store_session removed: tokens are accepted only via "
            "complete_official_auth() or provision_api_key()")

    def _store_verified_session(self, grant: _VerifiedGrant,
                                user_id: str, provider: str, *,
                                access_token: str, refresh_token: str = "",
                                expires_at: str = "", account_label: str = "",
                                scopes: list | None = None) -> dict:
        if not isinstance(grant, _VerifiedGrant):
            raise VaultError("tokens are accepted only via official auth")
        self._check(user_id, provider)
        if not access_token:
            raise VaultError("access_token required")
        if "password" in (account_label or "").lower():
            raise VaultError("passwords are never stored")
        now = now_iso()
        conn = self._conn()
        try:
            conn.execute(
                """INSERT INTO provider_sessions (user_id, provider, status,
                   account_label, access_token_enc, refresh_token_enc,
                   expires_at, scopes_json, created_at, updated_at)
                   VALUES (?,?, 'CONNECTED', ?,?,?,?,?,?,?)
                   ON CONFLICT(user_id, provider) DO UPDATE SET
                   status='CONNECTED',
                   account_label=excluded.account_label,
                   access_token_enc=excluded.access_token_enc,
                   refresh_token_enc=excluded.refresh_token_enc,
                   expires_at=excluded.expires_at,
                   scopes_json=excluded.scopes_json,
                   updated_at=excluded.updated_at""",
                (user_id, provider, account_label[:80],
                 self.cipher.encrypt(access_token),
                 self.cipher.encrypt(refresh_token), expires_at,
                 json.dumps(scopes or []), now, now))
            conn.commit()
        finally:
            conn.close()
        return self.status(user_id, provider)

    def _row(self, user_id: str, provider: str):
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT * FROM provider_sessions WHERE user_id=? AND provider=?",
                (user_id, provider)).fetchone()
        finally:
            conn.close()

    def _set_status(self, user_id, provider, status, clear_tokens=False):
        conn = self._conn()
        try:
            if clear_tokens:
                conn.execute(
                    "UPDATE provider_sessions SET status=?, "
                    "access_token_enc='', refresh_token_enc='', updated_at=? "
                    "WHERE user_id=? AND provider=?",
                    (status, now_iso(), user_id, provider))
            else:
                conn.execute(
                    "UPDATE provider_sessions SET status=?, updated_at=? "
                    "WHERE user_id=? AND provider=?",
                    (status, now_iso(), user_id, provider))
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _expired(expires_at: str) -> bool:
        if not expires_at:
            return False
        try:
            moment = datetime.fromisoformat(expires_at)
        except ValueError:
            return True
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return datetime.now(timezone.utc) >= moment

    def status(self, user_id: str, provider: str) -> dict:
        """Public status: never includes tokens. Expired + no official
        refresher => REAUTH_REQUIRED, never a faked CONNECTED."""
        self._check(user_id, provider)
        row = self._row(user_id, provider)
        base = {"user_id": user_id, "provider": provider,
                "official_mechanism": OFFICIAL_MECHANISM[provider]}
        if row is None:
            return {**base, "status": "NOT_CONNECTED", "account_label": "",
                    "expires_at": "", "scopes": []}
        status = row["status"]
        if status == "CONNECTED" and self._expired(row["expires_at"]):
            status = "REAUTH_REQUIRED"
            self._set_status(user_id, provider, status)
        return {**base, "status": status,
                "account_label": row["account_label"],
                "expires_at": row["expires_at"],
                "scopes": json.loads(row["scopes_json"] or "[]")}

    def get_access_token(self, user_id: str, provider: str) -> str | None:
        """Decrypt for use; refresh first when expired and an official
        refresher exists. Returns None when re-auth is required."""
        self._check(user_id, provider)
        row = self._row(user_id, provider)
        if row is None or row["status"] in ("REVOKED", "NOT_CONNECTED"):
            return None
        if self._expired(row["expires_at"]):
            if not self.refresh(user_id, provider):
                return None
            row = self._row(user_id, provider)
        return self.cipher.decrypt(row["access_token_enc"]) or None

    def refresh(self, user_id: str, provider: str) -> bool:
        self._check(user_id, provider)
        row = self._row(user_id, provider)
        if row is None or not row["refresh_token_enc"] or self.refresher is None:
            self._set_status(user_id, provider, "REAUTH_REQUIRED")
            return False
        self._set_status(user_id, provider, "REFRESHING")
        try:
            fresh = self.refresher(self.cipher.decrypt(row["refresh_token_enc"]))
        except Exception:
            # Connection error does not destroy a possibly-valid session.
            self._set_status(user_id, provider, "CONNECTION_ERROR")
            return False
        if not fresh or not fresh.get("access_token"):
            self._set_status(user_id, provider, "REAUTH_REQUIRED")
            return False
        self._store_verified_session(
            _VerifiedGrant(_VerifiedGrant._TOKEN, "official_refresh"),
            user_id, provider, access_token=fresh["access_token"],
            refresh_token=fresh.get("refresh_token")
            or self.cipher.decrypt(row["refresh_token_enc"]),
            expires_at=fresh.get("expires_at", ""),
            account_label=row["account_label"],
            scopes=json.loads(row["scopes_json"] or "[]"))
        return True

    def revoke(self, user_id: str, provider: str) -> dict:
        """Provider-side revoke when supported, then wipe local tokens."""
        self._check(user_id, provider)
        row = self._row(user_id, provider)
        if row is not None and self.revoker is not None \
                and row["access_token_enc"]:
            try:
                self.revoker(self.cipher.decrypt(row["access_token_enc"]))
            except Exception:
                self._set_status(user_id, provider, "CONNECTION_ERROR")
                return self.status(user_id, provider)
        if row is not None:
            self._set_status(user_id, provider, "REVOKED", clear_tokens=True)
        return self.status(user_id, provider)

    def logout(self, user_id: str, provider: str) -> dict:
        """Local logout: wipe tokens; other users/providers untouched."""
        self._check(user_id, provider)
        if self._row(user_id, provider) is not None:
            self._set_status(user_id, provider, "NOT_CONNECTED",
                             clear_tokens=True)
        return self.status(user_id, provider)
