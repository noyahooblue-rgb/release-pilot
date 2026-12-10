"""Contract smoke test against a REAL VersionRelay binary on this machine (RB4, ruling Q2).

Run from the private relay side ("private pulls public"): build the relay, start it on
127.0.0.1, create a token with ingest+seal+read scopes, then

    VR_SMOKE_TOKEN=<token> python tools/contract_smoke.py --base-url http://127.0.0.1:8080 \
        --tier rc4-compat            # the six original endpoints
    VR_SMOKE_TOKEN=<token> python tools/contract_smoke.py --base-url http://127.0.0.1:8080 \
        --tier stage-1 [--handoff-dir D:\\relay\\handoff]   # API 1.1 additions (+ claim)

Rules: loopback only; fictional DEMO data only; zero secrets in the repo (the token comes
from the environment and is never printed); publish=true is NEVER sent (it would reach the
artifact repository). Every check prints one JSON line; the exit code is the failure count.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import ipaddress
import json
import os
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

RESULTS: list[dict[str, Any]] = []


def _check(name: str, fn: Callable[[], Any]) -> Any:
    try:
        detail = fn()
        RESULTS.append({"check": name, "ok": True, "detail": detail})
        print(json.dumps({"check": name, "ok": True, "detail": detail}, ensure_ascii=False))
        return detail
    except Exception as exc:  # noqa: BLE001 - report and continue
        RESULTS.append({"check": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
        print(json.dumps({"check": name, "ok": False, "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False))
        return None


def _expect(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)


def _loopback_only(base_url: str) -> None:
    host = urlparse(base_url).hostname or ""
    try:
        ok = ipaddress.ip_address(host).is_loopback
    except ValueError:
        ok = host == "localhost"
    if not ok:
        raise SystemExit("contract_smoke: only a loopback base URL is allowed (127.0.0.1 / ::1 / localhost)")


class Relay:
    def __init__(self, base_url: str, token: str) -> None:
        self.http = httpx.Client(base_url=base_url.rstrip("/"), timeout=30.0, trust_env=False)
        self.h = {"Authorization": f"Bearer {token}"}

    def post(self, path: str, body: dict[str, Any]) -> httpx.Response:
        return self.http.post(path, json=body, headers=self.h)

    def put(self, path: str, data: bytes, offset: int) -> httpx.Response:
        return self.http.put(path, content=data, params={"offset": offset}, headers=self.h)

    def get(self, path: str) -> httpx.Response:
        return self.http.get(path, headers=self.h)


def _files(tag: str) -> dict[str, bytes]:
    return {
        "01_app/demo-app.jar": (f"DEMO jar {tag}\n" * 4096).encode(),
        "03_doc/readme.txt": f"DEMO readme {tag}\n".encode(),
    }


def _specs(files: dict[str, bytes]) -> list[dict[str, Any]]:
    return [{"rel": r, "size": len(b), "sha256": hashlib.sha256(b).hexdigest()} for r, b in files.items()]


def _upload_all(r: Relay, sid: str, files: dict[str, bytes]) -> None:
    for rel, data in files.items():
        half = len(data) // 2
        for off, piece in ((0, data[:half]), (half, data[half:])):
            resp = r.put(f"/api/v1/ingest/{sid}/files/{rel}", piece, off)
            _expect(resp.status_code == 200, f"PUT {rel}@{off} -> {resp.status_code} {resp.text[:200]}")


def tier_rc4(r: Relay, tag: str) -> None:
    layer = f"DEMO-PROJ/DEMO-BATCH-{tag}/功能版本"
    version = f"{layer}/DEMO-ABC-V1.2.3-{tag}"
    files = _files(tag)
    created: dict[str, Any] = {}

    def create() -> dict[str, Any]:
        resp = r.post("/api/v1/ingest", {"target_path": version, "idempotency_key": f"smoke-{tag}", "files": _specs(files)})
        _expect(resp.status_code in (200, 201), f"create -> {resp.status_code} {resp.text[:200]}")
        created.update(resp.json())
        _expect(bool(created.get("session_id")), "no session_id")
        return {"status_code": resp.status_code, "replayed": created.get("replayed")}

    _check("ingest.create", create)

    def replay() -> dict[str, Any]:
        resp = r.post("/api/v1/ingest", {"target_path": version, "idempotency_key": f"smoke-{tag}", "files": _specs(files)})
        _expect(resp.status_code == 200 and resp.json().get("session_id") == created.get("session_id"), "replay did not return the same session")
        return {"replayed": resp.json().get("replayed")}

    _check("ingest.replay_same_key", replay)
    _check("ingest.put_chunks_with_offset", lambda: _upload_all(r, str(created["session_id"]), files))

    def complete() -> dict[str, Any]:
        resp = r.post(f"/api/v1/ingest/{created['session_id']}/complete", {})
        _expect(resp.status_code == 200 and resp.json().get("status") == "ingested", f"complete -> {resp.status_code} {resp.text[:200]}")
        return {k: resp.json().get(k) for k in ("file_count", "total_bytes")}

    _check("ingest.complete", complete)

    def bad_hash() -> dict[str, Any]:
        bad_v = f"{layer}/DEMO-ABC-V1.2.4-{tag}"
        spec = [{"rel": "a.txt", "size": 3, "sha256": "0" * 64}]
        sid = r.post("/api/v1/ingest", {"target_path": bad_v, "idempotency_key": f"smoke-bad-{tag}", "files": spec}).json()["session_id"]
        r.put(f"/api/v1/ingest/{sid}/files/a.txt", b"abc", 0)
        resp = r.post(f"/api/v1/ingest/{sid}/complete", {})
        _expect(resp.status_code == 422, f"expected 422, got {resp.status_code}")
        return {"code": resp.json().get("code")}

    _check("ingest.complete_rejects_bad_hash", bad_hash)

    sealed: dict[str, Any] = {}

    def seal_layer() -> dict[str, Any]:
        resp = r.post("/api/v1/seal", {"path": layer, "publish": False})
        _expect(resp.status_code == 200, f"seal -> {resp.status_code} {resp.text[:200]}")
        sealed.update(resp.json())
        _expect(len(str(sealed.get("manifest_sha256", ""))) == 64, "no layer manifest_sha256")
        return {k: sealed.get(k) for k in ("status", "file_count", "already_sealed")}

    _check("seal.layer_publish_false", seal_layer)

    def seal_again() -> dict[str, Any]:
        resp = r.post("/api/v1/seal", {"path": layer, "publish": False})
        _expect(resp.status_code == 200 and resp.json().get("already_sealed") is True, "second seal not idempotent")
        _expect(resp.json().get("manifest_sha256") == sealed.get("manifest_sha256"), "digest changed on re-seal")
        return {"already_sealed": True}

    _check("seal.idempotent_D1", seal_again)

    def versions() -> dict[str, Any]:
        lay = r.get(f"/api/v1/versions/{layer}")
        ver = r.get(f"/api/v1/versions/{version}")
        _expect(lay.status_code == 200 and ver.status_code == 200, f"versions -> {lay.status_code}/{ver.status_code}")
        _expect(lay.json().get("manifest_sha256") == sealed.get("manifest_sha256"), "layer digest differs from seal")
        _expect("status" in lay.json(), "versions response has no status field")
        return {"layer_status": lay.json().get("status"), "version_status": ver.json().get("status")}

    _check("versions.layer_and_version", versions)

    def sealed_refuses_overwrite() -> dict[str, Any]:
        resp = r.post("/api/v1/ingest", {"target_path": version, "idempotency_key": f"smoke-over-{tag}", "files": _specs(files)})
        _expect(resp.status_code == 409, f"expected 409 for a sealed version, got {resp.status_code}")
        return {"code": resp.json().get("code")}

    _check("ingest.sealed_version_not_overwritten", sealed_refuses_overwrite)

    def job_404() -> dict[str, Any]:
        resp = r.get(f"/api/v1/jobs/smoke-{uuid.uuid4().hex[:8]}")
        _expect(resp.status_code == 404, f"expected 404, got {resp.status_code}")
        return {}

    _check("jobs.unknown_404", job_404)


def tier_stage1(r: Relay, tag: str, handoff_dir: Path | None) -> None:
    def status() -> dict[str, Any]:
        resp = r.get("/api/v1/status")
        _expect(resp.status_code == 200, f"status -> {resp.status_code}")
        body = resp.json()
        _expect(str(body.get("api_version", "")).startswith("1."), f"api_version {body.get('api_version')}")
        _expect(all(k in body for k in ("version", "active_downloads", "max_streams")), "status fields missing")
        return {"api_version": body.get("api_version")}

    _check("status.api_version_1x", status)

    layer = f"DEMO-PROJ/DEMO-BATCH-S1-{tag}/正式版本"
    version = f"{layer}/DEMO-ABC-V1.2.5-{tag}"
    files = _files(tag)
    ref = f"DEMO-REL-{tag}"

    def create(attempt: int) -> httpx.Response:
        return r.post("/api/v1/ingest", {"target_path": version, "client_ref": ref, "attempt_no": attempt, "files": _specs(files)})

    s1: dict[str, Any] = {}

    def client_ref_replay() -> dict[str, Any]:
        a = create(1)
        b = create(1)
        _expect(a.status_code in (200, 201) and b.status_code == 200, f"{a.status_code}/{b.status_code}")
        _expect(a.json()["session_id"] == b.json()["session_id"], "same client_ref+attempt did not replay")
        s1["sid"] = a.json()["session_id"]
        return {"replayed": b.json().get("replayed")}

    _check("ingest.client_ref_attempt_replay", client_ref_replay)

    s2: dict[str, Any] = {}

    def supersede() -> dict[str, Any]:
        c = create(2)
        _expect(c.status_code in (200, 201), f"attempt 2 -> {c.status_code}")
        s2["sid"] = c.json()["session_id"]
        old = r.put(f"/api/v1/ingest/{s1['sid']}/files/03_doc/readme.txt", files["03_doc/readme.txt"], 0)
        _expect(old.status_code == 409 and old.json().get("code") == "session_superseded", f"old session -> {old.status_code} {old.text[:120]}")
        low = create(1)
        _expect(low.status_code == 409 and low.json().get("code") == "attempt_superseded", f"lower attempt -> {low.status_code}")
        return {}

    _check("ingest.attempt_supersedes", supersede)

    def claim_or_put() -> dict[str, Any]:
        sid = s2["sid"]
        claimed = 0
        if handoff_dir is not None:
            rel = "01_app/demo-app.jar"
            dest = handoff_dir / ref / "2" / "demo-app.jar"
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(files[rel])
            resp = r.post(f"/api/v1/ingest/{sid}/claim", {"file": rel, "handoff_rel": f"{ref}/2/demo-app.jar"})
            _expect(resp.status_code == 200, f"claim -> {resp.status_code} {resp.text[:200]}")
            _expect(not dest.exists(), "claimed file still at its handoff path")
            claimed = 1
            rest = {k: v for k, v in files.items() if k != rel}
        else:
            rest = files
        _upload_all(r, sid, rest)
        resp = r.post(f"/api/v1/ingest/{sid}/complete", {})
        _expect(resp.status_code == 200, f"complete -> {resp.status_code} {resp.text[:200]}")
        return {"claimed": claimed}

    _check("ingest.claim_then_complete" if handoff_dir else "ingest.complete_attempt_2", claim_or_put)

    if handoff_dir is not None and os.name != "nt":

        def claim_rejects_symlink() -> dict[str, Any]:
            v2 = f"{layer}/DEMO-ABC-V1.2.6-{tag}"
            spec = _specs({"a.txt": b"abc"})
            sid = r.post("/api/v1/ingest", {"target_path": v2, "client_ref": ref + "-L", "attempt_no": 1, "files": spec}).json()["session_id"]
            target = handoff_dir / f"{ref}-outside.txt"
            link = handoff_dir / f"{ref}-L" / "a.txt"
            try:
                target.write_bytes(b"abc")
                link.parent.mkdir(parents=True, exist_ok=True)
                link.symlink_to(target)
                resp = r.post(f"/api/v1/ingest/{sid}/claim", {"file": "a.txt", "handoff_rel": f"{ref}-L/a.txt"})
                _expect(resp.status_code == 422, f"symlink claim -> {resp.status_code}")
                return {"code": resp.json().get("code")}
            finally:
                # Leave nothing behind in the relay's handoff directory.
                link.unlink(missing_ok=True)
                target.unlink(missing_ok=True)
                with contextlib.suppress(OSError):
                    link.parent.rmdir()

        _check("ingest.claim_rejects_symlink", claim_rejects_symlink)

    def seal_with_client_ref() -> dict[str, Any]:
        resp = r.post("/api/v1/seal", {"path": layer, "publish": False, "client_ref": ref, "attempt_no": 2})
        _expect(resp.status_code == 200, f"seal -> {resp.status_code} {resp.text[:200]}")
        return {"status": resp.json().get("status")}

    _check("seal.layer_with_client_ref", seal_with_client_ref)

    def folder_status() -> dict[str, Any]:
        resp = r.get(f"/api/v1/versions/{version}")
        _expect(resp.status_code == 200 and "folder" in resp.json(), "4-level versions has no folder status")
        return {"folder": resp.json().get("folder")}

    _check("versions.folder_status", folder_status)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base-url", required=True)
    ap.add_argument("--tier", choices=["rc4-compat", "stage-1", "all"], default="all")
    ap.add_argument("--handoff-dir", type=Path, default=None)
    args = ap.parse_args(argv)
    _loopback_only(args.base_url)
    token = os.environ.get("VR_SMOKE_TOKEN", "").strip()
    if not token:
        print("contract_smoke: set VR_SMOKE_TOKEN (ingest+seal+read scopes)", file=sys.stderr)
        return 2
    relay = Relay(args.base_url, token)
    tag = time.strftime("%Y%m%d%H%M%S") + uuid.uuid4().hex[:4]
    if args.tier in ("rc4-compat", "all"):
        tier_rc4(relay, tag)
    if args.tier in ("stage-1", "all"):
        tier_stage1(relay, tag, args.handoff_dir)
    failed = sum(1 for x in RESULTS if not x["ok"])
    print(json.dumps({"summary": {"checks": len(RESULTS), "failed": failed, "tier": args.tier}}))
    return failed


if __name__ == "__main__":
    raise SystemExit(main())
