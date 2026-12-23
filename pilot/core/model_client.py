"""One bounded call to an OpenAI-compatible chat endpoint.

What a caller can rely on:
- data only goes to an endpoint that may see it: internal data never leaves for an external one,
  and an endpoint called internal must resolve to private addresses only, whatever the
  configuration says;
- the call ends by its deadline. A busy server may keep the connection open for minutes by sending
  blank lines, which resets a normal read timeout, so the deadline is enforced from outside;
- every failure is a ModelCallError with a fixed reason code; no request or answer text in it.
"""

from __future__ import annotations

import ipaddress
import json
import queue
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any
from urllib.parse import urlsplit

import httpx

MAX_RESPONSE_BYTES = 1_000_000
CONNECT_TIMEOUT_SEC = 5.0

#: Known vendor hosts, refused as "internal" when the configuration is read. Only an early hint for
#: the person editing it: what decides is the address check before every call.
PUBLIC_MODEL_HOSTS = (
    "deepseek.com",
    "openai.com",
    "anthropic.com",
    "googleapis.com",
    "aliyuncs.com",
    "volces.com",
    "moonshot.cn",
    "bigmodel.cn",
    "openrouter.ai",
)


class DataClass(StrEnum):
    PUBLIC = "public"  # fictional or already published
    INTERNAL = "internal"  # everything else


@dataclass(frozen=True)
class ModelEndpoint:
    name: str
    base_url: str
    model: str
    #: Set only for a model served inside the company network.
    internal: bool = False
    #: Name of the credential holding the API key; empty = the endpoint needs none.
    credential: str = ""
    #: Extra request fields this server needs, e.g. {"thinking": {"type": "disabled"}}.
    extra_body: dict[str, Any] = field(default_factory=dict)
    max_tokens: int = 1024

    def __post_init__(self) -> None:
        parts = urlsplit(self.base_url)
        host = (parts.hostname or "").lower().rstrip(".")
        if parts.scheme not in ("http", "https") or not host or parts.username or parts.password:
            raise ValueError(f"模型 {self.name} 的地址无效")
        if not self.name or not self.model:
            raise ValueError("模型必须填写名称和型号")
        public = any(host == h or host.endswith("." + h) for h in PUBLIC_MODEL_HOSTS)
        if self.internal and public:
            raise ValueError(f"模型 {self.name} 的地址是公网服务，不能标为内网")
        if not self.internal and parts.scheme != "https":
            raise ValueError(f"外网模型 {self.name} 必须使用 https")

    def may_see(self, data_class: DataClass) -> bool:
        return self.internal or data_class == DataClass.PUBLIC

    @property
    def fingerprint(self) -> str:
        """Identity for exam results: another server, model or option set must pass again."""
        extra = json.dumps(self.extra_body, sort_keys=True, ensure_ascii=False)
        return f"{self.base_url.rstrip('/')}|{self.model}|{self.max_tokens}|{extra}"


@dataclass(frozen=True)
class ModelReply:
    text: str
    #: The model the server says answered; it can change behind an unchanged configuration.
    served_model: str


class ModelCallError(RuntimeError):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code = code
        self.retryable = retryable


def _status_error(status: int) -> ModelCallError | None:
    if status == 200:
        return None
    if status in (429, 503):
        return ModelCallError("MODEL_BUSY", retryable=True)
    if status in (408, 500, 502, 504):
        return ModelCallError("MODEL_SERVER_ERROR", retryable=True)
    # Wrong key, no balance, wrong model name or field, redirect: waiting does not help.
    return ModelCallError("MODEL_CONFIG_ERROR")


def resolve_host(host: str) -> list[str]:
    return [str(info[4][0]) for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)]


def _is_private(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])
    except ValueError:
        return False
    mapped = getattr(ip, "ipv4_mapped", None)
    ip = mapped or ip
    return ip.is_private and not ip.is_unspecified


