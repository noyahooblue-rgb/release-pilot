"""One order for Y, O and M: names, contents, intake, one approval, and a push that is really done."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_manual_steps import Site

from pilot.adapters.version_relay import RelayConflictError, RelayNotFoundError, VersionRelayError
from pilot.core.state_machine import Order, Stage
from pilot.steps.ingest_and_publish import run_ingest_and_seal, run_publish_step
from pilot.steps.manual_results import version_digest
from pilot.steps.package_release import load_package_template, sha256_stream
from pilot.steps.sub_versions import LayoutError, SubVersion, load_shape, place_files

BASE = "DEMO-ABC-APP_V01.1_B44"
VY, VO, VM = (f"DEMO-ABC-APP_V01.1{x}_B44" for x in "YOM")
LAYER = "DEMO/B44/DEMO-ABC"
TEMPLATE = r"""
packaging:
  version_buckets:
    - {prefix: DEMO-ABC-, bucket: DEMO-ABC, formal: false}
  sub_versions: {letters: [Y, O, M], after: '_V\d+(\.\d+)+'}
  pipelines:
    - {id: source, name: 源码流水线}
    - {id: script, name: 脚本流水线, archive: each, required: false}
  contents:
    - {pipeline: source, from: "{version}", to: 01_app}
    - {pipeline: source, from: common, to: 01_app/common}
    - {pipeline: script, from: "", to: 02_sql}
"""
SOURCE = {f"{v}/app.jar": v.encode() for v in (VY, VO, VM)} | {"common/lib.jar": b"shared"}


def zipped(files: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, content in files.items():
            # A fixed time: the same files give the same archive, whenever a test makes it.
            zf.writestr(zipfile.ZipInfo(name), content)
    return buf.getvalue()


class Relay:
    """Answers like VersionRelay 0.9.0 (checked against its source): sessions, sealing, jobs."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict[str, Any]] = {}
        self.refs: dict[tuple[str, int], str] = {}
        self.stored: dict[str, dict[str, tuple[int, str]]] = {}
        self.sealed: set[str] = set()
        self.uploaded: set[str] = set()
        self.jobs: dict[str, dict[str, Any]] = {}
        self.pushes: list[list[str]] = []
        self.sent: list[str] = []
        self.fail_upload: str = ""
        #: What happens to the next pushes: each takes the folders and returns (state, uploaded ones).
        self.script: list[Callable[[list[str]], tuple[str, list[str]]]] = []
        self.busy: dict[str, Any] | None = None

    @contextmanager
    def ingest_slot(self) -> Iterator[None]:
        yield

    def close(self) -> None: ...

    def get_relay_status(self) -> dict[str, Any]:
        return {"api_version": "1.1"}

    def create_ingest(self, *, target_path: str, files: list[dict[str, Any]], attempt_no: int, **_: Any) -> dict[str, Any]:
        sid = self.refs.get((target_path, attempt_no))
        if sid:
            return {"session_id": sid, "status": self.sessions[sid]["status"], "replayed": True}
        if target_path in self.sealed:
            raise RelayConflictError("版本已封版", status_code=409, code="version_sealed")
        sid = f"ing-{len(self.sessions)}"
        self.sessions[sid] = {"status": "receiving", "path": target_path, "got": {}}
        self.refs[(target_path, attempt_no)] = sid
        return {"session_id": sid, "status": "receiving"}

    def upload_file_resumable(self, *, session_id: str, rel_path: str, file_path: Path, **_: Any) -> int:
        s = self.sessions[session_id]
        if s["status"] != "receiving":
            raise RelayConflictError("会话已结束", status_code=409, code="session_closed")
        if self.fail_upload and self.fail_upload in s["path"]:
            raise VersionRelayError("网络中断")
        self.sent.append(s["path"].rsplit("/", 1)[1])
        s["got"][rel_path] = sha256_stream(file_path)
        return 0

    def complete_ingest(self, session_id: str) -> dict[str, Any]:
        s = self.sessions[session_id]
        s["status"] = "ingested"
        self.stored[s["path"]] = s["got"]
        return {}

    def seal(self, *, path: str, publish: bool, folders: list[str] | None = None, **_: Any) -> dict[str, Any]:
        if not publish:
            self.sealed |= {p for p in self.stored if p.startswith(f"{path}/")}
            return {"status": "needs_action", "manifest_sha256": "layer"}  # that of an older push
        if self.busy is not None:
            return dict(self.busy)
        assert folders, "without folders the relay pushes the whole layer, other orders included"
        self.pushes.append(list(folders))
        state, done = self.script.pop(0)(folders) if self.script else ("published", folders)
        self.uploaded |= set(done)
        job = {"job_id": f"pub-{len(self.pushes)}", "status": state, "jfrog": {"folders": folders}}
        if state == "needs_action":
            job["reason_code"] = "部分完成：有的没传成"
        self.jobs[job["job_id"]] = job
        return {"job_id": job["job_id"], "status": "publishing"}

    def get_job_status(self, job_id: str) -> dict[str, Any]:
        if job_id not in self.jobs:
            raise RelayNotFoundError("没有这个任务", status_code=404, code="job_not_found")
        return self.jobs[job_id]

    def get_version_status(self, path: str) -> dict[str, Any]:
        if path not in self.stored:
            return {"status": "sealed"}
        files = [{"rel": r, "size": n, "sha256": h} for r, (n, h) in self.stored[path].items()]
        name = path.rsplit("/", 1)[1]
        folder = {"name": name, "status_key": "uploaded" if name in self.uploaded else "not_uploaded"}
        if path in self.sealed:
            folder["digest"] = version_digest(files)
        return {"folder": folder, "manifest_sha256": "layer"}


