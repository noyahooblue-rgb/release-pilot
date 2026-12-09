"""Local account management, RBAC roles (operator / approver / admin), and sessions (P1-03)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pilot.core.audit import AuditLogger, utc_now_iso
from pilot.core.db import Database
from pilot.core.sanitize import SESSION_TOKEN_PREFIX, SecretRedactor

VALID_ROLES = frozenset({"operator", "approver", "admin"})
SESSION_TTL_HOURS = 12


@dataclass(frozen=True)
class UserSession:
    username: str
    role: str
    expires_at: str


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000)
    return dk.hex()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class AuthManager:
    """Manages local users, salted PBKDF2 password hashes, and hashed session cookies."""

    def __init__(self, db: Database, redactor: SecretRedactor, audit: AuditLogger) -> None:
        self._db = db
        self._redactor = redactor
        self._audit = audit

    def ensure_initial_admin(self, username: str = "admin") -> str | None:
        """Create initial admin with one-time random password if no users exist yet."""
        with self._db.read() as conn:
            row = conn.execute("SELECT COUNT(1) AS cnt FROM users").fetchone()
            if row is not None and int(row["cnt"]) > 0:
                return None
        one_time_pw = secrets.token_urlsafe(14)
        self.create_user(username=username, password=one_time_pw, role="admin")
        return one_time_pw

    def create_user(self, *, username: str, password: str, role: str) -> None:
        uname = username.strip()
        if not uname:
            raise ValueError("username must not be empty")
        if role not in VALID_ROLES:
            raise ValueError(f"invalid role: {role}")
        if len(password) < 6:
            raise ValueError("password too short")
        self._redactor.register_secret(password)
        salt = secrets.token_hex(16)
        pw_hash = _hash_password(password, salt)
        now = utc_now_iso()
        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO users (username, role, password_hash, salt, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (uname, role, pw_hash, salt, now, now),
            )

    def authenticate(self, *, username: str, password: str) -> tuple[str, UserSession] | None:
        uname = username.strip()
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT username, role, password_hash, salt FROM users WHERE username = ?",
                (uname,),
            ).fetchone()
        if row is None:
            self._audit.record("login", actor=uname or "anonymous", action="login_failed", status_code=401)
            return None

        expected = str(row["password_hash"])
        actual = _hash_password(password, str(row["salt"]))
        if not hmac.compare_digest(expected, actual):
            self._audit.record("login", actor=uname, action="login_failed", status_code=401)
            return None

        # Recognised by its prefix in the redactor: no per-session registration.
        raw_token = SESSION_TOKEN_PREFIX + secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)
        now = datetime.now(UTC)
        expires = (now + timedelta(hours=SESSION_TTL_HOURS)).isoformat(timespec="milliseconds")
        role = str(row["role"])

        with self._db.transaction() as conn:
            conn.execute(
                "INSERT INTO sessions (token_hash, username, role, created_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (token_hash, uname, role, now.isoformat(timespec="milliseconds"), expires),
            )
            self._audit.record("login", actor=uname, action="login_success", status_code=200, conn=conn)

        return raw_token, UserSession(username=uname, role=role, expires_at=expires)

    def get_session(self, raw_token: str | None) -> UserSession | None:
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token)
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT username, role, expires_at FROM sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        exp = datetime.fromisoformat(str(row["expires_at"]))
        if exp <= datetime.now(UTC):
            return None
        return UserSession(username=str(row["username"]), role=str(row["role"]), expires_at=str(row["expires_at"]))

    @staticmethod
    def can_approve(role: str) -> bool:
        return role in {"approver", "admin"}

    @staticmethod
    def can_manage_credentials(role: str) -> bool:
        return role == "admin"
