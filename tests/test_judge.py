"""Decision points: every model fault ends with a person, and nothing leaves where it may not go."""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from pilot.adapters.build_platform import load_build_labels
from pilot.core.audit import AuditLogger
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.judge import AlreadyAnsweredError, JudgeMode, JudgeService, JudgeSetting
from pilot.core.model_client import (
    CircuitBreaker,
    DataClass,
    ModelCallError,
    ModelClient,
    ModelEndpoint,
)
from pilot.core.sanitize import SecretRedactor
from pilot.core.state_machine import OrderStore, Stage
from pilot.steps.failure_analysis import (
    JUDGE_BUILD_FAILURE,
    classify_build_log,
    excerpt_log,
)
from pilot.steps.run_build import run_build_step
from pilot.web.app import CSRF_HEADER_NAME, create_app

DEMO_LABELS = Path(__file__).resolve().parents[1] / "config" / "demo-build-labels.yaml"
J = JUDGE_BUILD_FAILURE.id
LOG = "[ERROR] mirror.example.invalid returned 502 Bad Gateway while fetching parent pom"
#: The shipped point stops at suggest; the machinery is tested with one that may go on to auto.
SPEC = replace(JUDGE_BUILD_FAILURE, max_mode=JudgeMode.AUTO)
QUOTE = "returned 502 Bad Gateway"

INSIDE = ModelEndpoint(name="inside", base_url="http://model.example.invalid/v1", model="demo", internal=True)
SPARE = ModelEndpoint(name="spare", base_url="http://spare.example.invalid/v1", model="demo", internal=True)
OUTSIDE = ModelEndpoint(name="outside", base_url="https://api.example.invalid/v1", model="demo")


def inside(_host: str) -> list[str]:
    return ["fd00::5"]


def reply(choice: str = "env", quotes: list[str] | None = None) -> httpx.Response:
    content = json.dumps({"choice": choice, "quotes": [QUOTE] if quotes is None else quotes})
    return httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


class Rig:
    """A service whose models are played by ``handler``; background work runs when asked."""

    def __init__(
        self,
        tmp_path: Path,
        handler: Callable[[httpx.Request], httpx.Response],
        *,
        mode: JudgeMode = JudgeMode.AUTO,
        endpoints: tuple[ModelEndpoint, ...] = (INSIDE,),
        earned: int = 100,
    ) -> None:
        self.requests: list[httpx.Request] = []
        self.jobs: list[Callable[[], None]] = []
        self.now = 0.0
        self.redactor = SecretRedactor()
        self.db = Database(tmp_path / "judge.db")
        self.audit = AuditLogger(self.db, self.redactor)

        def record(request: httpx.Request) -> httpx.Response:
            self.requests.append(request)
            return handler(request)

        self.service = JudgeService(
            self.db,
            self.redactor,
            self.audit,
            specs=[SPEC],
            endpoints=endpoints,
            settings={J: JudgeSetting(mode, tuple(e.name for e in endpoints))},
            client=ModelClient(transport=httpx.MockTransport(record), resolve=inside),
            breaker=CircuitBreaker(clock=lambda: self.now),
            sleep=lambda _s: None,
            background=self.jobs.append,
        )
        for endpoint in endpoints:
            for i in range(earned):
                answer = "code" if i % 2 else "env"
                self.history(endpoint, i, answer, answer)

    def history(self, endpoint: ModelEndpoint, i: int, model: str = "env", human: str = "env") -> None:
        key = self.service._model_key(SPEC, endpoint)
        with self.db.transaction() as conn:
            conn.execute(
                "INSERT INTO decisions (judge_id, mode, prompt_version, input_sha256, case_key, "
                "model_choice, model_key, human_choice, created_at) "
                "VALUES (?, 'shadow', '1', '', ?, ?, ?, ?, '2026')",
                (J, f"case-{i}", model, key, human),
            )


# ---- rules -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("log", "expected"),
    [
        ("[WARN] Read timed out, retrying\n[ERROR] No space left on device", "env_disk_full"),
        ("[WARN] AssertionErrorHandler registered\n[ERROR] agent-1 went offline", "env_node_offline"),
        ("[ERROR] cannot find symbol\n[ERROR] No space left on device", "unknown"),
        ("2026-01-01 10:00:00 WARN Connection timed out\nsomething else", "unknown"),
    ],
)
def test_classifier_ignores_warnings_and_never_guesses_between_code_and_environment(
    log: str, expected: str
) -> None:
    assert classify_build_log(log)[0] == expected


