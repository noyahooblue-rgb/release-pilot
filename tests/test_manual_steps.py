"""Every step can be done by a person, and a person's result passes the same checks."""

from __future__ import annotations

import faulthandler
import io
import threading
import time
import zipfile
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pilot.adapters.asset_platform import RawOrderEntry, ScrapedOrder
from pilot.adapters.version_relay import RelayNotFoundError, VersionRelayError
from pilot.core.config import PilotConfig
from pilot.core.effects import TRIGGER_BUILD
from pilot.core.executor import StepExecutor
from pilot.core.human_steps import MANUAL_STEPS, HumanTask, load_human_tasks, load_manual_steps
from pilot.core.state_machine import Stage
from pilot.steps.collect_plan import run_collect_plan
from pilot.steps.manual_results import (
    entries_text,
    parse_entries,
    relay_has_version,
    version_digest,
)
from pilot.web.app import CSRF_HEADER_NAME, create_app

FEATURE = "DEMO-ABC-V1.2.60-20260101"
ENTRIES = (
    "模块\t仓库\t分支\t提交号\t手册路径\t含 SQL\n"
    "demo-core\tdemo-org/demo-core\trelease/b44\t" + "1" * 40 + "\tdocs/变更手册.md\t是\n"
    "demo-pay\tdemo-org/demo-pay\trelease/b44\t" + "2" * 40 + "\tdocs/pay.md\t否\n"
)
TASKS = (
    HumanTask("confirm_version", "在备单平台确认版本", "BUILD", "点“确认”，再改提交人"),
    HumanTask("report", "提交报单", "DONE"),
    HumanTask("final_release", "最终发版", "DONE"),
)


def a_zip(content: bytes = b"demo") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("lib/demo.jar", content)
    return buf.getvalue()


