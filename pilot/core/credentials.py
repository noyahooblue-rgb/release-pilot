"""Encrypted local credential storage (R4 / P1-03).

- Windows: encrypts blobs using Windows DPAPI (CryptProtectData / CryptUnprotectData).
- Non-Windows / CI: encrypts blobs using Fernet (AES-128-CBC + HMAC-SHA256) with a
  0600-protected local key file stored outside the database.
- Allowed systems are strictly limited to the 4 spec systems (R1: zero artifact-repo creds).
- Never echoes secret values via public metadata methods, and registers all stored secrets
  with SecretRedactor so they can never leak into logs, audit, HTML, or error text.
- Each entry records the account that wrote it. DPAPI ties the blob to that account, so the
  service must run under the same dedicated account that ran ``python -m pilot set-credential``;
  a mismatch is reported by name instead of as an opaque decryption failure.
- Writes take an exclusive lock file, go to a unique temporary file, are fsynced and renamed
  over the vault: a crash leaves either the old or the new vault, never half of one.
"""

from __future__ import annotations

import base64
import ctypes
import getpass
import json
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Protocol

from cryptography.fernet import Fernet

from pilot.core.audit import AuditLogger, utc_now_iso
from pilot.core.sanitize import SecretRedactor

ALLOWED_CREDENTIAL_SYSTEMS = frozenset(
    {
        "asset_platform",
        "code_repo",
        "build_platform",
        "version_relay",
        "model_primary",
        "model_backup",
    }
)


#: Application entropy for DPAPI: another program running as the same account cannot decrypt
#: these blobs with a plain CryptUnprotectData call.
DPAPI_ENTROPY = b"release-pilot/credential-vault/v1"
CRYPTPROTECT_UI_FORBIDDEN = 0x1


class CredentialAccountMismatchError(RuntimeError):
    """The entry was written by another account; DPAPI would refuse to decrypt it."""


def current_account() -> str:
    """DOMAIN\\user on Windows, the login name elsewhere."""
    user = getpass.getuser()
    domain = os.environ.get("USERDOMAIN", "") if os.name == "nt" else ""
    return f"{domain}\\{user}" if domain else user


@dataclass(frozen=True)
class CredentialPayload:
    """In-memory decrypted credential (never serialized to HTTP responses or logs)."""

    system: str
    username: str
    secret: str
    endpoint: str


@dataclass(frozen=True)
class CredentialMeta:
    """Safe public metadata returned to settings API/UI (never contains secret)."""

    system: str
    configured: bool
    endpoint: str
    username_hint: str
    updated_at: str
    account: str = ""
    #: Last day of a relay token, like 2026-01-31; empty for the other systems.
    expires_on: str = ""
    #: Nobody entered the day: it is the relay's usual 90 days from when the token was stored.
    expiry_guessed: bool = False


#: How long the relay's tokens last unless somebody chose otherwise there, and at most.
RELAY_TOKEN_DAYS = 90
RELAY_TOKEN_MAX_DAYS = 365
_HAS_EXPIRY = "version_relay"


def _expiry(system: str, entry: dict[str, str]) -> tuple[str, bool]:
    """(day, whether it is guessed)."""
    if system != _HAS_EXPIRY:
        return "", False
    if entry.get("expires_on"):
        return entry["expires_on"], False
    try:
        stored = datetime.fromisoformat(entry.get("updated_at", ""))
    except ValueError:
        return "", False
    return (stored.astimezone().date() + timedelta(days=RELAY_TOKEN_DAYS)).isoformat(), True


def _checked_expiry(system: str, text: str) -> str:
    text = text.strip()
    if not text or system != _HAS_EXPIRY:
        return ""
    try:
        day = date.fromisoformat(text)
    except ValueError as exc:
        raise ValueError("到期日要写成 2026-01-31 这样") from exc
    left = (day - date.today()).days
    if left < 0:
        raise ValueError("到期日已经过去了，请核对")
    if left > RELAY_TOKEN_MAX_DAYS + 1:  # the two clocks may be a day apart
        raise ValueError("中转站的令牌最长 365 天，请核对到期日")
    return day.isoformat()


class CryptoBackend(Protocol):
    def encrypt(self, plaintext: bytes) -> bytes: ...
    def decrypt(self, ciphertext: bytes) -> bytes: ...


