"""Encrypted local credential storage (R4 / P1-03).

- Windows: encrypts blobs using Windows DPAPI (CryptProtectData / CryptUnprotectData).
- Non-Windows / CI: encrypts blobs using Fernet (AES-128-CBC + HMAC-SHA256) with a
  0600-protected local key file stored outside the database.
- Allowed systems are strictly limited to the 4 spec systems (R1: zero artifact-repo creds).
- Never echoes secret values via public metadata methods, and registers all stored secrets
  with SecretRedactor so they can never leak into logs, audit, HTML, or error text.
"""

from __future__ import annotations

import base64
import ctypes
import json
import os
import sys
from dataclasses import dataclass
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
    }
)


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


class CryptoBackend(Protocol):
    def encrypt(self, plaintext: bytes) -> bytes: ...
    def decrypt(self, ciphertext: bytes) -> bytes: ...


class FernetFileBackend:
    """Authenticated symmetric encryption backend for non-Windows and test environments."""

    def __init__(self, key_path: Path) -> None:
        self._key_path = key_path
        self._key_path.parent.mkdir(parents=True, exist_ok=True)
        if self._key_path.exists():
            key = self._key_path.read_bytes().strip()
        else:
            key = Fernet.generate_key()
            self._key_path.write_bytes(key)
            if os.name != "nt":
                os.chmod(self._key_path, 0o600)
        self._fernet = Fernet(key)

    def encrypt(self, plaintext: bytes) -> bytes:
        return self._fernet.encrypt(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        return self._fernet.decrypt(ciphertext)


class WindowsDPAPIBackend:
    """Windows DPAPI backend using crypt32.dll CryptProtectData/CryptUnprotectData."""

    def encrypt(self, plaintext: bytes) -> bytes:
        if sys.platform != "win32":  # pragma: no cover
            raise RuntimeError("DPAPI is only available on Windows")
        return _dpapi_protect(plaintext)

    def decrypt(self, ciphertext: bytes) -> bytes:
        if sys.platform != "win32":  # pragma: no cover
            raise RuntimeError("DPAPI is only available on Windows")
        return _dpapi_unprotect(ciphertext)


class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi_protect(data: bytes) -> bytes:  # pragma: no cover - exercised on Windows CI
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    windll = ctypes.windll
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("DPAPI CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def _dpapi_unprotect(data: bytes) -> bytes:  # pragma: no cover - exercised on Windows CI
    if sys.platform != "win32":
        raise RuntimeError("DPAPI requires Windows")
    windll = ctypes.windll
    crypt32 = windll.crypt32
    kernel32 = windll.kernel32
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _DataBlob(len(data), buf)
    blob_out = _DataBlob()
    if not crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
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

    def _write_vault(self, data: dict[str, dict[str, str]]) -> None:
        tmp = self._vault_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        tmp.replace(self._vault_path)

    def _register_existing_secrets(self) -> None:
        for system in ALLOWED_CREDENTIAL_SYSTEMS:
            cred = self.get_secret(system)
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
    ) -> CredentialMeta:
        if system not in ALLOWED_CREDENTIAL_SYSTEMS:
            raise ValueError(f"unsupported credential system: {system}")
        if not secret.strip():
            raise ValueError("secret must not be empty")

        self._redactor.register_secret(secret)
        payload = json.dumps(
            {"username": username.strip(), "secret": secret, "endpoint": endpoint.strip()},
            ensure_ascii=False,
        ).encode("utf-8")
        token_b64 = base64.b64encode(self._backend.encrypt(payload)).decode("ascii")
        now = utc_now_iso()

        vault = self._read_vault()
        vault[system] = {
            "ciphertext": token_b64,
            "endpoint": endpoint.strip(),
            "username_hint": _mask_username(username),
            "updated_at": now,
        }
        self._write_vault(vault)

        if self._audit is not None:
            self._audit.record(
                "credential_change",
                actor=actor,
                target_system=system,
                action="set_credential",
                status_code=200,
                detail={"system": system, "endpoint": endpoint.strip()},
            )

        return CredentialMeta(
            system=system,
            configured=True,
            endpoint=endpoint.strip(),
            username_hint=_mask_username(username),
            updated_at=now,
        )

    def get_secret(self, system: str) -> CredentialPayload | None:
        """Internal-only decryption for adapter calls; never expose to HTTP/UI."""
        if system not in ALLOWED_CREDENTIAL_SYSTEMS:
            return None
        vault = self._read_vault()
        entry = vault.get(system)
        if not entry or "ciphertext" not in entry:
            return None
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
                result.append(
                    CredentialMeta(
                        system=system,
                        configured=True,
                        endpoint=entry.get("endpoint", ""),
                        username_hint=entry.get("username_hint", ""),
                        updated_at=entry.get("updated_at", ""),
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