class Site:
    """The web service with nothing connected: no credential, no other system."""

    def __init__(self, tmp_path: Path, *, formal: bool = False, **config: Any) -> None:
        site = tmp_path / "site"
        site.mkdir()
        (site / "package-template.yaml").write_text(
            "packaging:\n  version_buckets:\n"
            f"    - {{prefix: DEMO-ABC-, bucket: DEMO-ABC, formal: {str(formal).lower()}}}\n",
            encoding="utf-8",
        )
        config.setdefault("manual_steps", frozenset(MANUAL_STEPS))
        self.app = create_app(
            PilotConfig(data_dir=tmp_path / "data", site_config_dir=site, relay_project="DEMO", **config)
        )
        self.services = self.app.state.services
        for name, role in (("opener", "operator"), ("filler", "approver"), ("approver", "approver")):
            self.services.auth.create_user(username=name, password="DemoPassword123!", role=role)
        self.opener, self.filler, self.approver = map(self.login, ("opener", "filler", "approver"))

    def login(self, name: str) -> TestClient:
        client = TestClient(self.app, raise_server_exceptions=False)
        token = client.post("/api/login", json={"username": name, "password": "DemoPassword123!"})
        client.headers[CSRF_HEADER_NAME] = token.json()["csrf_token"]
        return client

    def open_order(self) -> str:
        made = self.opener.post("/api/orders", json={"version_name": FEATURE, "plan": {"batch": "B44"}})
        assert made.status_code == 201, made.text
        oid = str(made.json()["id"])
        assert self.opener.post(f"/api/orders/{oid}/start").status_code == 202
        return oid

    def wait(self, oid: str, step: str, reason: str) -> None:
        # Generous: writing the packages can stall for seconds on a busy Windows machine.
        end = time.monotonic() + 30
        while time.monotonic() < end:
            o = self.services.orders.get_order(oid)
            if (o.failed_stage or o.stage.value, o.reason_code) == (step, reason):
                return
            time.sleep(0.01)
        faulthandler.dump_traceback(all_threads=True)  # tells a slow step from one that never ran
        idle = self.services.executor.is_idle()
        raise AssertionError(f"{o.stage} {o.failed_stage} {o.reason_code} {o.reason_message} idle={idle}")

    def fill(self, client: TestClient, oid: str, step: str, **data: Any) -> httpx.Response:
        return client.post(f"/api/orders/{oid}/manual-result", json={"step": step, "data": data})

    def upload(self, client: TestClient, oid: str, name: str, content: bytes) -> httpx.Response:
        return client.put(f"/api/orders/{oid}/files/{name}", content=content)

    def to_build(self) -> str:
        oid = self.open_order()
        self.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
        assert self.fill(self.opener, oid, "COLLECT_PLAN", entries=ENTRIES).status_code == 200
        self.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        missing = self.fill(self.opener, oid, "CHECK_MATERIALS", confirmed=True)
        assert missing.status_code == 400 and "demo-core_变更手册.md" in missing.json()["detail"]
        assert self.upload(self.opener, oid, "变更手册.md", "核心手册".encode()).status_code == 201
        assert self.upload(self.opener, oid, "demo-pay_pay.md", b"\xff\xfe binary").status_code == 201
        assert self.fill(self.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
        return oid

    def to_ingest(self) -> str:
        oid = self.to_build()
        self.wait(oid, "BUILD", "MANUAL_STEP")
        self.upload(self.filler, oid, "out.zip", a_zip())
        done = self.fill(self.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip")
        assert done.status_code == 200, done.text
        self.wait(oid, "INGEST", "MANUAL_STEP")
        return oid


def test_a_release_can_be_finished_with_nothing_connected(tmp_path: Path) -> None:
    site = Site(tmp_path, human_tasks=TASKS)
    oid = site.to_build()

    # The site's own task comes before the build; its result is on record.
    site.wait(oid, "BUILD", "HUMAN_TASK")
    site.upload(site.filler, oid, "out.zip", a_zip())
    early = site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip")
    assert early.status_code == 400 and "在备单平台确认版本" in early.json()["detail"]
    assert "在备单平台确认版本" in site.opener.get(f"/orders/{oid}").text
    assert site.opener.post(f"/api/orders/{oid}/tasks/report", json={"result": "x"}).status_code == 409
    assert site.opener.post(f"/api/orders/{oid}/tasks/confirm_version", json={"result": " "}).status_code == 400
    done = site.opener.post(f"/api/orders/{oid}/tasks/confirm_version", json={"result": "已确认"})
    assert done.status_code == 200, done.text

    site.wait(oid, "BUILD", "MANUAL_STEP")
    assert site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    plan = site.services.orders.get_order(oid).plan
    names = {f["rel"] for f in plan["package"]["files"]}
    assert {"01_app/lib/demo.jar", "03_doc/demo-core_变更手册.md", "03_doc/demo-pay_pay.md"} <= names
    assert plan["package"]["target_path"] == f"DEMO/B44/DEMO-ABC/{FEATURE}"

    guide = site.opener.get(f"/api/orders/{oid}/guide")
    assert guide.headers["content-type"].startswith("text/markdown")
    for text in ("入库并封版（现在做）", "提交报单（接下来）", "已确认", plan["package"]["target_path"], "demo-pay"):
        assert text in guide.text

    # Nobody could compare the content in the relay, so whoever goes on says so.
    assert site.fill(site.opener, oid, "INGEST").status_code == 400
    assert site.fill(site.opener, oid, "INGEST", unverified_ok=True).status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")
    approve = {"confirm_version_name": FEATURE}
    assert site.approver.post(f"/api/orders/{oid}/approve", json=approve).status_code == 200
    site.wait(oid, "PUBLISHING", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "PUBLISHING", unverified_ok=True).status_code == 400
    done = site.fill(site.opener, oid, "PUBLISHING", unverified_ok=True, confirmed=True)
    assert done.json()["stage"] == "PUBLISHED"

    # Work after publishing is recorded in order, and the list says how much is left.
    assert "还有 2 件人工事项" in site.opener.get("/").text
    assert site.opener.post(f"/api/orders/{oid}/tasks/final_release", json={"result": "x"}).status_code == 409
    for task in ("report", "final_release"):
        assert site.opener.post(f"/api/orders/{oid}/tasks/{task}", json={"result": "DEMO-1"}).status_code == 200
    assert "件人工事项" not in site.opener.get("/").text


def test_a_formal_version_never_goes_on_unverified(tmp_path: Path) -> None:
    site = Site(tmp_path, formal=True)
    oid = site.to_ingest()
    refused = site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    assert refused.status_code == 400 and "正式版" in refused.json()["detail"]
    assert site.services.orders.get_order(oid).failed_stage == "INGEST"


class FakeRelay:
    def __init__(self, answer: dict[str, Any] | Exception, api: str = "") -> None:
        self.answer, self.api = answer, api
        self.sealed: list[dict[str, Any]] = []

    def get_relay_status(self) -> dict[str, Any]:
        if not self.api:
            raise RelayNotFoundError("x", status_code=404)
        return {"api_version": self.api}

    def seal(self, **call: Any) -> dict[str, Any]:
        self.sealed.append(call)
        return {"job_id": "j1"}

    def get_job_status(self, _job_id: str) -> dict[str, Any]:
        return {"status": "published"}

    def close(self) -> None:
        pass

    def get_version_status(self, _path: str) -> dict[str, Any]:
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer


def _relay(answer: dict[str, Any] | Exception) -> Callable[[], Any]:
    return lambda: FakeRelay(answer)


def test_a_formal_version_uploaded_by_hand_is_compared_with_the_package(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, formal=True)
    oid = site.to_ingest()
    manual = site.services.pipeline.manual
    monkeypatch.setattr(manual, "_relay", _relay({"folder": {"digest": "0" * 64}}))
    wrong = site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    assert wrong.status_code == 400 and "不一致" in wrong.json()["detail"]

    digest = version_digest(site.services.orders.get_order(oid).plan["package"]["files"])
    monkeypatch.setattr(manual, "_relay", _relay({"folder": {"digest": digest}, "manifest_sha256": "ab"}))
    assert site.fill(site.opener, oid, "INGEST").status_code == 200
    ingest = site.services.orders.get_order(oid).plan["ingest"]
    assert ingest["verified"] is True and ingest["layer_manifest_sha256"] == "ab"


@pytest.mark.parametrize(
    ("answer", "outcome"),
    [
        (RelayNotFoundError("x", status_code=404), "还没有这个版本"),
        ({"folder": {"name": "a"}}, "还没有封版"),
        ({"status": "sealed"}, None),  # an older relay that cannot say
        (VersionRelayError("x"), None),
        (httpx.ConnectError("x"), None),
    ],
)
def test_no_answer_is_not_taken_for_a_match(answer: Any, outcome: str | None) -> None:
    if outcome is None:
        assert relay_has_version(_relay(answer), "a/b/c/d", "0") == (False, {})
        return
    with pytest.raises(ValueError, match=outcome):
        relay_has_version(_relay(answer), "a/b/c/d", "0")


def test_a_version_the_relay_does_not_have_is_not_an_unreadable_one() -> None:
    # The real relay answers 200 without "folder" (checked against version-relay main 6029d3f).
    relay = FakeRelay({"status": "ingested", "manifest_sha256": ""}, api="1.1")
    with pytest.raises(ValueError, match="还没有这个版本"):
        relay_has_version(lambda: relay, "a/b/c/d", "0")  # type: ignore[arg-type,return-value]


def test_published_by_hand_needs_the_relay_to_say_uploaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, formal=True)
    oid = site.to_ingest()
    folder = {
        "digest": version_digest(site.services.orders.get_order(oid).plan["package"]["files"]),
        "status_key": "not_uploaded",
    }
    monkeypatch.setattr(site.services.pipeline.manual, "_relay", _relay({"folder": folder}))
    assert site.fill(site.opener, oid, "INGEST").status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")
    site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    site.wait(oid, "PUBLISHING", "MANUAL_STEP")
    early = site.fill(site.opener, oid, "PUBLISHING", confirmed=True)
    assert early.status_code == 400 and "还没有推送完成" in early.json()["detail"]
    folder["status_key"] = "uploaded"
    assert site.fill(site.opener, oid, "PUBLISHING", confirmed=True).json()["stage"] == "PUBLISHED"


@pytest.mark.parametrize("same", [False, True])
def test_the_program_pushes_nothing_that_was_never_compared(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, same: bool
) -> None:
    site = Site(tmp_path, manual_steps=frozenset(MANUAL_STEPS) - {"PUBLISHING"})
    oid = site.to_ingest()
    assert site.fill(site.opener, oid, "INGEST", unverified_ok=True).status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")
    digest = version_digest(site.services.orders.get_order(oid).plan["package"]["files"])
    relay = FakeRelay({"folder": {"digest": digest if same else "0" * 64}}, api="1.1")
    monkeypatch.setattr(site.services.pipeline, "relay_client", lambda: relay)
    site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    site.wait(oid, "PUBLISHED" if same else "PUBLISHING", "" if same else "VERSION_NOT_VERIFIED")
    assert len(relay.sealed) == (1 if same else 0)


def test_a_result_checked_against_old_content_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site(tmp_path, formal=True)
    oid = site.to_ingest()
    store = site.services.orders
    digest = version_digest(store.get_order(oid).plan["package"]["files"])
    asked, go_on = threading.Event(), threading.Event()

    class SlowRelay(FakeRelay):
        def get_version_status(self, _path: str) -> dict[str, Any]:
            asked.set()
            assert go_on.wait(10)
            return self.answer  # type: ignore[return-value]

    slow = SlowRelay({"folder": {"digest": digest}})
    monkeypatch.setattr(site.services.pipeline.manual, "_relay", lambda: slow)
    answers: list[httpx.Response] = []
    submit = threading.Thread(target=lambda: answers.append(site.fill(site.opener, oid, "INGEST")))
    submit.start()
    assert asked.wait(10)
    # Meanwhile somebody goes back and packs another artifact.
    for _ in range(2):
        store.manual_action(oid, action="rollback", actor="x", confirm=True)
        store.fail_to_needs_action(oid, reason_code="MANUAL_STEP", reason_message="x")
    site.upload(site.filler, oid, "new.zip", a_zip(b"new"))
    assert site.fill(site.filler, oid, "BUILD", build_id="DEMO-10", file="new.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    go_on.set()
    submit.join(10)
    assert answers[0].status_code == 409
    assert store.get_order(oid).failed_stage == "INGEST"


def test_nobody_replaces_a_file_of_somebody_else(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    assert site.upload(site.opener, oid, "out.zip", a_zip()).status_code == 201
    assert site.upload(site.opener, oid, "out.zip", a_zip()).status_code == 201
    for name in ("out.zip", "OUT.zip"):
        refused = site.upload(site.approver, oid, name, a_zip(b"other"))
        assert refused.status_code == 400 and "opener 已经传过" in refused.json()["detail"]
    # Whoever uploaded the artifact counts as handing it in, whoever presses the button.
    assert site.upload(site.approver, oid, "other.zip", a_zip(b"other")).status_code == 201
    assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="other.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    site.wait(oid, "PENDING_APPROVAL", "")
    refused = site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    assert refused.status_code == 403
    assert not (site.services.pipeline.manual.inbox(oid).dir / "other.zip").exists()


def test_the_package_holds_the_manuals_that_were_checked(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    assert site.upload(site.opener, oid, "demo-pay_pay.md", b"changed").status_code == 201
    assert site.upload(site.approver, oid, "demo-core_变更手册.md", b"other").status_code == 201
    site.upload(site.opener, oid, "out.zip", a_zip())
    assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    docs = site.services.config.work_dir / "packages" / f"pkg_{oid}" / "03_doc"
    assert (docs / "demo-pay_pay.md").read_bytes() == b"\xff\xfe binary"
    assert (docs / "demo-core_变更手册.md").read_text(encoding="utf-8") == "核心手册"
    # The artifact was taken over, so its name is free again.
    assert site.upload(site.filler, oid, "out.zip", a_zip()).status_code == 201


def test_a_file_name_the_records_would_mask_is_refused(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    refused = site.upload(site.opener, oid, "password=abc123.zip", a_zip())
    assert refused.status_code == 400 and "改名" in refused.json()["detail"]


def test_a_collected_module_name_is_checked_before_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Platform:
        def collect_orders(self, **_: Any) -> list[ScrapedOrder]:
            row = RawOrderEntry("DEMO-1", FEATURE, "../escaped", "r", "b", "1234567", "docs/a.md", False)
            return [ScrapedOrder("DEMO-1", FEATURE, [row])]

    site = Site(tmp_path, manual_steps=frozenset())
    monkeypatch.setattr(site.services.pipeline, "asset_client", Platform)
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "INVALID_MODULE_NAME")


def test_a_module_name_never_leads_out_of_the_package(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    store = site.services.orders
    plan = store.get_order(oid).plan
    # As collected by the program: no person typed it.
    store.update_plan(oid, plan={**plan, "entries": [{**plan["entries"][0], "module": "../../../escaped"}]})
    site.upload(site.opener, oid, "out.zip", a_zip())
    assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 200
    site.wait(oid, "PACKAGE", "INVALID_MODULE_NAME")
    assert not list(tmp_path.rglob("*escaped*"))


def test_an_upload_stops_before_the_disk_is_full(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    site = Site(tmp_path)
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    monkeypatch.setattr("pilot.web.app.KEEP_FREE_BYTES", 1 << 62)
    assert site.upload(site.opener, oid, "out.zip", a_zip()).status_code == 413
    assert not list(site.services.pipeline.manual.inbox(oid).dir.iterdir())


def test_uploads_cut_off_by_a_stop_are_removed_at_the_next_start(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    inbox = site.services.pipeline.manual.inbox(oid).dir
    (inbox / ".dead.part").write_bytes(b"x")
    site.services.shutdown()
    again = create_app(site.services.config).state.services
    assert sorted(p.name for p in inbox.iterdir()) == ["demo-pay_pay.md", "变更手册.md"]
    again.shutdown()


def test_version_digest_equals_the_relays_own() -> None:
    # Expected value printed by VersionRelay's internal/seal Digest for the same three files.
    files = [
        {"rel": "b/手册.md", "size": 3, "sha256": "aa"},
        {"rel": "a.jar", "size": 10, "sha256": "bb"},
        {"rel": "b-1.txt", "size": 0, "sha256": "cc"},
    ]
    assert version_digest(files) == "0bd5ad3f4c34bbae227e6e4314adcb3b79207b8ec66ca3cd588d758da27b857e"


def test_who_handed_in_the_artifact_may_not_approve_it(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_ingest()
    site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    approve = {"confirm_version_name": FEATURE}
    refused = site.filler.post(f"/api/orders/{oid}/approve", json=approve)
    assert refused.status_code == 403 and "回填" in refused.json()["detail"]
    page = site.filler.get(f"/orders/{oid}").text
    assert "没有和组包清单核对过" in page
    assert "双人放行已开启" in page and "回填结果的 filler" in page
    site.services.orders.set_two_person_required(False, actor="admin")
    assert site.filler.post(f"/api/orders/{oid}/approve", json=approve).status_code == 400
    ok = site.filler.post(f"/api/orders/{oid}/approve", json={**approve, "reason": "演练"})
    assert ok.status_code == 200 and ok.json()["plan"]["approval"]["self_approved"] is True


def test_a_result_cannot_stand_in_for_an_approval(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_ingest()
    assert site.fill(site.opener, oid, "PENDING_APPROVAL").status_code == 400
    assert site.fill(site.opener, oid, "PUBLISHING", confirmed=True).status_code == 409
    assert site.fill(site.opener, oid, "PACKAGE").status_code == 400
    forged = {"version_name": "DEMO-ABC-V9", "plan": {"approval": {"approved_by": "x"}}}
    assert site.opener.post("/api/orders", json=forged).status_code == 400
    # An order that reached PUBLISHING without an approval on record stays where it is.
    store = site.services.orders
    store.transition(oid, Stage.PUBLISHING, actor="x")
    store.fail_to_needs_action(oid, reason_code="X", reason_message="x")
    refused = site.fill(site.opener, oid, "PUBLISHING", confirmed=True, unverified_ok=True)
    assert refused.status_code == 409 and "还没有放行" in refused.json()["detail"]


def test_a_step_that_broke_can_be_finished_by_hand(tmp_path: Path) -> None:
    site = Site(tmp_path, manual_steps=frozenset())
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "CREDENTIAL_UNAVAILABLE")
    assert "人工完成这一步" in site.opener.get(f"/orders/{oid}").text
    assert site.fill(site.opener, oid, "COLLECT_PLAN", entries=ENTRIES).status_code == 200
    site.wait(oid, "CHECK_MATERIALS", "CREDENTIAL_UNAVAILABLE")
    assert site.fill(site.opener, oid, "COLLECT_PLAN", entries=ENTRIES).status_code == 409


def test_a_mistake_is_corrected_by_going_back(tmp_path: Path) -> None:
    site = Site(tmp_path, human_tasks=(HumanTask("confirm", "确认", "BUILD"),))
    store = site.services.orders
    oid = site.to_build()
    site.wait(oid, "BUILD", "HUMAN_TASK")
    store.finish_task(oid, "confirm", actor="x", result="ok")
    site.services.executor.submit(oid, actor="x")
    site.wait(oid, "BUILD", "MANUAL_STEP")
    site.upload(site.filler, oid, "out.zip", a_zip())
    site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip")
    site.wait(oid, "INGEST", "MANUAL_STEP")
    site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    site.wait(oid, "PENDING_APPROVAL", "")
    assert "前面填错了" in site.opener.get(f"/orders/{oid}").text

    back = lambda step: site.opener.post(f"/api/orders/{oid}/send-back", json={"step": step})  # noqa: E731
    for never in ("PACKAGE", "PENDING_APPROVAL", "PUBLISHING", "x"):
        assert back(never).status_code == 409
    assert back("COLLECT_PLAN").status_code == 200
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    order = store.get_order(oid)
    assert set(order.plan) & {"material_check", "build", "package", "ingest", "approval"} == set()
    assert order.plan["tasks"] == {} and order.plan["batch"] == "B44"
    effect = store.effects.latest(oid, "trigger_build")
    assert effect is not None and effect.state.value == "ABANDONED"
    assert "demo-org/demo-pay" in site.opener.get(f"/orders/{oid}").text  # what was typed is still there
    assert back("COLLECT_PLAN").status_code == 409

    # The whole way again, with the same files and the same build number.
    site.fill(site.opener, oid, "COLLECT_PLAN", entries=ENTRIES)
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
    site.wait(oid, "BUILD", "HUMAN_TASK")


def test_going_back_runs_nothing_and_keeps_the_build(tmp_path: Path) -> None:
    site = Site(tmp_path, manual_steps=frozenset(MANUAL_STEPS) - {"BUILD"})
    store = site.services.orders
    oid = site.to_build()
    site.wait(oid, "BUILD", "BUILD_CREDENTIAL")
    site.upload(site.filler, oid, "out.zip", a_zip())
    site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip")
    site.wait(oid, "INGEST", "MANUAL_STEP")
    assert store.send_back(oid, "BUILD", actor="x").reason_code == "SENT_BACK"
    site.services.executor.submit(oid, actor="x")
    time.sleep(0.2)
    assert store.get_order(oid).reason_code == "SENT_BACK"
    effect = store.effects.latest(oid, "trigger_build")
    assert effect is not None and (effect.state.value, effect.external_ref) == ("CONFIRMED", "DEMO-9")


def test_nothing_goes_back_once_publishing_began(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_ingest()
    site.fill(site.opener, oid, "INGEST", unverified_ok=True)
    site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    site.wait(oid, "PUBLISHING", "MANUAL_STEP")
    assert site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 409
    assert "前面填错了" not in site.opener.get(f"/orders/{oid}").text


def test_the_module_list_survives_being_shown_and_sent_again() -> None:
    entries = parse_entries(ENTRIES)
    assert parse_entries(entries_text(entries)) == entries


def test_a_build_done_by_hand_is_not_triggered_again(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_ingest()
    effect = site.services.orders.effects.latest(oid, "trigger_build")
    assert effect is not None and (effect.state.value, effect.external_ref) == ("CONFIRMED", "DEMO-9")


@pytest.mark.parametrize("name", ["..", ".hidden", "a%5Cb.zip", "nul.txt", "x.part", "a:b"])
def test_odd_file_names_are_refused(tmp_path: Path, name: str) -> None:
    site = Site(tmp_path)
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    assert site.upload(site.opener, oid, name, b"x").status_code in (400, 404, 405)
    inbox = site.services.config.work_dir / "inbox"
    assert not inbox.exists() or not [p for p in inbox.rglob("*") if p.is_file()]


def test_a_broken_archive_is_refused_and_leaves_nothing(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = site.to_build()
    site.wait(oid, "BUILD", "MANUAL_STEP")
    site.upload(site.opener, oid, "out.zip", b"not a zip")
    assert site.fill(site.opener, oid, "BUILD", build_id="DEMO-9", file="out.zip").status_code == 400
    site.upload(site.opener, oid, "out.zip", a_zip())
    assert site.fill(site.opener, oid, "BUILD", build_id="bad id!", file="out.zip").status_code == 400
    artifacts = site.services.config.work_dir / "artifacts"
    assert not list(artifacts.glob("*.zip"))


def test_going_back_asks_again_for_the_tasks_after_that_point(tmp_path: Path) -> None:
    site = Site(tmp_path, human_tasks=(HumanTask("a", "甲", "CHECK_MATERIALS"), HumanTask("b", "乙", "BUILD")))
    store = site.services.orders
    oid = site.open_order()
    site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
    site.fill(site.opener, oid, "COLLECT_PLAN", entries=ENTRIES)
    site.wait(oid, "CHECK_MATERIALS", "HUMAN_TASK")
    store.finish_task(oid, "a", actor="x", result="ok")
    store.fail_to_needs_action(oid, reason_code="X", reason_message="x")
    store.update_plan(oid, plan={**store.get_order(oid).plan, "tasks": {"a": {}, "b": {}}})
    store.transition(oid, Stage.BUILD, actor="x")
    store.fail_to_needs_action(oid, reason_code="X", reason_message="x")
    assert set(store.manual_action(oid, action="rollback", actor="x").plan["tasks"]) == {"a"}


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "请填写"),
        ("a|b|c", "第 1 行要有 6 列"),
        ("m|r|b|not-a-commit|docs/a.md|是", "提交号不对"),
        ("m|r|b|1234567|docs/a.md|也许", "只能填是或否"),
        ("../x|r|b|1234567|a.md|是", "不支持的字符"),
        ("m|r|b|1234567|docs/..|是", "不支持的字符"),
        ("m|r|b|1234567|a.md|是\nm|r|b|7654321|a.md|是", "出现多次"),
    ],
)
def test_a_bad_module_list_says_what_is_wrong(text: str, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        parse_entries(text)


def test_the_module_list_accepts_typed_rows() -> None:
    (entry,) = parse_entries("| m | r | release/b44 | 1234567 | docs/a.md | |")
    assert (entry["module"], entry["branch"], entry["sql_flag"]) == ("m", "release/b44", False)


@pytest.mark.parametrize(
    "raw",
    [{"PACKAGE": "manual"}, {"PENDING_APPROVAL": "auto"}, {"BUILD": "off"}],
)
def test_step_modes_that_would_skip_a_check_are_refused(raw: dict[str, str]) -> None:
    with pytest.raises(ValueError, match="step_modes"):
        load_manual_steps(raw)


def test_task_settings_are_checked() -> None:
    task = {"id": "a", "name": "甲", "before": "BUILD"}
    assert load_human_tasks([task]) == (HumanTask("a", "甲", "BUILD"),)
    for bad in ([task, task], [{**task, "before": "PENDING_APPROVAL"}], [{**task, "id": "A B"}]):
        with pytest.raises(ValueError, match="人工事项|human_tasks"):
            load_human_tasks(bad)


def _ready_to_approve(site: Site) -> str:
    oid = site.to_ingest()
    assert site.fill(site.opener, oid, "INGEST", unverified_ok=True).status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")
    return oid


def _seen(site: Site, oid: str) -> str:
    page = site.approver.get(f"/orders/{oid}").text
    return page.split('data-seen="', 1)[1].split('"', 1)[0]


def test_a_page_opened_before_the_order_was_sent_back_cannot_approve(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = _ready_to_approve(site)
    before = _seen(site, oid)
    assert site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 200
    site.upload(site.filler, oid, "new.zip", a_zip(b"NEW"))
    assert site.fill(site.filler, oid, "BUILD", build_id="DEMO-10", file="new.zip").status_code == 200
    site.wait(oid, "INGEST", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "INGEST", unverified_ok=True).status_code == 200
    site.wait(oid, "PENDING_APPROVAL", "")

    url, body = f"/api/orders/{oid}/approve", {"confirm_version_name": FEATURE}
    for old in ({}, {"seen": before}):
        refused = site.approver.post(url, json={**body, **old})
        assert refused.status_code == 409 and "刷新页面" in refused.json()["detail"]
    assert site.approver.post(url, json={**body, "seen": _seen(site, oid)}).status_code == 200


def test_no_way_back_once_publishing_began(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = _ready_to_approve(site)
    site.approver.post(f"/api/orders/{oid}/approve", json={"confirm_version_name": FEATURE})
    site.wait(oid, "PUBLISHING", "MANUAL_STEP")
    before = site.services.orders.get_order(oid)
    for path, body in (("action", {"action": "rollback"}), ("send-back", {"step": "BUILD"})):
        refused = site.opener.post(f"/api/orders/{oid}/{path}", json=body)
        assert refused.status_code in (400, 409) and "退回" in refused.json()["detail"]
    assert site.services.orders.get_order(oid) == before


@pytest.mark.parametrize("way", ["send-back", "rollback"])
def test_a_build_of_unknown_outcome_from_the_old_list_is_not_taken(tmp_path: Path, way: str) -> None:
    site = Site(tmp_path, manual_steps=frozenset(MANUAL_STEPS) - {"BUILD"})
    store = site.services.orders
    oid = site.to_build()
    site.wait(oid, "BUILD", "BUILD_CREDENTIAL")
    store.effects.mark_unknown(store.effects.begin(oid, TRIGGER_BUILD))
    if way == "send-back":
        store.send_back(oid, "CHECK_MATERIALS", actor="x")
    else:
        store.manual_action(oid, action="rollback", actor="x")
        site.services.executor.submit(oid, actor="x")
        site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    assert site.fill(site.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
    site.wait(oid, "BUILD", "BUILD_TRIGGER_UNCERTAIN")
    page = site.opener.get(f"/orders/{oid}").text
    assert "rp-attach-build-btn" not in page and "旧清单" in page
    old = site.opener.post(f"/api/orders/{oid}/attach-build", json={"build_id": "OLD-1"})
    assert old.status_code == 409 and "旧清单" in old.json()["detail"]

    site.upload(site.filler, oid, "out.zip", a_zip())
    assert site.fill(site.filler, oid, "BUILD", build_id="NEW-1", file="out.zip").status_code == 200
    now = store.effects.latest(oid, TRIGGER_BUILD)
    assert now is not None and (now.attempt, now.state, now.external_ref) == (3, "CONFIRMED", "NEW-1")


def test_going_back_gives_the_relay_a_new_attempt(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = _ready_to_approve(site)
    site.services.orders.send_back(oid, "INGEST", actor="x")
    assert site.services.orders.get_order(oid).plan["relay_attempt_no"] == 2


def test_a_known_build_is_taken_again_only_for_the_same_list(tmp_path: Path) -> None:
    site = Site(tmp_path)
    oid = _ready_to_approve(site)

    def build_again(entries: str) -> httpx.Response:
        site.services.orders.send_back(oid, "COLLECT_PLAN", actor="x")
        assert site.fill(site.opener, oid, "COLLECT_PLAN", entries=entries).status_code == 200
        site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        assert site.fill(site.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
        site.wait(oid, "BUILD", "MANUAL_STEP")
        assert site.upload(site.filler, oid, "out.zip", a_zip()).status_code == 201
        return site.fill(site.filler, oid, "BUILD", build_id="DEMO-9", file="out.zip")

    again = build_again(ENTRIES)
    assert again.status_code == 200, again.text
    site.wait(oid, "INGEST", "MANUAL_STEP")
    refused = build_again(ENTRIES.replace("1" * 40, "3" * 40))
    assert refused.status_code == 400 and "旧清单" in refused.json()["detail"]


def test_an_order_moved_on_while_its_worker_is_leaving_still_runs() -> None:
    ran, leaving, moved = list[str](), threading.Event(), threading.Event()

    class Store:
        now = ("waiting", Stage.NEEDS_ACTION)

        def try_lease(self, *_: Any, **__: Any) -> bool:
            return True

        def get_order(self, _oid: str) -> SimpleNamespace:
            return SimpleNamespace(id="a", checkpoint=self.now[0], stage=self.now[1])

        def times_reopened(self, _oid: str) -> int:
            return 0

        def release_lease(self, *_: Any, **__: Any) -> None:
            leaving.set()
            moved.wait(5)

    class Runner:
        def run(self, order: Any, actor: str) -> Any:
            ran.append(actor)
            store.now = ("done", Stage.NEEDS_ACTION)
            return store.get_order("a")

    store = Store()
    executor = StepExecutor(store, Runner())  # type: ignore[arg-type]
    first = executor.submit("a")
    assert first is not None and leaving.wait(5)
    store.now = ("retried", Stage.BUILD)
    assert executor.submit("a", actor="person") is None
    moved.set()
    first.result(5)
    assert ran == ["person"] and executor.is_idle()
    executor.shutdown()


def test_collecting_by_program_keeps_what_going_back_left_behind(tmp_path: Path) -> None:
    class Platform:
        def collect_orders(self, **_: Any) -> list[ScrapedOrder]:
            row = RawOrderEntry("DEMO-1", FEATURE, "demo-new", "r", "b", "1234567", "docs/a.md", False)
            return [ScrapedOrder("DEMO-1", FEATURE, [row])]

    site = Site(tmp_path)
    oid = _ready_to_approve(site)
    store = site.services.orders
    before = store.send_back(oid, "COLLECT_PLAN", actor="x").plan
    store.manual_action(oid, action="retry", actor="x")
    order = run_collect_plan(store, oid, Platform(), actor="x")  # type: ignore[arg-type]
    assert [e["module"] for e in order.plan["entries"]] == ["demo-new"]
    for mark in ("relay_attempt_no", "sent_back", "dropped_builds"):
        assert order.plan[mark] == before[mark]