class FernetFileBackend:
    """Authenticated symmetric encryption backend for non-Windows and test environments."""

    def __init__(self, key_path: Path) -> None:
        self._key_path = key_path
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        self._fernet = Fernet(self._load_or_create_key())

    def _load_or_create_key(self) -> bytes:
        # O_EXCL: exactly one creator wins; the file is private from its first byte (no window
        # between write and chmod). Losers wait for the winner's content.
        try:
            fd = os.open(self._key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            for _ in range(200):
                key = self._key_path.read_bytes().strip()
                if key:
                    return key
                time.sleep(0.01)
            raise RuntimeError("credential master key file is empty") from None
        key = Fernet.generate_key()
        try:
            os.write(fd, key)
            os.fsync(fd)
        finally:
            os.close(fd)
        return key

    def encrypt(self, plaintext: bytes) -> bytes:
        return self._fernet.encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        return self._fernet.decrypt(ciphertext)


class WindowsDPAPIBackend:
    """Windows DPAPI backend using crypt32.dll CryptProtectData/CryptUnprotectData."""

    def encrypt(self, plaintext: bytes) -> bytes:
        if sys.platform != "win32":  # pragma: no cover
            raise RuntimeError("DPAPI is only available on Windows")
        return _dpapi_protect(plaintext, entropy=DPAPI_ENTROPY)

    def decrypt(self, ciphertext: bytes) -> bytes:
        if sys.platform != "win32":  # pragma: no cover
            raise RuntimeError("DPAPI is only available on Windows")
        try:
            return _dpapi_unprotect(ciphertext, entropy=DPAPI_ENTROPY)
        except OSError:
            # Written before RB2b without entropy; re-encrypted with it on the next write.
            return _dpapi_unprotect(ciphertext, entropy=None)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(data: bytes, *, entropy: bytes | None) -> bytes:  # pragma: no cover - Windows CI
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    windll = ctypes.windll
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy)) if entropy else None
    blob_ent = _DataBlob(len(entropy), ent_buf) if entropy else None
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(blob_ent) if blob_ent is not None else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    ):
        raise OSError("DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_unprotect(data: bytes, *, entropy: bytes | None) -> bytes:  # pragma: no cover - Windows CI
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    windll = ctypes.windll
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    ent_buf = ctypes.create_string_buffer(entropy, len(entropy)) if entropy else None
    blob_ent = _DataBlob(len(entropy), ent_buf) if entropy else None
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in),
        None,
        ctypes.byref(blob_ent) if blob_ent is not None else None,
        None,
        None,
        CRYPTPROTECT_UI_FORBIDDEN,
        ctypes.byref(blob_out),
    ):
        raise OSError("DPAPI CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def default_crypto_backend(store_dir: Path, *, prefer_dpapi: bool = True) -> CryptoBackend:
    if prefer_dpapi and sys.platform == "win32":  # pragma: no cover
        return WindowsDPAPIBackend()
    return FernetFileBackend(store_dir / ".master.key")


def _mask_username(username: str) -> str:
    cleaned = username.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 2:
        return cleaned[0] + "*"
    return cleaned[:2] + "***"


class CredentialStore:
    """Encrypted on-disk credential vault with write-only external metadata view."""

    def __init__(
        self,
        store_dir: Path,
        redactor: SecretRedactor,
        audit: AuditLogger | None = None,
        backend: CryptoBackend | None = None,
    ) -> None:
        self._dir = store_dir
        self._dir.mkdir(parents=True, exist_ok=True)
        self._vault_path = self._dir / "vault.enc.json"
        self._lock_path = self._dir / "vault.lock"
        self._thread_lock = threading.Lock()
        self._redactor = redactor
        self._audit = audit
        self._backend = backend or default_crypto_backend(self._dir)
        self._register_existing_secrets()

    def _read_vault(self) -> dict[str, dict[str, str]]:
        if not self._vault_path.exists():
            return {}
        raw = json.loads(self._vault_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, str]] = {}
        for k, v in raw.items():
            if isinstance(k, str) and isinstance(v, dict):
                out[k] = {str(ek): str(ev) for ek, ev in v.items()}
        return out

    @contextmanager
    def _vault_lock(self) -> Iterator[None]:
        """Exclusive across threads (lock) and processes (OS file lock) for read-modify-write."""
        with self._thread_lock, self._lock_path.open("a+b") as fh:
            if sys.platform == "win32":  # pragma: no cover - Windows CI
                import msvcrt

                fh.seek(0)
                while True:
                    try:
                        msvcrt.locking(fh.fileno(), msvcrt.LK_LOCK, 1)
                        break
                    except OSError:
                        time.sleep(0.05)
                try:
                    yield
                finally:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    yield
                finally:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def _write_vault(self, data: dict[str, dict[str, str]]) -> None:
        """Unique temp file -> fsync -> rename over the vault (call under _vault_lock)."""
        payload = json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8")
        fd, tmp_name = tempfile.mkstemp(prefix="vault.", suffix=".tmp", dir=self._dir)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self._vault_path)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_name)
            raise
        if os.name != "nt":
            dir_fd = os.open(self._dir, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)

    def _register_existing_secrets(self) -> None:
        for system in ALLOWED_CREDENTIAL_SYSTEMS:
            try:
                cred = self.get_secret(system)
            except CredentialAccountMismatchError:
                continue  # reported when the adapter actually needs it
            if cred is not None:
                self._redactor.register_secret(cred.secret)

    def set_credential(
        self,
        system: str,
        *,
        secret: str,
        actor: str,
        username: str = "",
        endpoint: str = "",
        expires_on: str = "",
    ) -> CredentialMeta:
        if system not in ALLOWED_CREDENTIAL_SYSTEMS:
            raise ValueError(f"unsupported credential system: {system}")
        if not secret.strip():
            raise ValueError("secret must not be empty")
        last_day = _checked_expiry(system, expires_on)

        self._redactor.register_secret(secret)
        payload = json.dumps(
            {"username": username.strip(), "secret": secret, "endpoint": endpoint.strip()},
            ensure_ascii=False,
        ).encode("utf-8")
        token_b64 = base64.b64encode(self._backend.encrypt(payload)).decode("ascii")
        now = utc_now_iso()
        account = current_account()

        with self._vault_lock():
            vault = self._read_vault()
            vault[system] = {
                "ciphertext": token_b64,
                "endpoint": endpoint.strip(),
                "username_hint": _mask_username(username),
                "updated_at": now,
                "account": account,
                "expires_on": last_day,
            }
            self._write_vault(vault)

        if self._audit is not None:
            self._audit.record(
                "credential_change",
                actor=actor,
                target_system=system,
                action="set_credential",
                status_code=200,
                detail={"system": system, "endpoint": endpoint.strip(), "account": account},
            )

        day, guessed = _expiry(system, {"expires_on": last_day, "updated_at": now})
        return CredentialMeta(
            system=system,
            configured=True,
            endpoint=endpoint.strip(),
            username_hint=_mask_username(username),
            updated_at=now,
            account=account,
            expires_on=day,
            expiry_guessed=guessed,
        )

    def get_secret(self, system: str) -> CredentialPayload | None:
        """Internal-only decryption for adapter calls; never expose to HTTP/UI."""
        if system not in ALLOWED_CREDENTIAL_SYSTEMS:
            return None
        vault = self._read_vault()
        entry = vault.get(system)
        if not entry or "ciphertext" not in entry:
            return None
        owner = entry.get("account", "")
        me = current_account()
        if owner and owner.lower() != me.lower():
            raise CredentialAccountMismatchError(
                f"{system} 的凭据由账户 {owner} 录入，当前进程账户是 {me}，无法解密。"
                f"请以服务账户身份运行 python -m pilot set-credential 重新录入。"
            )
        raw = self._backend.decrypt(base64.b64decode(entry["ciphertext"]))
        decoded = json.loads(raw.decode("utf-8"))
        secret = str(decoded.get("secret", ""))
        self._redactor.register_secret(secret)
        return CredentialPayload(
            system=system,
            username=str(decoded.get("username", "")),
            secret=secret,
            endpoint=str(decoded.get("endpoint", "")),
        )

    def list_meta(self) -> list[CredentialMeta]:
        vault = self._read_vault()
        result: list[CredentialMeta] = []
        for system in sorted(ALLOWED_CREDENTIAL_SYSTEMS):
            entry = vault.get(system)
            if entry:
                day, guessed = _expiry(system, entry)
                result.append(
                    CredentialMeta(
                        system=system,
                        configured=True,
                        endpoint=entry.get("endpoint", ""),
                        username_hint=entry.get("username_hint", ""),
                        updated_at=entry.get("updated_at", ""),
                        account=entry.get("account", ""),
                        expires_on=day,
                        expiry_guessed=guessed,
                    )
                )
            else:
                result.append(
                    CredentialMeta(
                        system=system,
                        configured=False,
                        endpoint="",
                        username_hint="",
                        updated_at="",
                    )
                )
        return result
