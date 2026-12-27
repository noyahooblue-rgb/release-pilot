"""A release made from the summary of its tickets, checked by people before anything is sealed."""

from __future__ import annotations

import time
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_manual_steps import Site
from test_sub_versions import BASE, LAYER, SOURCE, VM, VO, VY, Relay, zipped

from pilot.core.config import PilotConfig
from pilot.core.human_steps import (
    MANUAL_STEPS,
    HumanTask,
    is_uploaded,
    result_fillers,
    review_digest,
)
from pilot.steps.formal_version import functional_order, refuse_outdated
from pilot.steps.package_release import load_package_template, zip_names
from pilot.steps.summary_plan import (
    DocumentRules,
    build_parameters,
    load_document_rules,
    missing_documents,
    refuse_other_folders,
    summary_result,
)

PACKAGING = Path(__file__).parents[1] / "packaging"
TEMPLATE = r"""
packaging:
  version_buckets:
    - {prefix: DEMO-ABC-, bucket: DEMO-ABC, formal: false}
  sub_versions: {letters: [Y, O, M], after: '_V\d+(\.\d+)+'}
  documents: {manuals: [安装, 应急], task_formal: [测试报告]}
  pipelines:
    - {id: source, name: 源码流水线}
    - {id: script, name: 脚本流水线, when: 数据库}
    - {id: config, name: 配置文件包, when: 配置文件, archive: each, build_id: false}
  contents:
    - {pipeline: source, from: "{version}", to: 01_app}
    - {pipeline: source, from: common, to: 01_app/common}
    - {pipeline: script, from: "", to: 02_sql, only: [Y]}
    - {pipeline: config, from: "", to: 04_config}
"""
TASKS = "任务编号：DEMO-T1,DEMO-T2\n"
SUMMARY = TASKS + (
    "备单号\t类型\t模块\t文件\n"
    "DEMO-1\t普通\tdemo-core、demo-pay\t\n"
    "DEMO-2\t数据库备单\tdemo-core\tsql/a.sql\n"
    "DEMO-3\t配置文件\tdemo-core\tconf/a.yml\n"
)
CODE_ONLY = TASKS + "备单号\t类型\t模块\nDEMO-1\t普通\tdemo-core\n"
DOCS = {
    "手册/安装手册.docx": b"a",
    "手册/应急手册.docx": b"b",
    "DEMO-T1/说明.docx": b"c",
    "DEMO-T2/说明.docx": b"d",
}
CHECKS = (
    HumanTask("developer_check", "开发核对", "SEAL"),
    HumanTask("start_check", "启动验证", "SEAL"),
)


#: As shipped: the program uploads and seals. Pushing is not part of these tests.
BY_HAND = frozenset({"COLLECT_PLAN", "CHECK_MATERIALS", "BUILD", "PUBLISHING"})


