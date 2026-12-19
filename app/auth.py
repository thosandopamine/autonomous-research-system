"""Local owner authentication for the single-user app.

Authorization of automation policies (and other sensitive actions) must
prove Káo's identity: a scrypt password hash set up once by the owner,
server-side sessions (token stored hashed), and a CSRF double-submit
token bound to the session. No identity is ever hardcoded.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

SESSION_TTL_HOURS = 12


class Principal:
    """Authenticated owner identity. Only OwnerAuth creates valid ones;
    authorization services verify the session still exists in the DB,
    so a free-form username string can never impersonate the owner."""

    def __init__(self, username: str, session_token_hash: str,
                 auth_method: str = "owner_session"):
        self.username = username
        self.session_token_hash = session_token_hash
        self.auth_method = auth_method

    def __repr__(self):
        return f"Principal({self.username!r}, {self.auth_method!r})"


class AuthError(Exception):
    pass


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class OwnerAuth:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)

    def _conn(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def is_setup(self) -> bool:
        conn = self._conn()
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM owner_credentials").fetchone()[0] > 0
        finally:
            conn.close()

    def setup_owner(self, username: str, password: str) -> None:
        username = (username or "").strip()
        if not username or len(password or "") < 8:
            raise AuthError("username required, password at least 8 characters")
        if self.is_setup():
            raise AuthError("owner already set up; log in instead")
        salt = os.urandom(16)
        digest = hashlib.scrypt(password.encode(), salt=salt,
                                n=2**14, r=8, p=1)
        conn = self._conn()
        try:
            conn.execute(
                "INSERT INTO owner_credentials (id, username, salt_hex, "
                "password_hash_hex, created_at) VALUES (1,?,?,?,?)",
                (username, salt.hex(), digest.hex(),
                 datetime.now(timezone.utc).isoformat()))
            conn.commit()
        finally:
            conn.close()

    def login(self, username: str, password: str) -> dict:
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM owner_credentials WHERE username=?",
                ((username or "").strip(),)).fetchone()
            if row is None:
                raise AuthError("invalid username or password")
            digest = hashlib.scrypt(
                (password or "").encode(),
                salt=bytes.fromhex(row["salt_hex"]), n=2**14, r=8, p=1)
            if not hmac.compare_digest(digest.hex(), row["password_hash_hex"]):
                raise AuthError("invalid username or password")
            session_token = secrets.token_urlsafe(32)
            csrf_token = secrets.token_urlsafe(32)
            expires = datetime.now(timezone.utc) + timedelta(
                hours=SESSION_TTL_HOURS)
            conn.execute(
                "INSERT INTO owner_sessions (token_hash, username, "
                "csrf_hash, expires_at, created_at) VALUES (?,?,?,?,?)",
                (_hash_token(session_token), row["username"],
                 _hash_token(csrf_token), expires.isoformat(),
                 datetime.now(timezone.utc).isoformat()))
            conn.commit()
            return {"username": row["username"],
                    "session_token": session_token, "csrf_token": csrf_token,
                    "expires_at": expires.isoformat()}
        finally:
            conn.close()

    def authenticate_principal(self, session_token: str | None,
                               csrf_token: str | None = None,
                               require_csrf: bool = False) -> Principal:
        """Return the authenticated Principal or raise AuthError."""
        if not session_token:
            raise AuthError("login required")
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM owner_sessions WHERE token_hash=?",
                (_hash_token(session_token),)).fetchone()
            if row is None:
                raise AuthError("invalid session")
            if datetime.fromisoformat(row["expires_at"]) < \
                    datetime.now(timezone.utc):
                conn.execute("DELETE FROM owner_sessions WHERE token_hash=?",
                             (_hash_token(session_token),))
                conn.commit()
                raise AuthError("session expired; log in again")
            if require_csrf:
                if not csrf_token or not hmac.compare_digest(
                        _hash_token(csrf_token), row["csrf_hash"]):
                    raise AuthError("CSRF token missing or invalid")
            return Principal(row["username"], _hash_token(session_token))
        finally:
            conn.close()

    def authenticate(self, session_token: str | None,
                     csrf_token: str | None = None,
                     require_csrf: bool = False) -> str:
        return self.authenticate_principal(
            session_token, csrf_token, require_csrf).username

    def verify_principal(self, principal) -> Principal:
        """Re-verify a Principal against the live session table."""
        if not isinstance(principal, Principal):
            raise AuthError(
                "authorization requires an authenticated Principal "
                "from OwnerAuth, not a free-form username")
        conn = self._conn()
        try:
            row = conn.execute(
                "SELECT * FROM owner_sessions WHERE token_hash=?",
                (principal.session_token_hash,)).fetchone()
            if row is None or row["username"] != principal.username:
                raise AuthError("principal session is not valid")
            if datetime.fromisoformat(row["expires_at"]) < \
                    datetime.now(timezone.utc):
                raise AuthError("principal session expired")
            return principal
        finally:
            conn.close()

    def revoke_all_sessions(self) -> None:
        conn = self._conn()
        try:
            conn.execute("DELETE FROM owner_sessions")
            conn.commit()
        finally:
            conn.close()

    def logout(self, session_token: str | None) -> None:
        if not session_token:
            return
        conn = self._conn()
        try:
            conn.execute("DELETE FROM owner_sessions WHERE token_hash=?",
                         (_hash_token(session_token),))
            conn.commit()
        finally:
            conn.close()