def test_excerpt_keeps_the_trouble_and_the_end_of_a_long_log() -> None:
    noise = [f"[INFO] step {i}" for i in range(5000)]
    noise[100] = "[ERROR] the real cause"
    text = excerpt_log("\n".join(noise))
    assert "the real cause" in text and "step 4999" in text and "step 2000" not in text
    assert len(excerpt_log("\n".join(["[ERROR] x" * 30] * 5000))) <= 8000


# ---- modes -------------------------------------------------------------------------------


def test_a_rule_decides_without_asking_the_model(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply())
    verdict = rig.service.decide(J, LOG, rule_choice="code")
    assert (verdict.choice, verdict.source) == ("code", "rule")
    assert rig.requests == []


def test_manual_is_the_default_and_calls_no_model(tmp_path: Path) -> None:
    assert JudgeSetting().mode == JudgeMode.MANUAL
    rig = Rig(tmp_path, lambda _r: reply(), mode=JudgeMode.MANUAL)
    assert rig.service.decide(J, LOG).needs_human
    assert rig.requests == [] and rig.jobs == []


def test_auto_uses_the_answer_and_suggest_only_shows_it(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply())
    verdict = rig.service.decide(J, LOG, order_id="o1")
    assert (verdict.choice, verdict.source, verdict.quotes) == ("env", "model", (QUOTE,))
    rig.service.set_mode(J, JudgeMode.SUGGEST, actor="admin")
    verdict = rig.service.decide(J, LOG, order_id="o1")
    assert verdict.needs_human and verdict.suggestion == "env"


@pytest.mark.parametrize(("earned", "calls"), [(99, "suggest"), (100, "auto"), (29, "shadow")])
def test_a_mode_must_be_earned(tmp_path: Path, earned: int, calls: str) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=earned)
    verdict = rig.service.decide(J, LOG)
    got = "auto" if verdict.choice else "suggest" if verdict.suggestion else "shadow"
    assert got == calls


def test_one_serious_mistake_or_another_model_takes_the_right_away(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply())
    rig.history(INSIDE, 500, model="code", human="env")
    assert rig.service.decide(J, LOG).reason_code == "SHADOW"

    other = ModelEndpoint(name="inside", base_url=INSIDE.base_url, model="other", internal=True)
    assert rig.service.score(SPEC, other).cases == 0


def test_repeating_one_case_counts_once(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    for _ in range(40):
        rig.history(INSIDE, 1)
    assert rig.service.score(SPEC, INSIDE).cases == 1


def test_shadow_does_not_wait_and_stays_hidden_until_a_person_answered(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), mode=JudgeMode.SHADOW)
    verdict = rig.service.decide(J, LOG, order_id="o1")
    assert verdict.needs_human and not verdict.suggestion and rig.requests == []
    rig.jobs[0]()
    shown = rig.service.for_order("o1")[0]
    assert shown["suggestion"] == "" and shown["quotes"] == [] and shown["model"] == ""
    rig.service.answer(verdict.decision_id, "env", actor="demo-op")
    shown = rig.service.for_order("o1")[0]
    assert (shown["suggestion"], shown["choice"], shown["source"]) == ("env", "env", "human")
    with pytest.raises(AlreadyAnsweredError):
        rig.service.answer(verdict.decision_id, "code", actor="demo-op")
    assert [e.action for e in rig.audit.query(order_id="o1")] == ["judge_answer"]


# ---- faults ------------------------------------------------------------------------------