class SummaryRelease:
    """The steps run by themselves in the background, against a relay made for tests."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **config: Any) -> None:
        config.setdefault("manual_steps", BY_HAND)
        self.rounds = 0
        self.site = Site(tmp_path, human_tasks=CHECKS, **config)
        self.template = tmp_path / "site" / "package-template.yaml"
        self.template.write_text(TEMPLATE, encoding="utf-8")
        self.store = self.site.services.orders
        self.relay = Relay()
        pipeline = self.site.services.pipeline
        monkeypatch.setattr(pipeline, "relay_client", lambda: self.relay)
        monkeypatch.setattr(pipeline.manual, "_relay", lambda: self.relay)

    def open(self, version: str = BASE, **body: Any) -> str:
        made = self.site.opener.post(
            "/api/orders", json={"version_name": version, "plan": {"batch": "B44"}, **body}
        )
        assert made.status_code == 201, made.text
        oid = str(made.json()["id"])
        assert self.site.opener.post(f"/api/orders/{oid}/start").status_code == 202
        self.site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
        return oid

    def refused(self, oid: str, step: str, **data: Any) -> str:
        answer = self.site.fill(self.site.opener, oid, step, **data)
        assert answer.status_code == 400, answer.text
        return str(answer.json()["detail"])

    def fill(self, oid: str, step: str, **data: Any) -> None:
        answer = self.site.fill(self.site.opener, oid, step, **data)
        assert answer.status_code == 200, answer.text

    def to_build(self, oid: str, summary: str = SUMMARY) -> None:
        self.fill(oid, "COLLECT_PLAN", summary=summary)
        self.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        self.site.upload(self.site.opener, oid, "docs.zip", zipped(DOCS))
        self.fill(oid, "CHECK_MATERIALS", file="docs.zip")
        self.site.wait(oid, "BUILD", "MANUAL_STEP")

    def builds(self, oid: str) -> dict[str, Any]:
        order = self.store.get_order(oid)
        # Each order its own build numbers and directories, as in reality.
        first = len(self.store.list_orders()) * 10
        self.rounds += 1  # a build that ran again gives another archive
        mark = str(self.rounds).encode()
        source = {k.replace("V01.1", order.version_name[13:18]): v + mark for k, v in SOURCE.items()}
        for name, files in (("source.zip", source), ("script.zip", {"a.sql": b"select 1"})):
            self.site.upload(self.site.filler, oid, name, zipped(files))
        for x in "YOM":
            self.site.upload(self.site.filler, oid, f"conf_{x}.zip", zipped({"a.yml": x.encode()}))
        return {
            "source": {"build_id": f"{first}", "files": {"": "source.zip"}},
            "script": {"build_id": f"{first + 1}", "files": {"": "script.zip"}},
            "config": {"build_id": "", "files": {x: f"conf_{x}.zip" for x in "YOM"}},
        }

    def to_uploaded(self, version: str = BASE) -> str:
        oid = self.open(version)
        self.to_build(oid)
        self.fill(oid, "BUILD", builds=self.builds(oid))
        self.site.wait(oid, "INGEST", "HUMAN_TASK")
        return oid

    def retry(self, oid: str) -> None:
        answer = self.site.opener.post(f"/api/orders/{oid}/action", json={"action": "retry"})
        assert answer.status_code in (200, 202), answer.text

    def approve_ready(self, oid: str) -> None:
        for _ in range(400):
            if self.store.get_order(oid).stage.value == "PENDING_APPROVAL":
                return
            time.sleep(0.01)
        raise AssertionError(self.store.get_order(oid).reason_message)

    def record(self, oid: str, task: str) -> int:
        done = self.site.opener.post(f"/api/orders/{oid}/tasks/{task}", json={"result": "已核对"})
        return int(done.status_code)


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> SummaryRelease:
    return SummaryRelease(tmp_path, monkeypatch)


# ---- the summary and the documents -------------------------------------------------


def test_the_summary_must_say_everything_the_packages_depend_on() -> None:
    kinds = {"数据库"}
    head = "备单号\t类型\t模块\n"
    for text, why in (
        (head + "DEMO-1\t普通\t\n", "没有填模块"),
        (head + "DEMO-1\t数据库\t\n", "没有一个模块"),
        (head + "DEMO-1\t\tdemo-core\n", "没有写类型"),
        (head + "DEMO-1\t配置文件\tdemo-core\n", "没有对应的规则"),
        (CODE_ONLY.removeprefix(TASKS), "任务编号"),
        ("DEMO-1\t普通\tdemo-core\n", "表头"),
    ):
        with pytest.raises(ValueError, match=why):
            summary_result(text, kinds)
    kept = summary_result(SUMMARY, {"数据库", "配置文件"})
    assert [e["module"] for e in kept["entries"]] == ["demo-core", "demo-pay"]
    assert kept["release_tasks"] == ["DEMO-T1", "DEMO-T2"]


def test_a_formal_version_needs_more_documents() -> None:
    rules = DocumentRules(manuals=("安装",), task=("说明",), task_formal=("测试报告",))
    names = ["安装手册.docx", "DEMO-T1/说明.docx"]
    assert missing_documents(names, ["DEMO-T1 示例"], rules, formal=False) == []
    assert missing_documents(names, ["DEMO-T1 示例"], rules, formal=True) == ["DEMO-T1 的测试报告"]
    ten = ["安装手册.docx", "DEMO-T10/说明.docx", "DEMO-T10/测试报告.docx"]
    assert missing_documents(ten, ["DEMO-T1"], rules, formal=True) == ["DEMO-T1 的任务文档"]
    of_a_task = ["DEMO-T1/安装说明.docx"]
    assert missing_documents(of_a_task, ["DEMO-T1"], rules, formal=False) == ["安装"]
    assert missing_documents([], ["DEMO-T1"], rules, formal=False) == ["安装", "DEMO-T1 的任务文档"]


@pytest.mark.parametrize("codec", ["gb18030", "utf-8"])
def test_chinese_names_from_a_windows_zip_are_read(tmp_path: Path, codec: str) -> None:
    """Such tools store the bytes of the local code page and set no mark."""
    name = "手册/安装.txt"
    raw = name.encode(codec)
    placeholder = "x" * len(raw)
    content = zipped({placeholder: b"1"}).replace(placeholder.encode(), raw)
    (tmp_path / "a.zip").write_bytes(content)
    assert zip_names(tmp_path / "a.zip") == [name]


# ---- the whole way -----------------------------------------------------------------


def test_the_packages_hold_what_the_summary_promises(release: SummaryRelease) -> None:
    site = release.site
    oid = release.open()
    page = site.opener.get(f"/orders/{oid}").text
    assert 'data-field="summary"' in page and "配置文件或脚本备单号：" in page
    assert 'data-field="entries"' not in page
    release.fill(oid, "COLLECT_PLAN", summary=SUMMARY)

    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    assert 'data-field="reason"' in site.opener.get(f"/orders/{oid}").text
    site.upload(site.opener, oid, "bad.zip", b"no zip")
    assert "完整的 zip" in release.refused(oid, "CHECK_MATERIALS", file="bad.zip")
    some = {k: v for k, v in DOCS.items() if "应急" not in k}
    site.upload(site.opener, oid, "some.zip", zipped(some))
    assert "应急" in release.refused(oid, "CHECK_MATERIALS", file="some.zip")
    release.fill(oid, "CHECK_MATERIALS", file="some.zip", reason="沿用上一批次")

    site.wait(oid, "BUILD", "MANUAL_STEP")
    page = site.opener.get(f"/orders/{oid}").text
    assert (
        ">demo-core\ndemo-pay</textarea>" in page and "数据库备单号" in page and 'value="DEMO-2"' in page
    )
    assert page.count("data-build-id") == 2, "a package made by hand has no build number"
    builds = release.builds(oid)
    without = {k: v for k, v in builds.items() if k != "config"}
    assert "DEMO-3" in release.refused(oid, "BUILD", builds=without)
    release.fill(oid, "BUILD", builds=builds)

    site.wait(oid, "INGEST", "HUMAN_TASK")
    package = release.store.get_order(oid).plan["package"]
    files = {p["folder"]: {f["rel"] for f in p["files"]} for p in package["versions"]}
    common = {"01_app/app.jar", "01_app/common/lib.jar", "04_config/a.yml"} | {
        f"03_doc/{n}" for n in some
    }
    assert files == {VY: common | {"02_sql/a.sql"}, VO: common, VM: common}
    assert ["沿用上一批次" in w["message"] for w in package["warnings"]] == [True]
    guide = site.opener.get(f"/api/orders/{oid}/guide").text
    for text in ("数据库备单号：DEMO-2", "- DEMO-T1", "开发核对（现在做）"):
        assert text in guide


def test_a_source_without_its_ticket_is_refused(release: SummaryRelease) -> None:
    oid = release.open()
    release.to_build(oid, CODE_ONLY)
    builds = release.builds(oid)
    assert "没有数据库备单" in release.refused(
        oid, "BUILD", builds={k: builds[k] for k in ("source", "script")}
    )
    release.fill(oid, "BUILD", builds={"source": builds["source"]})
    release.site.wait(oid, "INGEST", "HUMAN_TASK")


def test_sql_without_the_version_that_takes_it_stops(release: SummaryRelease) -> None:
    oid = release.open(letters=["O", "M"])
    release.to_build(oid, SUMMARY.replace("DEMO-3\t配置文件", "DEMO-3\t普通"))
    builds = release.builds(oid)
    release.fill(oid, "BUILD", builds={k: builds[k] for k in ("source", "script")})
    for _ in range(400):
        order = release.store.get_order(oid)
        if order.failed_stage == "PACKAGE":
            break
        time.sleep(0.01)
    assert "先确认放到哪里" in order.reason_message


def test_automatic_steps_still_wait_for_the_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = SummaryRelease(
        tmp_path, monkeypatch, manual_steps=frozenset({"BUILD", "INGEST", "PUBLISHING"})
    )
    release.to_build(release.open())


def test_changing_the_rules_does_not_mix_two_kinds_of_orders(release: SummaryRelease) -> None:
    oid = release.open()
    release.to_build(oid)
    release.template.write_text(
        TEMPLATE.replace("  documents:", "  ignored:")
        .replace(", when: 数据库", "")
        .replace(", when: 配置文件", ""),
        encoding="utf-8",
    )
    assert release.site.opener.get(f"/orders/{oid}").status_code == 200
    release.fill(oid, "BUILD", builds=release.builds(oid))
    release.site.wait(oid, "PACKAGE", "CONFIG_CHANGED")


def test_configuration_may_concern_only_some_versions(release: SummaryRelease) -> None:
    oid = release.open()
    # Only code tickets have to name modules.
    release.to_build(oid, SUMMARY.replace("配置文件\tdemo-core", "配置文件\t"))
    page = release.site.opener.get(f"/orders/{oid}").text
    assert page.count("data-without") == 3
    builds = release.builds(oid)
    builds["config"]["files"] = {"Y": "conf_Y.zip"}
    assert "不涉及" in release.refused(oid, "BUILD", builds=builds)
    both = {**builds, "config": {**builds["config"], "without": ["Y", "O", "M"]}}
    assert "只留一个" in release.refused(oid, "BUILD", builds=both)
    nobody = {**builds, "config": {"files": {}, "without": ["Y", "O", "M"]}}
    assert "DEMO-3" in release.refused(oid, "BUILD", builds=nobody)
    builds["config"]["without"] = ["O", "M"]
    release.fill(oid, "BUILD", builds=builds)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    package = release.store.get_order(oid).plan["package"]
    has = {
        p["folder"]: "04_config/a.yml" in {f["rel"] for f in p["files"]}
        for p in package["versions"]
    }
    assert has == {VY: True, VO: False, VM: False}
    assert [w["message"].split(" ")[2] for w in package["warnings"]] == ["O", "M"]


def test_who_hands_over_or_waives_documents_may_not_approve(release: SummaryRelease) -> None:
    oid = release.open()
    release.fill(oid, "COLLECT_PLAN", summary=SUMMARY)
    release.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    release.site.upload(release.site.approver, oid, "docs.zip", zipped({"DEMO-T1/说明.docx": b"c"}))
    waived = release.site.fill(
        release.site.filler, oid, "CHECK_MATERIALS", file="docs.zip", reason="沿用"
    )
    assert waived.status_code == 200, waived.text
    assert result_fillers(release.store.get_order(oid).plan) == {"approver", "filler"}


# ---- checked by people before sealing ----------------------------------------------


def test_people_check_what_is_uploaded_before_it_is_sealed(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    site, relay = release.site, release.relay
    assert set(relay.stored) == {f"{LAYER}/{v}" for v in (VY, VO, VM)} and not relay.sealed
    page = site.opener.get(f"/orders/{oid}").text
    assert "开发核对" in page and "还没有封版" in page
    assert "开发核对（现在做）" in site.opener.get(f"/api/orders/{oid}/guide").text

    # Trying again seals nothing and sends nothing twice while a check is open.
    sent = list(relay.sent)
    release.retry(oid)
    site.wait(oid, "INGEST", "HUMAN_TASK")
    assert not relay.sealed and relay.sent == sent

    # Both checks run at the same time; whichever is ready first is recorded first.
    assert release.record(oid, "start_check") == 200
    site.wait(oid, "INGEST", "HUMAN_TASK")
    assert not relay.sealed and release.record(oid, "start_check") == 409
    assert release.record(oid, "developer_check") == 200
    release.approve_ready(oid)
    assert len(relay.sealed) == 3 and not is_uploaded(release.store.get_order(oid).plan)


def test_a_rejected_round_must_leave_the_relay_first(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    relay = release.relay
    assert release.record(oid, "developer_check") == 200
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    back = release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"})
    assert back.status_code == 200, back.text
    release.retry(oid)
    release.site.wait(oid, "BUILD", "MANUAL_STEP")
    again = release.builds(oid)
    again["source"]["build_id"], again["script"]["build_id"] = "91", "92"
    release.fill(oid, "BUILD", builds=again)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    message = release.store.get_order(oid).reason_message
    assert all(v in message for v in (VY, VO, VM)) and "这 3 个版本目录" in message and not relay.sealed

    relay.stored.clear()  # a person removed the three directories
    release.retry(oid)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    plan = release.store.get_order(oid).plan
    assert not plan["relay_leftover"]
    assert not plan.get("tasks"), "what was checked before was another package"


def test_an_interrupted_second_round_goes_on_where_it_stopped(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    relay = release.relay
    assert (
        release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code
        == 200
    )
    again = release.builds(oid)
    again["source"]["build_id"], again["script"]["build_id"] = "91", "92"
    release.fill(oid, "BUILD", builds=again)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")
    relay.stored.clear()
    relay.fail_upload = VO
    release.retry(oid)
    for _ in range(400):
        if release.store.get_order(oid).reason_code not in ("", "RELAY_OLD_CONTENT"):
            break
        time.sleep(0.01)
    assert set(relay.stored) == {f"{LAYER}/{VY}"}

    relay.fail_upload = ""
    release.retry(oid)
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    assert len(relay.stored) == 3


def test_old_content_that_was_sealed_and_opened_again_is_still_refused(release: SummaryRelease) -> None:
    oid = release.to_uploaded()
    relay = release.relay
    assert release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 200
    relay.sealed |= set(relay.stored)  # by somebody else, for the whole layer
    again = release.builds(oid)
    again["source"]["build_id"], again["script"]["build_id"] = "91", "92"
    release.site.upload(release.site.filler, oid, "new.zip", zipped({k: v + b"2" for k, v in SOURCE.items()}))
    again["source"]["files"] = {"": "new.zip"}
    release.fill(oid, "BUILD", builds=again)
    for _ in range(400):
        stopped = release.store.get_order(oid)
        if stopped.failed_stage == "INGEST":
            break
        time.sleep(0.01)
    assert stopped.reason_code != "HUMAN_TASK"
    relay.sealed.clear()
    release.retry(oid)
    release.site.wait(oid, "INGEST", "RELAY_OLD_CONTENT")


def test_another_order_still_being_checked_is_not_sealed_along(release: SummaryRelease) -> None:
    first = release.to_uploaded()
    second = release.to_uploaded("DEMO-ABC-APP_V01.2_B44")

    def check(oid: str) -> None:
        assert release.record(oid, "developer_check") == 200
        release.site.wait(oid, "INGEST", "HUMAN_TASK")
        assert release.record(oid, "start_check") == 200

    check(second)
    release.site.wait(second, "INGEST", "LAYER_BEING_CHECKED")
    assert VM in release.store.get_order(second).reason_message and not release.relay.sealed

    # Sent back, its rejected files are still there: they must not be sealed either.
    back = release.site.opener.post(f"/api/orders/{first}/send-back", json={"step": "BUILD"})
    assert back.status_code == 200, back.text
    release.retry(second)
    release.site.wait(second, "INGEST", "LAYER_BEING_CHECKED")
    assert not release.relay.sealed

    for v in (VY, VO, VM):
        del release.relay.stored[f"{LAYER}/{v}"]
    release.retry(second)
    release.approve_ready(second)
    assert len(release.relay.sealed) == 3


def test_two_orders_that_are_both_checked_do_not_wait_for_each_other(
    release: SummaryRelease,
) -> None:
    orders = [release.to_uploaded(), release.to_uploaded("DEMO-ABC-APP_V01.2_B44")]
    for oid in orders:
        assert release.record(oid, "developer_check") == 200
        release.site.wait(oid, "INGEST", "HUMAN_TASK")
    assert release.record(orders[0], "start_check") == 200
    release.site.wait(orders[0], "INGEST", "LAYER_BEING_CHECKED")
    assert release.record(orders[1], "start_check") == 200
    release.approve_ready(orders[1])
    release.retry(orders[0])
    release.approve_ready(orders[0])


def test_sealing_by_hand_waits_for_the_checks_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = SummaryRelease(tmp_path, monkeypatch, manual_steps=frozenset(MANUAL_STEPS))
    oid = release.open()
    release.to_build(oid)
    release.fill(oid, "BUILD", builds=release.builds(oid))
    # INGEST is a person's step here: the checks are part of it.
    release.site.wait(oid, "INGEST", "HUMAN_TASK")
    assert "开发核对" in release.refused(oid, "INGEST", confirmed=True)


# ---- what is shipped ---------------------------------------------------------------


def test_the_shipped_configuration_fits_together() -> None:
    template = load_package_template(PACKAGING / "site" / "package-template.yaml")
    config = PilotConfig.from_yaml(PACKAGING / "site" / "pilot.yaml")
    assert template.documents is not None and template.shape is not None
    assert [(p.id, p.kind, p.built) for p in template.shape.pipelines] == [
        ("config", "配置文件", True),
        ("app", "", True),
        ("sql", "数据库", False),
    ]
    assert [t.id for t in config.human_tasks if t.before == "SEAL"] == [
        "developer_check",
        "start_check",
    ]


def test_a_source_for_a_kind_needs_the_summary(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE.replace("  documents:", "  ignored:"), encoding="utf-8")
    with pytest.raises(ValueError, match="documents"):
        load_package_template(path)


# ---- the form, the two pipelines, and the formal version of the same build -----------

FORM = (
    "分支：DEMO_P20261224_dev\n任务编号：{tasks}\n数据库备单号：{sql}\n"
    "配置文件或脚本备单号：{config}\n涉及jar包：{modules}\n程序清单：{files}\n"
)
FORMAL = "DEMO-G-APP_V01.1_SP"


def shipped(version: str, form: dict[str, str], formal: str = "", letters: str = "YOM") -> dict[str, dict[str, str]]:
    template = load_package_template(PACKAGING / "site" / "package-template.yaml")
    assert template.shape is not None
    kinds = {p.kind for p in template.shape.pipelines}
    plan = summary_result(FORM.format(**form), kinds) | {
        "formal_version": formal,
        "sub_versions": [{"letter": x} for x in letters],
    }
    fields = build_parameters(version, plan, template.shape, formal=template.is_formal(version))
    return {name[:5]: dict(values) for name, values in fields}


def test_every_field_of_both_pipelines_is_worked_out() -> None:
    base = "DEMO-ABC-APP_V01.1_B53.01"
    form = {"tasks": "T1", "sql": "DEMO-2,DEMO-4", "config": "DEMO-3", "modules": "a-server,b-server", "files": ""}
    both = shipped(base, form, FORMAL)
    assert both["第一条流水"] == {
        "label": base,
        "label_Y": "DEMO-ABC-APP_V01.1Y_B53.01",
        "label_O": "DEMO-ABC-APP_V01.1O_B53.01",
        "label_M": "DEMO-ABC-APP_V01.1M_B53.01",
        "tobranch": "DEMO_P20261224_dev",
        "Joblist": "DEMO-3",
    }
    second = both["第二条流水"]
    assert second["label_Y"] == "tsf_DEMO-ABC-APP_V01.1Y_B53.01"
    assert second["name_jar"] == "a-server\nb-server" and second["Joblist"] == "DEMO-2\nDEMO-4"
    assert (second["pack_database"], second["is_SP_or_ZP"]) == ("true", "true")
    assert second["sp_label_M"] == "tsf_DEMO-G-APP_V01.1M_SP"

    plain = shipped(base, {**form, "sql": "", "config": "无"}, letters="Y")
    assert plain["第一条流水"]["Joblist"] == "" and plain["第一条流水"]["label_O"] == ""
    second = plain["第二条流水"]
    assert (second["pack_database"], second["is_SP_or_ZP"]) == ("false", "false")
    assert second["Joblist"] == second["sp_label_Y"] == second["label_M"] == ""


def test_unknown_words_in_parameters_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "t.yaml"
    for bad in ("{X}", "{formal_X}", "{has}", "{Y", "{has:SQL}"):
        text = TEMPLATE.replace("name: 源码流水线", f'name: 源码流水线, parameters: {{label: "{bad}"}}')
        path.write_text(text, encoding="utf-8")
        with pytest.raises(ValueError, match="不认识|没有在任何 when"):
            load_package_template(path)


def form(**words: str) -> str:
    return FORM.format(**{"tasks": "DEMO-T1", "sql": "", "config": "", "modules": "demo-core", "files": ""} | words)


class Pair:
    """A functional and a formal version of one build."""

    def __init__(self, release: SummaryRelease) -> None:
        self.release, self.site, self.store = release, release.site, release.store
        text = release.template.read_text(encoding="utf-8")
        text = text.replace("formal: false}\n", "formal: false}\n    - {prefix: DEMO-G-, bucket: DEMO-G}\n")
        # As shipped: the SQL package has no number of its own.
        text = text.replace("name: 脚本流水线, when: 数据库", "name: 脚本流水线, when: 数据库, build_id: false")
        release.template.write_text(text, encoding="utf-8")

    def open(self, summary: str, batch: str = "B44") -> tuple[str, str]:
        functional = self.release.open(BASE, plan={"batch": batch})
        self.release.fill(functional, "COLLECT_PLAN", summary=summary, formal_version=FORMAL)
        formal = self.release.open(FORMAL)
        self.release.fill(formal, "COLLECT_PLAN", same_build=True, summary="")
        for oid in (functional, formal):
            self.documents(oid)
        return functional, formal

    def documents(self, oid: str) -> None:
        self.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        reports = {f"DEMO-T{n}/测试报告.docx": b"r" for n in (1, 2)}
        self.site.upload(self.site.opener, oid, "docs.zip", zipped(DOCS | reports))
        self.release.fill(oid, "CHECK_MATERIALS", file="docs.zip")
        self.site.wait(oid, "BUILD", "MANUAL_STEP")

    def built(self, oid: str, number: str, sql: bool = False) -> dict[str, Any]:
        names = [v["name"] for v in self.store.get_order(oid).plan["sub_versions"]]
        files = {f"{n}/app.jar": f"{n} {number}".encode() for n in names}
        self.site.upload(self.site.filler, oid, "source.zip", zipped(files))
        builds: dict[str, Any] = {"source": {"build_id": number, "files": {"": "source.zip"}}}
        if sql:
            self.site.upload(self.site.filler, oid, "script.zip", zipped({"a.sql": b"1"}))
            builds["script"] = {"files": {"": "script.zip"}}
        return builds

    def build(self, oid: str, number: str, sql: bool = False) -> None:
        self.release.fill(oid, "BUILD", builds=self.built(oid, number, sql))
        self.site.wait(oid, "INGEST", "HUMAN_TASK")

    def back(self, oid: str, step: str) -> None:
        answer = self.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": step})
        assert answer.status_code == 200, answer.text
        self.site.wait(oid, step, "MANUAL_STEP")

    def rebuild(self, functional: str, number: str) -> None:
        """What the person has to do in reality: the administrator of the relay removes the old round."""
        self.back(functional, "BUILD")
        for path in [p for p in self.release.relay.stored if p.startswith(LAYER)]:
            del self.release.relay.stored[path]
        self.build(functional, number)

    def checked(self, oid: str) -> None:
        for task in ("start_check", "developer_check"):
            assert self.release.record(oid, task) == 200

    def approve(self, oid: str) -> Any:
        page = self.site.approver.get(f"/orders/{oid}").text
        seen = review_digest(self.store.get_order(oid).plan)
        assert seen in page
        return self.site.approver.post(
            f"/api/orders/{oid}/approve", json={"confirm_version_name": FORMAL, "seen": seen}
        )


@pytest.fixture
def pair(release: SummaryRelease) -> Pair:
    return Pair(release)


def test_the_last_version_covers_the_batch(pair: Pair) -> None:
    release, store = pair.release, pair.store
    first = release.open(BASE, plan={"batch": "b44"})  # one directory on Windows
    release.fill(
        first, "COLLECT_PLAN", summary=form(sql="DEMO-2", config="DEMO-9", modules="demo-core,demo-old", files="sql/a.sql")
    )
    last = release.open(BASE + ".01")
    now = form(tasks="DEMO-T2", config="DEMO-3", modules="demo-pay", files="conf/a.yml")
    for wrong, why in ((BASE, "不是正式版本"), ("DEMO-G-APP", "对不上"), ("DEMO-G-APP_V01.1Y_SP", "字母")):
        assert why in release.refused(last, "COLLECT_PLAN", summary=now, formal_version=wrong)
    release.fill(last, "COLLECT_PLAN", summary=now, formal_version=FORMAL)
    assert {t["number"] for t in store.get_order(last).plan["tickets"]} == {"DEMO-2", "DEMO-3", "DEMO-9"}

    # Too much came in: going back shows what the person wrote, so leaving things out works.
    pair.site.wait(last, "CHECK_MATERIALS", "MANUAL_STEP")
    pair.back(last, "COLLECT_PLAN")
    assert now in pair.site.opener.get(f"/orders/{last}").text
    for left_out, why in (("DEMO-404", "没有找到"), ("demo-pay", "从汇总单里删掉")):
        assert why in release.refused(
            last, "COLLECT_PLAN", summary=now, formal_version=FORMAL, left_out=left_out
        )
    release.fill(last, "COLLECT_PLAN", summary=now, formal_version=FORMAL, left_out="DEMO-9,demo-old")
    plan = store.get_order(last).plan
    assert [t["number"] for t in plan["tickets"]] == ["DEMO-3", "DEMO-2"]
    assert [e["module"] for e in plan["entries"]] == ["demo-core", "demo-pay"]
    assert plan["release_tasks"] == ["DEMO-T2", "DEMO-T1"]
    assert plan["form"]["files"] == ["conf/a.yml", "sql/a.sql"]
    page = pair.site.opener.get(f"/orders/{last}").text
    assert "补进来：DEMO-2、demo-core、DEMO-T1" in page and "没有补：DEMO-9、demo-old" in page


def test_a_withdrawn_module_stays_out_of_the_tickets_of_a_table(pair: Pair) -> None:
    release = pair.release
    head = "任务编号：DEMO-T1\n备单号\t类型\t模块\n"
    release.fill(release.open(BASE), "COLLECT_PLAN", summary=head + "DEMO-1\t普通\tdemo-core、demo-old\n")
    last = release.open(BASE + ".01")
    release.fill(
        *(last, "COLLECT_PLAN"),
        summary=head + "DEMO-1\t普通\tdemo-core\n",
        formal_version=FORMAL,
        left_out="demo-old",
    )
    assert pair.store.get_order(last).plan["tickets"][0]["modules"] == ["demo-core"]


def test_the_formal_version_is_the_build_of_the_functional_one(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form())
    assert "不用再跑流水线" in pair.site.opener.get(f"/orders/{formal}").text
    assert "没有构建结果" in release.refused(formal, "BUILD", builds=pair.built(formal, "50"))
    pair.build(functional, "50")
    assert "同一次构建" in release.refused(formal, "BUILD", builds=pair.built(formal, "51"))
    pair.build(formal, "50")
    pair.checked(formal)
    release.approve_ready(formal)

    # Sealed and waiting, and then the functional version turns out wrong and is built again.
    pair.rebuild(functional, "60")
    assert "构建编号是 60" in pair.site.approver.get(f"/orders/{formal}").text
    refused = pair.approve(formal)
    assert refused.status_code == 400 and "构建编号是 60" in refused.json()["detail"]


def test_an_old_build_is_not_sealed_as_the_formal_version(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form())
    pair.build(functional, "50")
    pair.build(formal, "50")
    pair.rebuild(functional, "60")
    pair.checked(formal)
    pair.site.wait(formal, "INGEST", "BUILD_NOT_SHARED")
    assert not release.relay.sealed

    # The new number with the old archive is no new build.
    pair.back(formal, "BUILD")
    old = pair.built(formal, "50")
    old["source"]["build_id"] = "60"
    assert "一模一样" in release.refused(formal, "BUILD", builds=old)


def test_a_changed_list_must_be_taken_over_again(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form())
    pair.build(functional, "50")
    pair.build(formal, "50")
    pair.back(functional, "COLLECT_PLAN")
    release.fill(functional, "COLLECT_PLAN", summary=form(sql="DEMO-2"), formal_version=FORMAL)
    pair.documents(functional)
    release.fill(functional, "BUILD", builds=pair.built(functional, "60", sql=True))
    pair.back(formal, "BUILD")
    assert "清单后来改过" in release.refused(formal, "BUILD", builds=pair.built(formal, "60"))
    pair.back(formal, "COLLECT_PLAN")
    release.fill(formal, "COLLECT_PLAN", same_build=True, summary="")
    pair.documents(formal)
    assert "DEMO-2" in release.refused(formal, "BUILD", builds=pair.built(formal, "60"))
    release.fill(formal, "BUILD", builds=pair.built(formal, "60", sql=True))


def test_another_task_needs_its_reports_in_the_formal_version_too(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form())
    pair.build(functional, "50")
    pair.build(formal, "50")
    pair.back(functional, "COLLECT_PLAN")
    release.fill(functional, "COLLECT_PLAN", summary=form(tasks="DEMO-T1,DEMO-T2"), formal_version=FORMAL)
    pair.checked(formal)
    pair.site.wait(formal, "INGEST", "BUILD_NOT_SHARED")
    assert "清单后来改过" in pair.store.get_order(formal).reason_message


def test_after_the_approval_a_new_functional_version_does_not_block(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form(), batch="b44")
    pair.build(functional, "50")
    pair.build(formal, "50")
    pair.checked(formal)
    release.approve_ready(formal)
    release.fill(release.open(BASE + ".01"), "COLLECT_PLAN", summary=form())
    assert pair.approve(formal).status_code == 400
    order = pair.store.get_order(formal)
    refuse_outdated(pair.store, replace(order, plan={**order.plan, "approval": {"approved_by": "x"}}))


def test_a_later_functional_version_is_noticed(pair: Pair) -> None:
    release = pair.release
    functional, formal = pair.open(form())
    pair.build(functional, "50")
    pair.build(formal, "50")
    release.fill(release.open(BASE + ".01"), "COLLECT_PLAN", summary=form(modules="demo-fix"))
    pair.checked(formal)
    pair.site.wait(formal, "INGEST", "BUILD_NOT_SHARED")
    pair.back(formal, "COLLECT_PLAN")
    assert "后来" not in pair.site.opener.get(f"/orders/{formal}").text
    assert BASE + ".01" in release.refused(formal, "COLLECT_PLAN", same_build=True, summary="")
    release.fill(formal, "COLLECT_PLAN", same_build=True, summary="", later_reason="只给别的环境用")
    pair.documents(formal)
    assert "只给别的环境用" in pair.site.approver.get(f"/orders/{formal}").text
    release.fill(formal, "BUILD", builds=pair.built(formal, "50"))


def test_a_formal_name_typed_in_another_batch_shares_nothing(pair: Pair) -> None:
    release = pair.release
    alone = release.open(FORMAL)
    release.fill(alone, "COLLECT_PLAN", summary=form())
    pair.documents(alone)
    release.fill(alone, "BUILD", builds=pair.built(alone, "50"))
    other = release.open(BASE, plan={"batch": "B99"})
    release.fill(other, "COLLECT_PLAN", summary=form(), formal_version=FORMAL)
    pair.documents(other)
    # The pipelines of another batch count for themselves, so the same number there is another build.
    release.fill(other, "BUILD", builds=pair.built(other, "50"))
    assert functional_order(pair.store, pair.store.get_order(alone)) is None
    kept = pair.store.effects.latest(alone, "trigger_build:source")
    assert kept is not None and kept.state.value == "CONFIRMED"


def test_sealing_the_formal_version_by_hand_checks_the_same(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pair = Pair(SummaryRelease(tmp_path, monkeypatch, manual_steps=BY_HAND | {"INGEST"}))
    functional, formal = pair.open(form())
    for oid in (functional, formal):
        pair.release.fill(oid, "BUILD", builds=pair.built(oid, "50"))
        pair.site.wait(oid, "INGEST", "HUMAN_TASK")
    pair.back(functional, "BUILD")
    pair.checked(formal)
    pair.site.wait(formal, "INGEST", "MANUAL_STEP")
    assert "没有构建结果" in pair.release.refused(formal, "INGEST")


# ---- the build output and the package as they are on site ------------------------------

REGIONS = {"Y": "亚太", "O": "欧非", "M": "美洲"}
SITE_DOCS = {
    "indoc/DEMO-T1/" + n: b"d"
    for n in ("ProductBacklog.xlsx", "代码复查记录单.xlsx", "需求说明书.docx", "细化设计说明书.docx")
} | {
    "indoc/总体设计说明书.docx": b"d",
    "indoc/应用分析说明书.docx": b"d",
    "indoc/DEMO-T1/测试报告.docx": b"d",
    "indoc/DEMO-T1/验收报告.docx": b"d",
    "reldoc/安装手册_增量.doc": b"d",
    "reldoc/维护手册（全量）.doc": b"d",
    "reldoc/维护手册附件-应急预案汇总.docx": b"d",
    "reldoc/数据库手册.docx": b"d",
}


class OnSite:
    """The shipped template with the archives that the two pipelines leave behind."""

    def __init__(self, release: SummaryRelease) -> None:
        self.release, self.site, self.store = release, release.site, release.store
        release.template.write_bytes((PACKAGING / "site" / "package-template.yaml").read_bytes())

    def upload(self, oid: str, name: str, files: dict[str, bytes]) -> str:
        self.site.upload(self.site.filler, oid, name, zipped(files))
        return name

    def to_build(self, version: str, letters: str = "YOM", **collect: Any) -> str:
        made = self.site.opener.post(
            "/api/orders", json={"version_name": version, "plan": {"batch": "B44"}, "letters": list(letters)}
        )
        assert made.status_code == 201, made.text
        oid = str(made.json()["id"])
        assert self.site.opener.post(f"/api/orders/{oid}/start").status_code == 202
        self.site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
        self.release.fill(oid, "COLLECT_PLAN", **collect)
        self.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        self.site.upload(self.site.opener, oid, "docs.zip", zipped(SITE_DOCS))
        self.release.fill(oid, "CHECK_MATERIALS", file="docs.zip")
        self.site.wait(oid, "BUILD", "MANUAL_STEP")
        return oid

    def builds(
        self, oid: str, number: str, sql: dict[str, bytes] | None = None, config: dict[str, bytes] | None = None
    ) -> dict[str, Any]:
        files = {}
        for v in self.store.get_order(oid).plan["sub_versions"]:
            name = f"tsf_{v['name']}.zip"
            files[v["letter"]] = self.upload(oid, name, {"demo-core/app.jar": f"{name} {number}".encode()})
        builds: dict[str, Any] = {"app": {"build_id": number, "files": files}}
        if sql:
            builds["sql"] = {"files": {"": self.upload(oid, "database-DEMO.zip", sql)}}
        if config:
            builds["config"] = {"build_id": number, "files": {"": self.upload(oid, "config.zip", config)}}
        return builds

    def package(self, oid: str) -> tuple[dict[str, list[str]], list[str]]:
        self.site.wait(oid, "INGEST", "HUMAN_TASK")
        package = self.store.get_order(oid).plan["package"]
        files = {p["folder"]: [f["rel"] for f in p["files"]] for p in package["versions"]}
        return files, [w["code"] for w in package["warnings"]]


    def seal(self, oid: str) -> None:
        self.package(oid)
        for task in ("start_check", "developer_check"):
            assert self.release.record(oid, task) == 200
        self.release.approve_ready(oid)


@pytest.fixture
def on_site(release: SummaryRelease) -> OnSite:
    return OnSite(release)


def test_the_package_looks_like_the_one_on_site(on_site: OnSite) -> None:
    release = on_site.release
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", config="DEMO-3", files="db/a.sql"))
    config = {
        f"{BASE}/{region}/应用级配置/tool/base/{name}": region.encode()
        for region in REGIONS.values()
        for name in ("a.yml", "参数表.xlsx")
    }
    builds = on_site.builds(oid, "10", {"db/a.sql": b"1"}, config)
    # Y and O exchanged; and the archive of another version.
    y, o = builds["app"]["files"]["Y"], builds["app"]["files"]["O"]
    swapped = builds | {"app": {"build_id": "10", "files": {**builds["app"]["files"], "Y": o, "O": y}}}
    assert f"应该是 {y}，现在是 {o}" in release.refused(oid, "BUILD", builds=swapped)
    release.fill(oid, "BUILD", builds=builds)
    files, warnings = on_site.package(oid)
    assert not warnings
    docs = set(SITE_DOCS)
    for name in (VY, VO, VM):
        own = {f"exe/tsf_{name}.zip", *(f"exe/应用级配置/tool/base/{f}" for f in ("a.yml", "参数表.xlsx"))}
        assert set(files[name]) == docs | own | ({"exe/script/database-DEMO.zip"} if name == VY else set())


def test_without_the_first_version_the_sql_goes_to_the_next_and_people_are_told(on_site: OnSite) -> None:
    oid = on_site.to_build(BASE, "OM", summary=form(sql="DEMO-2", files="db/a.sql\ndb/b.sql"))
    on_site.release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1", "old.sql": b"1"}))
    files, warnings = on_site.package(oid)
    assert ["exe/script/database-DEMO.zip" in files[n] for n in (VO, VM)] == [True, False]
    assert warnings == ["PLACED_ELSEWHERE", "LISTED_FILE_ABSENT", "FILE_NOT_LISTED"]


def test_configuration_of_one_archive_may_leave_out_a_version(on_site: OnSite) -> None:
    release = on_site.release
    oid = on_site.to_build(BASE, summary=form(config="DEMO-3"))
    root = f"{BASE}/亚太/应用级配置"
    builds = on_site.builds(oid, "10", None, {f"{root}/a.yml": b"1", f"{root}/a.xlsx": b"1"})
    builds["config"]["without"] = ["Y", "O", "M"]
    assert "每个子版本都勾" in release.refused(oid, "BUILD", builds=builds)
    builds["config"]["without"] = ["O", "M"]
    release.fill(oid, "BUILD", builds=builds)
    files, warnings = on_site.package(oid)
    assert [any("应用级配置" in f for f in files[n]) for n in (VY, VO, VM)] == [True, False, False]
    assert warnings == ["VERSION_NOT_CONCERNED"] * 2


def test_configuration_that_was_waived_but_is_there_stops(on_site: OnSite) -> None:
    oid = on_site.to_build(BASE, summary=form(config="DEMO-3"))
    there = {f"{BASE}/{r}/应用级配置/a.yml": b"1" for r in REGIONS.values()}
    builds = on_site.builds(oid, "10", None, there)
    builds["config"]["without"] = ["M"]
    on_site.release.fill(oid, "BUILD", builds=builds)
    on_site.site.wait(oid, "PACKAGE", "ARTIFACT_LAYOUT_MISMATCH")
    assert "不涉及" in str(on_site.store.get_order(oid).reason_message)


def test_sql_is_new_in_a_functional_version_and_complete_in_the_formal_one(on_site: OnSite) -> None:
    release, store = on_site.release, on_site.store
    first = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(first, "BUILD", builds=on_site.builds(first, "10", {"a.sql": b"1"}))
    on_site.seal(first)

    last = on_site.to_build(
        BASE + ".01", summary=form(sql="DEMO-4", config="DEMO-3", files="db/b.sql"), formal_version=FORMAL
    )
    page = on_site.site.opener.get(f"/orders/{last}").text
    assert "数据库备单 DEMO-2" in page and 'value="DEMO-4"' in page
    config = {f"{BASE}.01/{r}/应用级配置/a{e}": r.encode() for r in REGIONS.values() for e in (".yml", ".xlsx")}
    leftover = on_site.builds(last, "20", {"a.sql": b"1"}, config)
    assert "上一次留在目录里" in release.refused(last, "BUILD", builds=leftover)
    release.fill(last, "BUILD", builds=on_site.builds(last, "20", {"b.sql": b"1"}, config))
    assert on_site.package(last)[1] == []

    formal = on_site.to_build(FORMAL, same_build=True, summary="")
    page = on_site.site.opener.get(f"/orders/{formal}").text
    assert ">DEMO-4\nDEMO-2</textarea>" in page and "不要在测试环境再执行" in page
    # Only the configuration keeps the number of the functional version.
    assert page.count('data-build-id value="20"') == 2 and "构建编号已经从那张单带出来" in page
    assert page.count("这一份用功能版本号，不要用正式版本号") == 1
    assert f"从构建机下载 {BASE}.01 这个文件夹" in page
    # The table of parameters is exported once for each version, under the number with its letter.
    assert f"分别填 {VY}.01、{VO}.01、{VM}.01。" in page
    # Rules that no longer fit the version number must not take the page down.
    shipped = release.template.read_text(encoding="utf-8")
    rule = r"after: '_V\d+(\.\d+)+'"
    assert rule in shipped
    release.template.write_text(shipped.replace(rule, "after: '_W[0-9]+'"), encoding="utf-8")
    broken = on_site.site.opener.get(f"/orders/{formal}")
    assert broken.status_code == 200 and "每个实例一次，版本号里的字母要对应。" in broken.text
    release.template.write_text(shipped, encoding="utf-8")
    # The number is that of the shared build; only the database archive was made by itself.
    part = on_site.builds(formal, "20", {"b.sql": b"1"}, config)
    assert "全量包" in release.refused(formal, "BUILD", builds=part)
    release.fill(formal, "BUILD", builds=on_site.builds(formal, "20", {"a.sql": b"1", "b.sql": b"1"}, config))
    files, warnings = on_site.package(formal)
    assert not warnings and "exe/script/database-DEMO.zip" in files["DEMO-G-APP_V01.1Y_SP"]
    assert store.get_order(formal).plan["full_kinds"] == ["数据库"]


def test_an_old_database_archive_is_refused_after_the_tickets_changed(on_site: OnSite) -> None:
    release, site = on_site.release, on_site.site
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2"))
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1"}))
    assert on_site.package(oid)[1] == ["NOT_COMPARED"]  # the list names no SQL file

    def back(step: str) -> None:
        assert site.opener.post(f"/api/orders/{oid}/send-back", json={"step": step}).status_code in (200, 202)
        site.wait(oid, step, "MANUAL_STEP")

    back("COLLECT_PLAN")
    release.fill(oid, "COLLECT_PLAN", summary=form(sql="DEMO-2,DEMO-5"))
    site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    site.upload(site.opener, oid, "docs.zip", zipped(SITE_DOCS))
    release.fill(oid, "CHECK_MATERIALS", file="docs.zip")
    site.wait(oid, "BUILD", "MANUAL_STEP")
    assert "备单号改动之前" in release.refused(oid, "BUILD", builds=on_site.builds(oid, "11", {"a.sql": b"1"}))
    # Another order recognises it too, although this one has no build any more.
    other = on_site.to_build(BASE + ".01", summary=form(sql="DEMO-4"))
    assert "上一次留在目录里" in release.refused(other, "BUILD", builds=on_site.builds(other, "20", {"a.sql": b"1"}))


def test_a_cancelled_order_does_not_keep_its_database_archive(on_site: OnSite) -> None:
    first = on_site.to_build(BASE, summary=form(sql="DEMO-2"))
    on_site.release.fill(first, "BUILD", builds=on_site.builds(first, "10", {"a.sql": b"1"}))
    on_site.package(first)
    answer = on_site.site.opener.post(f"/api/orders/{first}/action", json={"action": "cancel"})
    assert answer.status_code in (200, 202), answer.text
    again = on_site.to_build(BASE + ".01", summary=form(sql="DEMO-2"))
    on_site.release.fill(again, "BUILD", builds=on_site.builds(again, "20", {"a.sql": b"1"}))


def test_only_a_sealed_order_has_brought_its_sql(on_site: OnSite) -> None:
    release, store = on_site.release, on_site.store
    first = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    last = on_site.to_build(BASE + ".01", summary=form(sql="DEMO-4"), formal_version=FORMAL)
    page = on_site.site.opener.get(f"/orders/{last}").text
    assert ">DEMO-4\nDEMO-2</textarea>" in page and "还没有封版" in page and "以前的版本已经出过" not in page
    release.fill(first, "BUILD", builds=on_site.builds(first, "10", {"a.sql": b"1"}))
    on_site.seal(first)
    # The same number once more: this version brings only what is new under it, the formal one needs all.
    more = on_site.to_build(BASE + ".02", summary=form(sql="DEMO-2,DEMO-4", files="db/b.sql"), formal_version=FORMAL)
    held = store.get_order(more).plan["held_back"]
    assert held["kinds"] == ["数据库"] and held["tickets"] == {} and held["files"] == ["db/a.sql"]


def locked(files: dict[str, bytes]) -> bytes:
    """A zip whose first member says that it is encrypted."""
    data = bytearray(zipped(files))
    data[6] |= 1
    data[data.find(b"PK\x01\x02") + 8] |= 1
    return bytes(data)


def test_the_formal_version_needs_all_sql_when_an_earlier_order_is_sealed_later(on_site: OnSite) -> None:
    release, store = on_site.release, on_site.store
    first = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(first, "BUILD", builds=on_site.builds(first, "10", {"a.sql": b"1"}))
    last = on_site.to_build(BASE + ".01", summary=form(sql="DEMO-4", files="db/b.sql"), formal_version=FORMAL)
    on_site.seal(first)
    release.fill(last, "BUILD", builds=on_site.builds(last, "20", {"b.sql": b"1"}))
    on_site.package(last)
    formal = on_site.to_build(FORMAL, same_build=True, summary="")
    assert store.get_order(formal).plan["full_kinds"] == ["数据库"]
    part = on_site.builds(formal, "20", {"b.sql": b"1"})
    assert "全量包" in release.refused(formal, "BUILD", builds=part)


def test_going_back_does_not_undo_what_was_sealed(on_site: OnSite) -> None:
    release, store, site = on_site.release, on_site.store, on_site.site
    first = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(first, "BUILD", builds=on_site.builds(first, "10", {"a.sql": b"1"}))
    on_site.seal(first)
    assert site.opener.post(f"/api/orders/{first}/send-back", json={"step": "COLLECT_PLAN"}).status_code in (200, 202)
    site.wait(first, "COLLECT_PLAN", "MANUAL_STEP")
    release.fill(first, "COLLECT_PLAN", summary=form(sql="DEMO-2,DEMO-5", files="db/a.sql\ndb/c.sql"))
    last = on_site.to_build(BASE + ".01", summary=form(sql="DEMO-4", files="db/b.sql"), formal_version=FORMAL)
    held = store.get_order(last).plan["held_back"]
    # What it lists since then nobody had yet.
    assert held["tickets"] == {"数据库": ["DEMO-2"]} and held["waiting"] == {"数据库": ["DEMO-5"]}
    assert held["files"] == ["db/a.sql"] and held["kinds"] == ["数据库"]


def test_the_same_database_archive_after_a_new_build_is_mentioned(on_site: OnSite) -> None:
    release, site = on_site.release, on_site.site
    oid = on_site.to_build(BASE, summary=form(sql="DEMO-2", files="db/a.sql"))
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "10", {"a.sql": b"1"}))
    assert on_site.package(oid)[1] == []
    assert site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code in (200, 202)
    site.wait(oid, "BUILD", "MANUAL_STEP")
    release.relay.stored = {}  # as if the administrator had removed the unsealed files
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "11", {"a.sql": b"1"}))
    assert on_site.package(oid)[1] == ["USED_BEFORE"]


@pytest.mark.parametrize("each", [True, False])
def test_an_archive_from_before_the_configuration_changed_is_not_kept(on_site: OnSite, each: bool) -> None:
    release = on_site.release
    shipped = release.template.read_text(encoding="utf-8")
    keep = 'keep: "tsf_{version}.zip"'
    assert keep in shipped and "archive: each" in shipped
    old = shipped.replace(keep, "match: ['*.none']")
    release.template.write_text(old if each else old.replace("archive: each", "archive: one"), encoding="utf-8")
    oid = on_site.to_build(BASE, summary=form())
    files = {x: f"any{x}.zip" for x in ("YOM" if each else [""])}
    for name in files.values():
        on_site.site.upload(on_site.site.filler, oid, name, locked({"a.jar": b"1"}))
    release.fill(oid, "BUILD", builds={"app": {"build_id": "10", "files": files}})
    on_site.site.wait(oid, "PACKAGE", "PACKAGE_EXTRACT_FAILED")
    release.template.write_text(shipped, encoding="utf-8")
    release.retry(oid)
    on_site.site.wait(oid, "PACKAGE", "CONFIG_CHANGED")


def test_a_locked_archive_and_the_same_files_everywhere(on_site: OnSite) -> None:
    release = on_site.release
    oid = on_site.to_build(BASE, summary=form(config="DEMO-3"))
    config = {f"{BASE}/{r}/应用级配置/a{e}": b"same" for r in REGIONS.values() for e in (".yml", ".xlsx")}
    builds = on_site.builds(oid, "10", None, config)
    name = builds["app"]["files"]["Y"]
    on_site.site.upload(on_site.site.filler, oid, name, locked({"a.jar": b"1"}))
    release.fill(oid, "BUILD", builds=builds)
    on_site.site.wait(oid, "PACKAGE", "PACKAGE_EXTRACT_FAILED")
    assert "加了密码" in on_site.store.get_order(oid).reason_message
    release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"})
    on_site.site.wait(oid, "BUILD", "MANUAL_STEP")
    release.fill(oid, "BUILD", builds=on_site.builds(oid, "11", None, config))
    assert on_site.package(oid)[1] == ["SAME_CONTENT"]


def test_documents_in_two_folders() -> None:
    rules = load_document_rules(
        {
            "folders": {"task": "indoc", "manuals": "reldoc"},
            "manuals": ["安装手册", "维护手册 不含 附件"],
            "manuals_when": {"数据库": ["数据库手册(甲)"]},
            "task": ["说明"],
        }
    )
    assert rules is not None
    names = ["indoc/说明.docx", "reldoc/安装手册.doc", "reldoc/维护手册附件.docx"]
    assert missing_documents(names, ["DEMO-T1"], rules, formal=False) == ["维护手册 不含 附件"]
    names.append("reldoc/维护手册.doc")
    assert missing_documents(names, ["DEMO-T1"], rules, formal=False) == []
    assert missing_documents(names, ["DEMO-T1"], rules, formal=False, kinds=["数据库"]) == ["数据库手册(甲)"]
    names.append("reldoc/数据库手册（甲）.docx")
    assert missing_documents(names, ["DEMO-T1"], rules, formal=False, kinds=["数据库"]) == []
    # With two tasks every one has to be found, but a document without a number may be for both.
    two = ["DEMO-T1", "DEMO-T2"]
    assert missing_documents(names, two, rules, formal=False) == ["DEMO-T1 的任务文档", "DEMO-T2 的任务文档"]
    of_one = [*names, "indoc/DEMO-T1/a.doc", "indoc/DEMO-T2/a.doc"]
    assert missing_documents(of_one, two, rules, formal=False) == []
    refuse_other_folders(names, rules)
    for wrong in ("文档/indoc/a.doc", "Indoc/a.doc", "a.doc"):
        with pytest.raises(ValueError, match="第一层"):
            refuse_other_folders([*names, wrong], rules)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ('keep: "tsf_{version}.zip"', 'keep: "tsf_{version}"'),
        ("regions: {Y: 亚太, O: 欧非, M: 美洲}", "regions: {Y: 亚太}"),
        ("first_of: [Y, O, M]", "first_of: [Y, X]"),
        ("      build_id: false\n", ""),
        ("folders: {task: indoc, manuals: reldoc}", "folders: {task: indoc}"),
    ],
)
def test_mistakes_in_the_shipped_template_are_refused(tmp_path: Path, old: str, new: str) -> None:
    text = (PACKAGING / "site" / "package-template.yaml").read_text(encoding="utf-8")
    assert old in text
    (tmp_path / "t.yaml").write_text(text.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        load_package_template(tmp_path / "t.yaml")
