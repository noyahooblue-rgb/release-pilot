"""Local account management, RBAC roles (operator / approver / admin), and sessions (P1-03)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from pilot.core.audit import AuditLogger, utc_now_iso
from pilot.core.db import Database
from pilot.core.helper import end_jobs
from pilot.core.sanitize import SESSION_TOKEN_PREFIX, SecretRedactor

VALID_ROLES = frozenset({"operator", "approver", "admin"})
SESSION_TTL_HOURS = 12

#: Login lockout: this many failures for one (username, source) within the window lock that pair.
LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_MINUTES = 15
LOGIN_LOCK_MINUTES = 15

CSRF_TOKEN_PREFIX = "rpc_"


class LoginLockedError(Exception):
    """Too many failed logins for this (username, source); the caller must not say which part."""


@dataclass(frozen=True)
class UserSession:
    username: str
    role: str
    expires_at: str
    csrf_hash: str = ""

    def csrf_ok(self, presented: str | None) -> bool:
        """Constant-time check of a presented CSRF token against this session's own token."""
        if not presented or not self.csrf_hash:
            return False
        return hmac.compare_digest(self.csrf_hash, _hash_token(presented))


@dataclass(frozen=True)
class LoginResult:
    session_token: str
    csrf_token: str
    session: UserSession


def _hash_password(password: str, salt_hex: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), 120_000)
    return dk.hex()


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# Hashed for unknown users too, so the answer time does not tell whether the user exists.
_DUMMY_SALT = secrets.token_hex(16)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds")