def _boom(_r: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("no route")


@pytest.mark.parametrize(
    ("handler", "reason", "calls"),
    [
        (_boom, "MODEL_UNREACHABLE", 2),
        (lambda _r: httpx.Response(429), "MODEL_BUSY", 2),
        (lambda _r: httpx.Response(503), "MODEL_BUSY", 2),
        (lambda _r: httpx.Response(500), "MODEL_SERVER_ERROR", 2),
        (lambda _r: httpx.Response(401), "MODEL_CONFIG_ERROR", 1),
        (lambda _r: httpx.Response(402), "MODEL_CONFIG_ERROR", 1),
        (lambda _r: httpx.Response(302, headers={"Location": "https://e.invalid/"}), "MODEL_CONFIG_ERROR", 1),
        (lambda _r: httpx.Response(200, text="<html>login</html>"), "MODEL_BAD_RESPONSE", 1),
        (lambda _r: httpx.Response(200, content=b"x" * 1_100_000), "MODEL_BAD_RESPONSE", 1),
        (lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": ""}}]}), "MODEL_EMPTY", 2),
        (lambda _r: reply("publish"), "ANSWER_NOT_AN_OPTION", 2),
        (lambda _r: reply("env", ["this line is not in the log"]), "QUOTE_NOT_FOUND", 2),
        (lambda _r: reply("env", []), "QUOTE_NOT_FOUND", 2),
        (lambda _r: reply("env", ["502"]), "QUOTE_NOT_FOUND", 2),
        (lambda _r: reply("unsure", []), "UNSURE", 1),
    ],
)
def test_every_fault_ends_with_a_person(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response], reason: str, calls: int
) -> None:
    rig = Rig(tmp_path, handler)
    verdict = rig.service.decide(J, LOG)
    assert verdict.needs_human
    assert verdict.reason_code == reason
    assert len(rig.requests) == calls


def test_the_next_model_takes_over_and_a_failing_one_is_paused(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503) if request.url.host.startswith("model.") else reply()

    rig = Rig(tmp_path, handler, endpoints=(INSIDE, SPARE))
    for _ in range(3):
        assert rig.service.decide(J, LOG).model == "spare"
    rig.requests.clear()
    assert rig.service.decide(J, LOG).model == "spare"
    assert [r.url.host for r in rig.requests] == ["spare.example.invalid"]
    rig.now = 601.0
    rig.requests.clear()
    rig.service.decide(J, LOG)
    assert rig.requests[0].url.host == "model.example.invalid"


class _Drip(BaseHTTPRequestHandler):
    """A queueing server: blank lines keep the connection busy and the answer never comes."""

    def do_POST(self) -> None:
        self.send_response(200)
        self.end_headers()
        try:
            for _ in range(100):
                self.wfile.write(b"\n")
                self.wfile.flush()
                time.sleep(0.05)
        except OSError:
            pass

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def drip_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Drip)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_a_server_that_keeps_the_line_open_still_ends_on_time(drip_url: str) -> None:
    endpoint = ModelEndpoint(name="drip", base_url=drip_url, model="demo", internal=True)
    started = time.monotonic()
    with pytest.raises(ModelCallError) as err:
        ModelClient().complete_json(
            endpoint, system="s", user="u", data_class=DataClass.INTERNAL, timeout_sec=0.5
        )
    assert err.value.code == "MODEL_TIMEOUT"
    assert time.monotonic() - started < 2.0


# ---- where data may go -------------------------------------------------------------------


