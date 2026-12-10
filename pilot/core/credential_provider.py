"""CredentialProvider: the only way an adapter obtains a credential (RB3, D-RP5).

Adapters never receive a secret as a constructor argument from the web layer. They hold a
provider and ask it right before each outbound call, so that:

- the secret is decrypted inside the service process only (DPAPI under the service account);
- a credential changed in the settings page takes effect on the next call, without a restart;
- a missing or wrong-account credential fails the step with a clear reason instead of a 401;
- the secret is registered with the redactor before it can reach any log line or evidence.
"""

from __future__ import annotations

from typing import Protocol

from pilot.core.credentials import (
    CredentialAccountMismatchError,
    CredentialPayload,
    CredentialStore,
)


class CredentialUnavailableError(RuntimeError):
    """The credential for a system is not configured, or cannot be decrypted by this account."""

    def __init__(self, system: str, message: str) -> None:
        super().__init__(message)
        self.system = system


class CredentialProvider(Protocol):
    def get(self, system: str) -> CredentialPayload:
        """Return the decrypted credential for system or raise CredentialUnavailableError."""
        ...


class VaultCredentialProvider:
    """Reads from the encrypted CredentialStore on every call (no in-memory cache)."""

    def __init__(self, store: CredentialStore) -> None:
        self._store = store

    def get(self, system: str) -> CredentialPayload:
        try:
            cred = self._store.get_secret(system)
        except CredentialAccountMismatchError as exc:
            raise CredentialUnavailableError(system, str(exc)) from exc
        if cred is None or not cred.secret:
            raise CredentialUnavailableError(
                system, f"{system} 的凭据尚未录入，请管理员在设置页或用 set-credential 命令录入"
            )
        return cred


class StaticCredentialProvider:
    """Fixed credentials for tests and the offline demo (fictional values only)."""

    def __init__(self, creds: dict[str, CredentialPayload]) -> None:
        self._creds = dict(creds)

    def get(self, system: str) -> CredentialPayload:
        cred = self._creds.get(system)
        if cred is None or not cred.secret:
            raise CredentialUnavailableError(system, f"{system} 的凭据尚未录入")
        return cred


def auth_headers(cred: CredentialPayload) -> dict[str, str]:
    """HTTP auth header for a credential: Basic when a username is set, Bearer otherwise."""
    import base64

    if cred.username:
        raw = f"{cred.username}:{cred.secret}".encode()
        return {"Authorization": "Basic " + base64.b64encode(raw).decode("ascii")}
    return {"Authorization": f"Bearer {cred.secret}"}