class AuthManager:
    """Manages local users, salted PBKDF2 password hashes, and hashed session cookies."""

    def __init__(self, db: Database, redactor: SecretRedactor, audit: AuditLogger) -> None:
        self._db = db
        self._redactor = redactor
        self._audit = audit
        #: Replaceable in tests.
        self.clock: Callable[[], datetime] = lambda: datetime.now(UTC)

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

    def set_user(self, *, username: str, password: str, role: str, actor: str) -> bool:
        """Create a user, or give an existing one a new password and role. True when created.

        An existing user's sessions, browser helper and lockouts end with the old password.
        """
        uname = username.strip()
        if not uname or role not in VALID_ROLES or len(password) < 6:
            raise ValueError("用户名不能为空，角色须为 operator/approver/admin，密码至少 6 位")
        self._redactor.register_secret(password)
        salt = secrets.token_hex(16)
        now = utc_now_iso()
        with self._db.transaction() as conn:
            known = conn.execute("SELECT role FROM users WHERE username = ?", (uname,)).fetchone()
            if known is not None and known["role"] == "admin" and role != "admin":
                others = conn.execute(
                    "SELECT 1 FROM users WHERE role = 'admin' AND username != ?", (uname,)
                ).fetchone()
                if others is None:
                    raise ValueError("这是最后一个管理员，不能改成别的角色")
            conn.execute(
                "INSERT INTO users (username, role, password_hash, salt, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(username) DO UPDATE SET role = excluded.role, "
                "password_hash = excluded.password_hash, salt = excluded.salt, "
                "updated_at = excluded.updated_at",
                (uname, role, _hash_password(password, salt), salt, now, now),
            )
            conn.execute("DELETE FROM sessions WHERE username = ?", (uname,))
            conn.execute("DELETE FROM login_failures WHERE username = ?", (uname,))
            conn.execute("DELETE FROM helpers WHERE username = ?", (uname,))
            end_jobs(conn, uname, "密码重设过，请重新连接助手", now)
            self._audit.record(
                "credential_change",
                actor=actor,
                action="set_user",
                status_code=200,
                detail={"user": uname, "role": role, "created": known is None},
                conn=conn,
            )
        return known is None

    # --- login lockout -------------------------------------------------------------------

    def is_locked(self, username: str, source: str) -> bool:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT locked_until FROM login_failures WHERE username = ? AND source = ?",
                (username.strip(), source),
            ).fetchone()
        if row is None or not str(row["locked_until"]):
            return False
        return datetime.fromisoformat(str(row["locked_until"])) > self.clock()

    def _note_failure(self, username: str, source: str) -> None:
        now = self.clock()
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT failures, first_failed_at FROM login_failures WHERE username = ? AND source = ?",
                (username, source),
            ).fetchone()
            window_start = now - timedelta(minutes=LOGIN_WINDOW_MINUTES)
            if row is None or datetime.fromisoformat(str(row["first_failed_at"])) < window_start:
                failures, first = 1, now
            else:
                failures, first = int(row["failures"]) + 1, datetime.fromisoformat(str(row["first_failed_at"]))
            locked_until = (
                _iso(now + timedelta(minutes=LOGIN_LOCK_MINUTES)) if failures >= LOGIN_MAX_FAILURES else ""
            )
            conn.execute(
                "INSERT INTO login_failures (username, source, failures, first_failed_at, locked_until) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(username, source) DO UPDATE SET "
                "failures = excluded.failures, first_failed_at = excluded.first_failed_at, "
                "locked_until = excluded.locked_until",
                (username, source, failures if not locked_until else 0, _iso(first), locked_until),
            )
            self._audit.record(
                "login",
                actor=username or "anonymous",
                action="login_locked" if locked_until else "login_failed",
                status_code=429 if locked_until else 401,
                detail={"source": source},
                conn=conn,
            )

    # --- sessions -------------------------------------------------------------------------

    def authenticate(
        self, *, username: str, password: str, source: str = ""
    ) -> LoginResult | None:
        """Check the password and open a session.

        Returns None for a wrong user name or password (the caller must answer both the same way)
        and raises LoginLockedError while the (username, source) pair is locked, whatever the
        password and whether or not the user exists.
        """
        uname = username.strip()
        if self.is_locked(uname, source):
            self._audit.record(
                "login", actor=uname or "anonymous", action="login_refused_locked",
                status_code=429, detail={"source": source},
            )
            raise LoginLockedError()
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT username, role, password_hash, salt FROM users WHERE username = ?",
                (uname,),
            ).fetchone()
        if row is None:
            _hash_password(password, _DUMMY_SALT)
            self._note_failure(uname, source)
            return None

        expected = str(row["password_hash"])
        actual = _hash_password(password, str(row["salt"]))
        if not hmac.compare_digest(expected, actual):
            self._note_failure(uname, source)
            return None

        # Recognised by its prefix in the redactor: no per-session registration.
        raw_token = SESSION_TOKEN_PREFIX + secrets.token_urlsafe(32)
        csrf_token = CSRF_TOKEN_PREFIX + secrets.token_urlsafe(32)
        token_hash = _hash_token(raw_token)
        csrf_hash = _hash_token(csrf_token)
        now = self.clock()
        expires = _iso(now + timedelta(hours=SESSION_TTL_HOURS))
        role = str(row["role"])

        with self._db.transaction() as conn:
            conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_iso(now),))
            conn.execute(
                "DELETE FROM login_failures WHERE username = ? AND source = ?", (uname, source)
            )
            conn.execute(
                "INSERT INTO sessions (token_hash, username, role, created_at, expires_at, csrf_hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (token_hash, uname, role, _iso(now), expires, csrf_hash),
            )
            self._audit.record(
                "login", actor=uname, action="login_success", status_code=200,
                detail={"source": source}, conn=conn,
            )

        sess = UserSession(username=uname, role=role, expires_at=expires, csrf_hash=csrf_hash)
        return LoginResult(session_token=raw_token, csrf_token=csrf_token, session=sess)

    def get_session(self, raw_token: str | None) -> UserSession | None:
        if not raw_token:
            return None
        token_hash = _hash_token(raw_token)
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT username, role, expires_at, csrf_hash FROM sessions WHERE token_hash = ?",
                (token_hash,),
            ).fetchone()
        if row is None:
            return None
        # A session from before RB2a has no CSRF token: it cannot write, so it is not a session.
        if not str(row["csrf_hash"]):
            return None
        exp = datetime.fromisoformat(str(row["expires_at"]))
        if exp <= self.clock():
            return None
        return UserSession(
            username=str(row["username"]),
            role=str(row["role"]),
            expires_at=str(row["expires_at"]),
            csrf_hash=str(row["csrf_hash"]),
        )

    def logout(self, raw_token: str | None) -> bool:
        """Delete the session row, so a copy of the cookie is worthless from now on."""
        if not raw_token:
            return False
        with self._db.transaction() as conn:
            row = conn.execute(
                "SELECT username FROM sessions WHERE token_hash = ?", (_hash_token(raw_token),)
            ).fetchone()
            if row is None:
                return False
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash_token(raw_token),))
            self._audit.record(
                "login", actor=str(row["username"]), action="logout", status_code=200, conn=conn
            )
        return True

    def active_session_count(self) -> int:
        with self._db.read() as conn:
            row = conn.execute(
                "SELECT COUNT(1) AS cnt FROM sessions WHERE expires_at > ?", (_iso(self.clock()),)
            ).fetchone()
        return int(row["cnt"]) if row is not None else 0

    @staticmethod
    def can_approve(role: str) -> bool:
        return role in {"approver", "admin"}

    @staticmethod
    def can_manage_credentials(role: str) -> bool:
        return role == "admin"