def _content(raw: bytes) -> ModelReply:
    try:
        body = json.loads(raw)
        choice = body["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError, RecursionError) as exc:
        raise ModelCallError("MODEL_BAD_RESPONSE") from exc
    if choice.get("finish_reason") == "length":
        raise ModelCallError("MODEL_OUTPUT_CUT")
    if not isinstance(content, str) or not content.strip():
        raise ModelCallError("MODEL_EMPTY")
    return ModelReply(content, str(body.get("model") or ""))


class ModelClient:
    def __init__(
        self,
        *,
        transport: httpx.BaseTransport | None = None,
        resolve: Callable[[str], list[str]] = resolve_host,
    ) -> None:
        self._transport = transport
        self._resolve = resolve

    def complete_json(
        self,
        endpoint: ModelEndpoint,
        *,
        system: str,
        user: str,
        data_class: DataClass,
        api_key: str = "",
        timeout_sec: float,
    ) -> ModelReply:
        """Return the raw answer of a JSON-mode completion."""
        if not endpoint.may_see(data_class):
            raise ModelCallError("DATA_NOT_ALLOWED")
        if timeout_sec <= 0:
            raise ModelCallError("MODEL_TIMEOUT")
        body = {
            **endpoint.extra_body,
            "model": endpoint.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": user},
            ],
            "max_tokens": endpoint.max_tokens,
            "response_format": {"type": "json_object"},
            "stream": False,
        }
        deadline = time.monotonic() + timeout_sec
        done: queue.Queue[ModelReply | ModelCallError] = queue.Queue(maxsize=1)

        def work() -> None:
            try:
                done.put(self._post(endpoint, body, api_key, deadline))
            except ModelCallError as exc:
                done.put(exc)
            except Exception:  # noqa: BLE001 - the text could quote the request
                done.put(ModelCallError("MODEL_CLIENT_ERROR"))

        threading.Thread(target=work, name="rp-model", daemon=True).start()
        try:
            result = done.get(timeout=timeout_sec)
        except queue.Empty:
            raise ModelCallError("MODEL_TIMEOUT") from None
        if isinstance(result, ModelCallError):
            raise result
        return result

    def _check_internal(self, endpoint: ModelEndpoint) -> None:
        host = urlsplit(endpoint.base_url).hostname or ""
        try:
            addresses = self._resolve(host)
        except OSError as exc:
            raise ModelCallError("MODEL_UNREACHABLE", retryable=True) from exc
        if not addresses or not all(_is_private(a) for a in addresses):
            raise ModelCallError("ENDPOINT_NOT_INTERNAL")

    def _post(
        self, endpoint: ModelEndpoint, body: dict[str, Any], api_key: str, deadline: float
    ) -> ModelReply:
        if endpoint.internal:
            self._check_internal(endpoint)
        url = endpoint.base_url.rstrip("/") + "/chat/completions"
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        limit = max(0.1, deadline - time.monotonic())
        timeout = httpx.Timeout(limit, connect=min(limit, CONNECT_TIMEOUT_SEC))
        raw = bytearray()
        try:
            with (
                httpx.Client(
                    trust_env=False,
                    follow_redirects=False,
                    timeout=timeout,
                    transport=self._transport,
                ) as client,
                client.stream("POST", url, json=body, headers=headers) as resp,
            ):
                error = _status_error(resp.status_code)
                if error is not None:
                    raise error
                for chunk in resp.iter_bytes():
                    raw += chunk
                    if len(raw) > MAX_RESPONSE_BYTES:
                        raise ModelCallError("MODEL_BAD_RESPONSE")
                    if time.monotonic() > deadline:
                        raise ModelCallError("MODEL_TIMEOUT")
        except httpx.ConnectTimeout as exc:
            raise ModelCallError("MODEL_UNREACHABLE", retryable=True) from exc
        except httpx.TimeoutException as exc:
            raise ModelCallError("MODEL_TIMEOUT") from exc
        except httpx.HTTPError as exc:
            raise ModelCallError("MODEL_UNREACHABLE", retryable=True) from exc
        return _content(bytes(raw))


class CircuitBreaker:
    """Stops asking an endpoint that keeps failing, so that people do not wait for it each time."""

    def __init__(
        self,
        *,
        threshold: int = 5,
        cooldown_sec: float = 600.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = threshold
        self._cooldown = cooldown_sec
        self._clock = clock
        self._lock = threading.Lock()
        self._failures: dict[str, int] = {}
        self._open_until: dict[str, float] = {}

    def is_open(self, key: str) -> bool:
        with self._lock:
            return self._clock() < self._open_until.get(key, float("-inf"))

    def success(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._open_until.pop(key, None)

    def failure(self, key: str) -> None:
        with self._lock:
            n = self._failures.get(key, 0) + 1
            self._failures[key] = n
            if n >= self._threshold:
                # After the pause one more failure is enough to pause again.
                self._open_until[key] = self._clock() + self._cooldown
