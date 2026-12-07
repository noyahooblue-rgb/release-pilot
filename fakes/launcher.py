"""One-command launcher for all 4 independent fake services (P1-04)."""

from __future__ import annotations

import argparse
import socket
import subprocess
import sys
import time
from dataclasses import dataclass
from typing import Any

import httpx


def _pick_free_port(exclude: set[int] | None = None) -> int:
    excluded = exclude or set()
    for _ in range(20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            port = int(s.getsockname()[1])
            if port not in excluded:
                return port
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@dataclass(frozen=True)
class FakeServiceSpec:
    name: str
    factory: str
    default_port: int


SERVICE_SPECS: list[FakeServiceSpec] = [
    FakeServiceSpec("asset_platform", "fakes.asset_platform:create_asset_app", 18101),
    FakeServiceSpec("code_repo", "fakes.code_repo:create_code_repo_app", 18102),
    FakeServiceSpec("build_platform", "fakes.build_platform:create_build_app", 18103),
    FakeServiceSpec("version_relay", "fakes.version_relay:create_version_relay_app", 18104),
]


class FakeCluster:
    """Starts and stops all 4 fake services as independent local processes."""

    def __init__(self, *, dynamic_ports: bool = True) -> None:
        self._dynamic_ports = dynamic_ports
        self.urls: dict[str, str] = {}
        self._procs: dict[str, subprocess.Popen[bytes]] = {}

    def start(self, *, timeout_sec: float = 20.0) -> dict[str, str]:
        max_attempts = 3 if self._dynamic_ports else 1
        last_err: Exception | None = None
        for _attempt in range(max_attempts):
            try:
                return self._start_once(timeout_sec=timeout_sec)
            except (RuntimeError, TimeoutError) as exc:
                last_err = exc
                self.stop()
        assert last_err is not None
        raise last_err

    def _start_once(self, *, timeout_sec: float = 20.0) -> dict[str, str]:
        used_ports: set[int] = set()
        for spec in SERVICE_SPECS:
            port = _pick_free_port(used_ports) if self._dynamic_ports else spec.default_port
            used_ports.add(port)
            self.urls[spec.name] = f"http://127.0.0.1:{port}"
            proc = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "uvicorn",
                    spec.factory,
                    "--factory",
                    "--host",
                    "127.0.0.1",
                    "--port",
                    str(port),
                    "--log-level",
                    "warning",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._procs[spec.name] = proc

        deadline = time.monotonic() + timeout_sec
        with httpx.Client(trust_env=False, timeout=2.0) as client:
            for spec in SERVICE_SPECS:
                url = f"{self.urls[spec.name]}/health"
                while True:
                    if time.monotonic() > deadline:
                        self.stop()
                        raise TimeoutError(f"fake service {spec.name} did not become healthy at {url}")
                    proc = self._procs[spec.name]
                    if proc.poll() is not None:
                        self.stop()
                        raise RuntimeError(f"fake service {spec.name} exited with code {proc.returncode}")
                    try:
                        resp = client.get(url)
                        if resp.status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    time.sleep(0.1)
        return dict(self.urls)

    def stop(self) -> None:
        for proc in self._procs.values():
            if proc.poll() is None:
                proc.terminate()
        for proc in self._procs.values():
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._procs.clear()

    def __enter__(self) -> FakeCluster:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()


def main() -> int:  # pragma: no cover - CLI entrypoint
    parser = argparse.ArgumentParser(description="Start all 4 ReleasePilot fake services")
    parser.add_argument("--dynamic-ports", action="store_true", help="Bind random free localhost ports")
    args = parser.parse_args()
    cluster = FakeCluster(dynamic_ports=args.dynamic_ports)
    urls = cluster.start()
    print("All 4 fake services healthy:")
    for name, url in urls.items():
        print(f"  {name}: {url}")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        cluster.stop()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