class Release:
    """A site with three sub-versions and a relay of its own; the steps run one at a time."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, template: str = TEMPLATE) -> None:
        self.site = Site(tmp_path)
        (tmp_path / "site" / "package-template.yaml").write_text(template, encoding="utf-8")
        self.store = self.site.services.orders
        self.relay = Relay()
        self.work = tmp_path / "data" / "work" / "packages"
        monkeypatch.setattr(self.site.services.pipeline.manual, "_relay", lambda: self.relay)

    def open(self, **body: Any) -> str:
        made = self.site.opener.post(
            "/api/orders", json={"version_name": BASE, "plan": {"batch": "B44"}, **body}
        )
        assert made.status_code == 201, made.text
        return str(made.json()["id"])

    def to_build(self, **body: Any) -> str:
        oid = self.open(**body)
        site = self.site
        assert site.opener.post(f"/api/orders/{oid}/start").status_code == 202
        site.wait(oid, "COLLECT_PLAN", "MANUAL_STEP")
        row = f"demo-core\tdemo/core\trel\t{'1' * 40}\tdocs/a.md\t是"
        assert site.fill(site.opener, oid, "COLLECT_PLAN", entries=row).status_code == 200
        site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
        site.upload(site.opener, oid, "a.md", b"manual")
        assert site.fill(site.opener, oid, "CHECK_MATERIALS", confirmed=True).status_code == 200
        site.wait(oid, "BUILD", "MANUAL_STEP")
        return oid

    def build(self, oid: str, files: dict[str, bytes], build_id: str = "7") -> Any:
        self.site.upload(self.site.filler, oid, "source.zip", zipped(files))
        source = {"build_id": build_id, "files": {"": "source.zip"}}
        return self.site.fill(self.site.filler, oid, "BUILD", builds={"source": source})

    def to_ingest(self, files: dict[str, bytes] | None = None, **body: Any) -> str:
        oid = self.to_build(**body)
        done = self.build(oid, files or SOURCE)
        assert done.status_code == 200, done.text
        self.site.wait(oid, "INGEST", "MANUAL_STEP")
        return oid

    def ingest(self, oid: str) -> Order:
        self.store.manual_action(oid, action="retry", actor="opener")
        return run_ingest_and_seal(self.store, oid, self.relay, work_root=self.work)  # type: ignore[arg-type]

    def approve(self, oid: str) -> None:
        self.store.approve(oid, approver="approver", confirm_version_name=BASE)

    def publish(self, oid: str, **kwargs: Any) -> Order:
        return run_publish_step(  # type: ignore[arg-type]
            self.store, oid, self.relay, actor="approver", sleep_fn=lambda _: None, **kwargs
        )

    def to_publish(self) -> str:
        oid = self.to_ingest()
        assert self.ingest(oid).stage == Stage.PENDING_APPROVAL
        self.approve(oid)
        return oid


@pytest.fixture
def release(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Release:
    return Release(tmp_path, monkeypatch)


# ---- names and contents ------------------------------------------------------------


def test_an_order_names_its_sub_versions(release: Release) -> None:
    order = release.store.get_order(release.open())
    assert [v["name"] for v in order.plan["sub_versions"]] == [VY, VO, VM]
    page = release.site.opener.get(f"/orders/{order.id}").text
    assert f"子版本：{VY}、{VO}、{VM}" in page
    assert 'name="letter" value="M"' in release.site.opener.get("/").text

    def refused(**body: Any) -> str:
        answer = release.site.opener.post("/api/orders", json=body)
        assert answer.status_code == 400
        return str(answer.json()["detail"])

    assert "不带子版本字母" in refused(version_name=VY)
    assert "对不上" in refused(version_name="DEMO-ABC-APP")
    assert "至少选一个" in refused(version_name="DEMO-ABC-APP_V01.2_B44", letters=[])
    assert "sub_versions" in refused(version_name="DEMO-ABC-APP_V01.2_B44", plan={"sub_versions": []})


def test_every_file_goes_to_its_own_sub_version(release: Release) -> None:
    oid = release.to_build()
    site = release.site
    site.upload(site.filler, oid, "source.zip", zipped(SOURCE))
    source = {"build_id": "7", "files": {"": "source.zip"}}
    page = site.filler.get(f"/orders/{oid}").text
    assert "源码流水线" in page and "O 版产物 zip" in page and "source.zip" in page

    # The optional pipeline gives one archive for each sub-version, all or none.
    for x in "YO":
        site.upload(site.opener, oid, f"script_{x}.zip", zipped({"a.sql": x.encode()}))
    script = {"build_id": "7", "files": {"Y": "script_Y.zip", "O": "script_O.zip"}}
    lacking = site.fill(site.filler, oid, "BUILD", builds={"source": source, "script": script})
    assert lacking.status_code == 400 and "脚本流水线 M" in lacking.json()["detail"]
    script["files"]["M"] = "script_O.zip"  # type: ignore[index]
    twice = site.fill(site.filler, oid, "BUILD", builds={"source": source, "script": script})
    assert twice.status_code == 400 and "选了两次" in twice.json()["detail"]
    site.upload(site.opener, oid, "script_M.zip", zipped({"a.sql": b"M"}))
    script["files"]["M"] = "script_M.zip"  # type: ignore[index]
    done = site.fill(site.filler, oid, "BUILD", builds={"source": source, "script": script})
    assert done.status_code == 200, done.text

    site.wait(oid, "INGEST", "MANUAL_STEP")
    package = release.store.get_order(oid).plan["package"]
    assert [p["target_path"] for p in package["versions"]] == [f"{LAYER}/{v}" for v in (VY, VO, VM)]
    for part, name in zip(package["versions"], (VY, VO, VM), strict=True):
        root = release.work / part["order_rel_dir"]
        assert {f["rel"] for f in part["files"]} == {
            "01_app/app.jar",
            "01_app/common/lib.jar",
            "02_sql/a.sql",
            "02_sql/demo-core_sql_manifest.txt",
            "03_doc/demo-core_a.md",
        }
        assert (root / "01_app/app.jar").read_bytes() == name.encode()
        assert part["files"][0]["sha256"] == sha256_stream(root / "01_app/app.jar")[1]
    assert not package["warnings"]
    assert not list(release.work.rglob(".unpacked"))

    # Whoever gave any of the archives may not approve the release.
    page = site.approver.get(f"/orders/{oid}").text
    assert f"{LAYER}/{VM}" in page
    from pilot.core.human_steps import result_fillers

    assert result_fillers(release.store.get_order(oid).plan) == {"filler", "opener"}


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({**SOURCE, "readme.txt": b"x"}, "readme.txt"),
        ({k: v for k, v in SOURCE.items() if VM not in k}, f"{VM} 没有拿到自己的文件"),
        ({**SOURCE, f"{VY}/common/lib.jar": b"other"}, "同一个位置"),
    ],
)
def test_an_archive_that_does_not_fit_the_rules_stops(
    release: Release, files: dict[str, bytes], message: str
) -> None:
    oid = release.to_build()
    assert release.build(oid, files).status_code == 200
    release.site.wait(oid, "PACKAGE", "ARTIFACT_LAYOUT_MISMATCH")
    assert message in release.store.get_order(oid).reason_message
    # The wrong archive can be replaced: back to the build, another number, and on.
    assert release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 200
    assert release.build(oid, SOURCE, build_id="8").status_code == 200
    release.site.wait(oid, "INGEST", "MANUAL_STEP")


def test_the_same_application_twice_is_pointed_out(release: Release) -> None:
    same = {f"{v}/app.jar": b"same" for v in (VY, VO)} | {f"{VM}/app.jar": b"other"}
    oid = release.to_ingest(same)
    assert release.ingest(oid).stage == Stage.PENDING_APPROVAL
    page = release.site.approver.get(f"/orders/{oid}").text
    assert f"{VO} 和 {VY} 的应用文件完全一样" in page
    assert all(name in page for name in (VY, VO, VM))


def test_the_most_specific_directory_decides() -> None:
    shape = load_shape(
        {
            "sub_versions": {"letters": ["Y", "M"], "after": "V1"},
            "pipelines": [{"id": "p", "name": "p"}],
            "contents": [
                {"pipeline": "p", "from": "", "to": "all"},
                {"pipeline": "p", "from": "{letter}", "to": "own"},
            ],
        }
    )
    assert shape is not None
    y, m = SubVersion("Y", "V1Y"), SubVersion("M", "V1M")
    placed, _ = place_files(["Y/a", "M/a", "x/a"], list(shape.contents), "V1", [y, m])
    assert placed == {"Y/a": [(y, "own/a")], "M/a": [(m, "own/a")], "x/a": [(y, "all/x/a"), (m, "all/x/a")]}
    with pytest.raises(LayoutError, match="V1M"):
        place_files(["Y/a", "x/a"], list(shape.contents), "V1", [y, m])
    # An order without M: its files are neither anybody else's nor in the way.
    placed, left_out = place_files(["Y/a", "M/a", "x/a"], list(shape.contents), "V1", [y], [m])
    assert placed == {"Y/a": [(y, "own/a")], "x/a": [(y, "all/x/a")]} and left_out == {"V1M": 1}
    # What everybody gets is not a file of its own, even when there is only one sub-version.
    with pytest.raises(LayoutError, match="V1Y"):
        place_files(["x/a", "M/a"], list(shape.contents), "V1", [y], [m])
    # M's directory is spelled differently: its files went to Y like the common ones, so say it (0 found).
    placed, left_out = place_files(["Y/a", "m/a"], list(shape.contents), "V1", [y], [m])
    assert placed["m/a"] == [(y, "all/m/a")] and left_out == {"V1M": 0}
    assert place_files(["Y/a"], list(shape.contents), "V1", [y], [m])[1] == {}


def test_a_sub_version_that_was_not_chosen_stays_out_and_the_approver_is_told(release: Release) -> None:
    oid = release.to_ingest(letters=["Y", "O"])
    package = release.store.get_order(oid).plan["package"]
    assert [p["folder"] for p in package["versions"]] == [VY, VO]
    assert not any("M_B44" in f["rel"] for p in package["versions"] for f in p["files"])
    told = {w["code"]: w["message"] for w in package["warnings"]}
    assert f"{VM}，产物里它的 1 个文件没有带上" in told["NOT_SELECTED"]
    assert "脚本流水线" in told["PIPELINE_NOT_USED"]


def test_build_output_never_shares_a_name_with_what_the_platform_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    release = Release(tmp_path, monkeypatch, TEMPLATE.replace("to: 01_app/common", "to: 03_doc"))
    oid = release.to_build()
    files = {**SOURCE, "common/demo-core_a.md": b"theirs"}
    assert release.build(oid, files).status_code == 200
    release.site.wait(oid, "PACKAGE", "ARTIFACT_LAYOUT_MISMATCH")
    assert "03_doc/demo-core_a.md" in release.store.get_order(oid).reason_message


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("letters: [Y, O, M]", "letters: [Y, y]"),
        (r"after: '_V\d+(\.\d+)+'", "after: '('"),
        (r"after: '_V\d+(\.\d+)+'", "after: 'x*'"),
        ("{id: source, name: 源码流水线}", "{id: source, name: 源码流水线, archive: many}"),
        ("{id: source, name: 源码流水线}", "{id: source, name: 源码流水线, required: false}"),
        ("from: common", "from: ../common"),
        ("from: common", 'from: "{other}"'),
        ("from: common", 'from: "{version.name}"'),
        ("pipeline: script", "pipeline: nobody"),
        ("  sub_versions:", "  sub_version:"),
    ],
)
def test_a_wrong_template_is_refused(tmp_path: Path, old: str, new: str) -> None:
    assert old in TEMPLATE
    path = tmp_path / "t.yaml"
    path.write_text(TEMPLATE.replace(old, new), encoding="utf-8")
    with pytest.raises(ValueError):
        load_package_template(path)


# ---- builds ------------------------------------------------------------------------


def test_a_build_of_another_version_is_refused_but_its_number_in_another_pipeline_is_not(
    release: Release,
) -> None:
    release.to_ingest()
    other = release.to_build(version_name="DEMO-ABC-APP_V01.2_B44")
    files = {k.replace("V01.1", "V01.2"): v for k, v in SOURCE.items()}
    taken = release.build(other, files)
    assert taken.status_code == 400 and "另一张发版单" in taken.json()["detail"]
    assert release.build(other, files, build_id="8").status_code == 200


def test_going_back_gives_up_the_builds_of_every_pipeline(release: Release) -> None:
    oid = release.to_ingest()
    back = release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "COLLECT_PLAN"})
    assert back.status_code == 200, back.text
    order = release.store.get_order(oid)
    assert list(order.plan["dropped_builds"]) == ["source:7"]
    assert "sub_versions" in order.plan and "package" not in order.plan
    row = f"demo-core\tdemo/core\trel\t{'2' * 40}\tdocs/a.md\t是"
    release.site.fill(release.site.opener, oid, "COLLECT_PLAN", entries=row)
    release.site.wait(oid, "CHECK_MATERIALS", "MANUAL_STEP")
    release.site.fill(release.site.opener, oid, "CHECK_MATERIALS", confirmed=True)
    release.site.wait(oid, "BUILD", "MANUAL_STEP")
    stale = release.build(oid, SOURCE)
    assert stale.status_code == 400 and "旧清单" in stale.json()["detail"]


# ---- intake ------------------------------------------------------------------------


def test_only_the_version_that_failed_is_sent_again(release: Release) -> None:
    oid = release.to_ingest()
    release.relay.fail_upload = VM
    assert release.ingest(oid).reason_code == "RELAY_ERROR"
    release.relay.fail_upload = ""
    release.relay.sent.clear()
    assert release.ingest(oid).stage == Stage.PENDING_APPROVAL
    assert set(release.relay.sent) == {VM}


def test_a_layer_sealed_before_the_crash_counts_if_the_content_is_ours(release: Release) -> None:
    oid = release.to_ingest()
    release.ingest(oid)
    # The relay restarted and forgot its sessions; the platform never saw the answer.
    release.store.send_back(oid, "INGEST", actor="opener")
    release.relay.refs.clear()
    assert release.ingest(oid).stage == Stage.PENDING_APPROVAL

    release.store.send_back(oid, "INGEST", actor="opener")
    release.relay.stored[f"{LAYER}/{VO}"]["stray.txt"] = (1, "0" * 64)
    stopped = release.ingest(oid)
    assert stopped.reason_code == "version_sealed" and VO in stopped.reason_message


def test_intake_by_hand_compares_every_version(release: Release) -> None:
    oid = release.to_ingest()
    parts = release.store.get_order(oid).plan["package"]["versions"]
    for p in parts[:2]:
        release.relay.stored[p["target_path"]] = {f["rel"]: (f["size"], f["sha256"]) for f in p["files"]}
    release.relay.sealed = {p["target_path"] for p in parts}
    lacking = release.site.fill(release.site.opener, oid, "INGEST")
    assert lacking.status_code == 400 and VM in lacking.json()["detail"]
    release.relay.stored[parts[2]["target_path"]] = {
        f["rel"]: (f["size"], f["sha256"]) for f in parts[2]["files"]
    }
    assert release.site.fill(release.site.opener, oid, "INGEST").status_code == 200


# ---- push --------------------------------------------------------------------------


def test_all_three_are_pushed_with_one_approval(release: Release) -> None:
    oid = release.to_publish()
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert release.relay.pushes == [[VY, VO, VM]]


def test_one_letter_alone_never_pushes_the_whole_layer(release: Release) -> None:
    oid = release.to_ingest({k: v for k, v in SOURCE.items() if VM in k}, letters=["M"])
    assert release.ingest(oid).stage == Stage.PENDING_APPROVAL
    release.approve(oid)
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert release.relay.pushes == [[VM]]


def test_a_retry_pushes_only_what_is_missing(release: Release) -> None:
    oid = release.to_publish()
    release.relay.script = [lambda _: ("needs_action", [VY, VO])]
    stopped = release.publish(oid)
    assert (stopped.stage, stopped.reason_code) == (Stage.NEEDS_ACTION, "PUBLISH_NEEDS_ACTION")
    assert stopped.reason_message.startswith("部分完成")
    assert f"已推送：{VY}、{VO}；没推送：{VM}" in stopped.reason_message
    assert release.site.opener.post(f"/api/orders/{oid}/send-back", json={"step": "BUILD"}).status_code == 409

    release.store.manual_action(oid, action="retry", actor="opener")
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert release.relay.pushes == [[VY, VO, VM], [VM]]


def test_a_retry_first_looks_whether_the_relay_finished_by_itself(release: Release) -> None:
    oid = release.to_publish()
    release.relay.script = [lambda _: ("needs_action", [])]
    release.publish(oid)
    release.relay.uploaded = {VY, VO, VM}
    release.store.manual_action(oid, action="retry", actor="opener")
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert len(release.relay.pushes) == 1


def test_a_restart_does_not_push_a_failed_job_again(release: Release) -> None:
    oid = release.to_publish()
    release.relay.jobs["pub-0"] = {"status": "failed", "jfrog": {"folders": [VY, VO, VM]}}
    release.store.update_checkpoint(oid, checkpoint="PUBLISH_TRIGGERED", actor="x", external_ref="pub-0")
    assert release.publish(oid).reason_code == "PUBLISH_FAILED"
    assert release.relay.pushes == []


@pytest.mark.parametrize("theirs", [["DEMO-ABC-OTHER"], None, [VY]])
def test_somebody_elses_push_is_waited_for_and_never_counted(release: Release, theirs: list[str] | None) -> None:
    oid = release.to_publish()
    relay = release.relay
    relay.busy = {"job_id": "pub-other", "status": "publishing"}
    polls = []

    def status(job_id: str) -> dict[str, Any]:
        if job_id != "pub-other":
            return relay.jobs[job_id]
        polls.append(job_id)
        relay.busy = None if len(polls) > 2 else relay.busy
        info = {"folders": theirs} if theirs else {}
        return {"status": "publishing" if relay.busy else "published", "jfrog": info}

    relay.get_job_status = status  # type: ignore[method-assign]
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert len(polls) == 3 and relay.pushes == [[VY, VO, VM]]


def test_waiting_ends_and_a_finished_job_without_the_files_is_not_believed(release: Release) -> None:
    oid = release.to_publish()
    release.relay.script = [lambda _: ("published", [VY])]
    doubted = release.publish(oid)
    assert doubted.reason_code == "PUBLISH_NOT_CONFIRMED" and VM in doubted.reason_message

    release.store.manual_action(oid, action="retry", actor="opener")
    release.relay.script = [lambda _: ("publishing", [])]
    assert release.publish(oid, timeout_sec=0.05).reason_code == "PUBLISH_TIMEOUT"


def test_changed_content_is_not_pushed(release: Release) -> None:
    oid = release.to_publish()
    release.relay.stored[f"{LAYER}/{VO}"]["01_app/app.jar"] = (1, "0" * 64)
    stopped = release.publish(oid)
    assert stopped.reason_code == "VERSION_DIGEST_CHANGED" and VO in stopped.reason_message
    assert release.relay.pushes == []


def test_a_relay_that_is_away_for_a_moment_does_not_stop_the_push(
    release: Release, monkeypatch: pytest.MonkeyPatch
) -> None:
    oid = release.to_publish()
    known, away = release.relay.get_job_status, [httpx.ConnectError("away")] * 3

    def status(job_id: str) -> dict[str, Any]:
        if away:
            raise away.pop()
        return known(job_id)

    monkeypatch.setattr(release.relay, "get_job_status", status)
    assert release.publish(oid).stage == Stage.PUBLISHED
    assert len(release.relay.pushes) == 1


def test_a_layer_opened_again_by_another_order_is_named_as_such(release: Release) -> None:
    oid = release.to_publish()
    release.relay.sealed.clear()
    order = release.publish(oid)
    assert order.reason_code == "VERSION_NOT_SEALED" and not release.relay.pushes
    release.relay.sealed |= set(release.relay.stored)