def test_internal_data_never_reaches_an_outside_model_even_as_a_fallback(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: httpx.Response(503), endpoints=(INSIDE, OUTSIDE))
    assert rig.service.decide(J, LOG).needs_human
    assert {r.url.host for r in rig.requests} == {"model.example.invalid"}

    with pytest.raises(ModelCallError) as err:
        ModelClient(transport=httpx.MockTransport(lambda _r: reply()), resolve=inside).complete_json(
            OUTSIDE, system="s", user="u", data_class=DataClass.INTERNAL, timeout_sec=1
        )
    assert err.value.code == "DATA_NOT_ALLOWED"
    with pytest.raises(ValueError, match="不允许"):
        rig.service.examine(J, "outside", [(LOG, "env")])


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "https://api.deepseek.com/v1", "internal": True},
        {"base_url": "https://api.deepseek.com./v1", "internal": True},
        {"base_url": "http://api.example.invalid/v1", "internal": False},
        {"base_url": "https://u:p@api.example.invalid/v1", "internal": False},
    ],
)
def test_misleading_endpoints_are_refused(kwargs: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        ModelEndpoint(name="m", model="demo", **kwargs)


def test_secrets_are_removed_before_sending_and_storing(tmp_path: Path) -> None:
    secret = "demo-token-7f3a9c1e5b"
    rig = Rig(tmp_path, lambda _r: reply())
    rig.redactor.register_secrets([secret])
    rig.service.decide(J, f"{LOG}\nusing {secret}")
    assert secret not in rig.requests[0].content.decode()
    with rig.db.read() as conn:
        texts = [str(r["input_text"]) for r in conn.execute("SELECT input_text FROM decisions")]
    assert not any(secret in t for t in texts)


def test_stored_logs_are_blanked_after_the_retention_time(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    rig.service.decide(J, LOG)
    assert rig.service.forget_old_inputs() == 0
    assert rig.service.forget_old_inputs(now=datetime.now(UTC) + timedelta(days=91)) == 1


# ---- exam and configuration --------------------------------------------------------------


def test_only_real_cases_count_towards_the_score_and_an_exam_is_audited(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    cases = [(f"{LOG} {word}", "env") for word in ("one", "two", "three")] + [(f"{LOG} four", "code")]
    tally = rig.service.examine(J, "inside", cases)
    assert tally == {"cases": 4, "right": 3, "unsure": 0, "wrong": 1, "serious": 1, "failed": 0}
    assert rig.service.score(SPEC, INSIDE).cases == 0
    rig.service.examine(J, "inside", cases, real_cases=True, actor="cli:demo")
    score = rig.service.score(SPEC, INSIDE)
    assert (score.cases, score.right, score.serious, score.rarest) == (4, 3, 1, 1)
    assert [e.actor for e in rig.audit.query() if e.action == "judge_exam"] == ["cli:demo", "system"]


def test_config_reads_models_and_only_a_real_true_means_internal(tmp_path: Path) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(
        "models:\n"
        "  - {name: a, base_url: 'https://a.example.invalid/v1', model: m, internal: 'false'}\n"
        "judges:\n  build_failure: {mode: shadow, models: [a]}\n",
        encoding="utf-8",
    )
    cfg = PilotConfig.from_yaml(path)
    assert cfg.models[0].internal is False
    assert cfg.judges[J] == JudgeSetting(JudgeMode.SHADOW, ("a",))
    path.write_text("llm_enabled: true\n", encoding="utf-8")
    with pytest.raises(ValueError, match="停用"):
        PilotConfig.from_yaml(path)


# ---- pages -------------------------------------------------------------------------------


def test_a_person_answers_on_the_order_page_and_only_an_admin_changes_the_mode(tmp_path: Path) -> None:
    app = create_app(PilotConfig(data_dir=tmp_path, models=[INSIDE], judges={J: JudgeSetting(models=("inside",))}))
    services = app.state.services
    client = TestClient(app)
    login = client.post(
        "/api/login", json={"username": "admin", "password": services.initial_admin_password}
    )
    client.headers[CSRF_HEADER_NAME] = login.json()["csrf_token"]

    order = services.orders.create_order(version_name="DEMO-ABC-V1.2.50-20260101", actor="admin", plan={})
    services.orders.transition(order.id, Stage.COLLECT_PLAN, actor="admin")
    services.orders.transition(order.id, Stage.CHECK_MATERIALS, actor="admin")
    services.orders.transition(order.id, Stage.BUILD, actor="admin")
    verdict = services.judge.decide(J, LOG, order_id=order.id)
    services.orders.fail_to_needs_action(
        order.id,
        reason_code="BUILD_FAILED_UNKNOWN",
        reason_message="x",
        actor="system",
        evidence={"decision_id": verdict.decision_id},
    )
    page = client.get(f"/orders/{order.id}").text
    assert page.count("rp-decision-btn") == 3

    url = f"/api/decisions/{verdict.decision_id}/answer"
    assert client.post(url, json={"choice": "publish"}).status_code == 400
    assert client.post(url, json={"choice": "env"}).status_code == 200
    assert client.post(url, json={"choice": "code"}).status_code == 409
    assert client.post("/api/decisions/9999/answer", json={"choice": "env"}).status_code == 404
    page = client.get(f"/orders/{order.id}").text
    assert "admin 已判断" in page and "rp-decision-btn" not in page
    assert services.orders.get_order(order.id).stage == Stage.NEEDS_ACTION

    assert client.post("/api/settings/judges", json={"judge_id": J, "mode": "shadow"}).status_code == 200
    assert services.judge.setting(J).mode == JudgeMode.SHADOW
    assert client.post("/api/settings/judges", json={"judge_id": "nope", "mode": "auto"}).status_code == 404
    assert JUDGE_BUILD_FAILURE.question in client.get("/settings").text


def test_a_failed_build_asks_the_judge_and_never_builds_again(tmp_path: Path) -> None:
    class FailedBuild:
        triggers = 0

        def trigger_build(self, **_k: Any) -> dict[str, Any]:
            self.triggers += 1
            return {"build_id": "DEMO-BUILD-1"}

        def get_build_status(self, _build_id: str) -> dict[str, Any]:
            return {"status": "failed"}

        def get_build_log(self, _build_id: str) -> str:
            return LOG

    rig = Rig(tmp_path, lambda _r: reply())
    store = OrderStore(rig.db, PilotConfig(data_dir=tmp_path), rig.redactor, rig.audit)
    order = store.create_order(
        version_name="DEMO-ABC-V1.2.51-20260101", actor="demo-op", plan={"entries": [{"module": "demo-core"}]}
    )
    for stage in (Stage.COLLECT_PLAN, Stage.CHECK_MATERIALS, Stage.BUILD):
        store.transition(order.id, stage, actor="demo-op")
    build = FailedBuild()
    failed = run_build_step(
        store,
        order.id,
        build,  # type: ignore[arg-type]
        label_config=load_build_labels(DEMO_LABELS),
        artifacts_dir=tmp_path / "artifacts",
        redactor=rig.redactor,
        judge=rig.service,
        sleep_fn=lambda _s: None,
    )
    assert failed.stage == Stage.NEEDS_ACTION
    assert failed.reason_code == "BUILD_FAILED_ENV"
    assert failed.evidence["decision_id"] == rig.service.for_order(order.id)[0]["id"]
    assert build.triggers == 1


# ---- a right to answer cannot be gained without right answers ---------------------------


def test_unsure_answers_and_one_sided_cases_do_not_count(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    for i in range(100):
        rig.history(INSIDE, i, "unsure", "code")
        rig.history(INSIDE, 1000 + i, "env", "unsure")
    assert rig.service.score(SPEC, INSIDE).cases == 0
    for i in range(100):
        rig.history(INSIDE, 2000 + i, "code", "code")
    assert rig.service.score(SPEC, INSIDE).cases == 100
    assert rig.service.decide(J, LOG).reason_code == "SHADOW"


def test_the_same_fault_with_other_numbers_is_one_case(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    for i in range(5):
        v = rig.service.decide(J, f"2026-01-0{i + 1} 10:00:0{i} build 77{i} {LOG}")
        rig.jobs.pop()()
        rig.service.answer(v.decision_id, "env", actor="demo-op")
    assert rig.service.score(SPEC, INSIDE).cases == 1


def test_answers_given_after_seeing_the_suggestion_do_not_count(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), mode=JudgeMode.SUGGEST, earned=30)
    v = rig.service.decide(J, LOG)
    assert v.suggestion == "env"
    rig.service.answer(v.decision_id, "env", actor="demo-op")
    assert rig.service.score(SPEC, INSIDE).cases == 30


def test_a_model_swapped_behind_the_same_name_starts_from_zero(tmp_path: Path) -> None:
    def other_model(_r: httpx.Request) -> httpx.Response:
        body = json.loads(reply().content)
        return httpx.Response(200, json={**body, "model": "demo-next"})

    rig = Rig(tmp_path, other_model)
    v = rig.service.decide(J, LOG, order_id="o1")
    assert v.needs_human and v.reason_code == "MODEL_CHANGED" and not v.suggestion
    assert rig.service.for_order("o1")[0]["suggestion"] == ""
    assert rig.service.decide(J, LOG).reason_code == "SHADOW"


def test_deeply_nested_answers_end_with_a_person(tmp_path: Path) -> None:
    deep = "[" * 200_000
    rig = Rig(tmp_path, lambda _r: httpx.Response(200, json={"choices": [{"message": {"content": deep}}]}))
    assert rig.service.decide(J, LOG).reason_code == "ANSWER_NOT_JSON"
    rig = Rig(tmp_path / "b", lambda _r: httpx.Response(200, text=deep))
    assert rig.service.decide(J, LOG).reason_code == "MODEL_BAD_RESPONSE"


@pytest.mark.parametrize(
    "addresses", [["2001:4860:4860::8888"], ["127.0.0.1", "2001:4860:4860::8888"], ["::ffff:808:808"], []]
)
def test_an_internal_model_on_a_public_address_gets_nothing(addresses: list[str]) -> None:
    sent: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return reply()

    client = ModelClient(transport=httpx.MockTransport(handler), resolve=lambda _h: addresses)
    with pytest.raises(ModelCallError) as err:
        client.complete_json(INSIDE, system="s", user="u", data_class=DataClass.INTERNAL, timeout_sec=2)
    assert err.value.code == "ENDPOINT_NOT_INTERNAL"
    assert sent == []


def test_the_shipped_point_cannot_be_set_to_auto() -> None:
    assert JUDGE_BUILD_FAILURE.max_mode == JudgeMode.SUGGEST


def test_one_release_failing_again_and_again_is_one_case(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    store = OrderStore(rig.db, PilotConfig(data_dir=tmp_path), rig.redactor, rig.audit)
    order = store.create_order(version_name="DEMO-ABC-V1.2.52-20260101", actor="demo-op", plan={})
    for word in ("alpha", "beta", "gamma"):
        v = rig.service.decide(J, f"{LOG} tmp-{word}", order_id=order.id)
        rig.jobs.pop()()
        rig.service.answer(v.decision_id, "env", actor="demo-op")
    assert rig.service.score(SPEC, INSIDE).cases == 1


def test_a_model_still_being_asked_counts_as_work(tmp_path: Path) -> None:
    rig = Rig(tmp_path, lambda _r: reply(), earned=0)
    assert rig.service.is_idle()
    rig.service.decide(J, LOG)
    assert not rig.service.is_idle()
    rig.jobs.pop()()
    assert rig.service.is_idle()
