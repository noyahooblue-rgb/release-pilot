"""Typed runtime configuration for ReleasePilot."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from pilot.core.human_steps import HumanTask, load_human_tasks, load_manual_steps
from pilot.core.judge import JudgeMode, JudgeSetting
from pilot.core.model_client import ModelEndpoint

DEFAULT_STEP_TIMEOUTS: dict[str, int] = {
    "COLLECT_PLAN": 300,
    "CHECK_MATERIALS": 300,
    "BUILD": 1800,
    "PACKAGE": 600,
    "INGEST": 900,
    "PUBLISHING": 900,
}


def _load_models(raw: Any) -> list[ModelEndpoint]:
    models: list[ModelEndpoint] = []
    for item in raw or []:
        # Only a real YAML true marks a model as internal: "false" in quotes must not.
        models.append(
            ModelEndpoint(
                name=str(item.get("name", "")),
                base_url=str(item.get("base_url", "")),
                model=str(item.get("model", "")),
                internal=item.get("internal") is True,
                credential=str(item.get("credential", "")),
                extra_body=dict(item.get("extra_body") or {}),
                max_tokens=int(item.get("max_tokens", 1024)),
            )
        )
    names = [m.name for m in models]
    if len(set(names)) != len(names):
        raise ValueError("models 里有重名的模型")
    return models


def _load_judges(raw: Any) -> dict[str, JudgeSetting]:
    return {
        str(judge_id): JudgeSetting(
            mode=JudgeMode(str(item.get("mode", "manual"))),
            models=tuple(str(m) for m in item.get("models") or []),
        )
        for judge_id, item in (raw or {}).items()
    }


@dataclass
class PilotConfig:
    """Application configuration loaded from YAML or constructed in tests."""

    data_dir: Path = field(default_factory=lambda: Path(".pilot-data"))
    site_config_dir: Path | None = None
    host: str = "127.0.0.1"
    port: int = 8090
    poll_interval_sec: float = 5.0
    max_relay_ingest_concurrency: int = 2
    skippable_stages: list[str] = field(default_factory=list)
    step_timeouts: dict[str, int] = field(default_factory=lambda: dict(DEFAULT_STEP_TIMEOUTS))
    # Models the decision points may ask, and which point asks which (default: none, a person decides).
    models: list[ModelEndpoint] = field(default_factory=list)
    judges: dict[str, JudgeSetting] = field(default_factory=dict)
    # Steps done by people instead of the program, and the site's own tasks around the steps.
    manual_steps: frozenset[str] = frozenset()
    human_tasks: tuple[HumanTask, ...] = ()
    #: Site wording of "how to do this step by hand": step name -> text.
    step_guides: dict[str, str] = field(default_factory=dict)
    # RB3 executor: bounded worker pool; each order runs at most one step at a time.
    executor_workers: int = 4
    # RB4: first level of the relay target path (project/batch/type layer/sub-version).
    # Empty keeps the legacy 2-level path of the offline demo; the real relay needs it set.
    relay_project: str = ""
    # RB6: the relay's handoff root on THIS machine (same volume as the relay's staging).
    # None = off: every file goes over HTTP.
    relay_handoff_dir: Path | None = None
    executor_lease_sec: int = 300

    @property
    def db_path(self) -> Path:
        return self.data_dir / "pilot.db"

    @property
    def credentials_dir(self) -> Path:
        return self.data_dir / "credentials"

    @property
    def work_dir(self) -> Path:
        return self.data_dir / "work"

    def site_file(self, name: str, demo_default: Path) -> Path:
        """A site YAML (selectors, build labels, package template): site_config_dir first."""
        if self.site_config_dir is not None:
            candidate = self.site_config_dir / name
            if candidate.is_file():
                return candidate
        return demo_default

    def timeout_for(self, stage_name: str) -> int:
        return int(self.step_timeouts.get(stage_name, 600))

    @classmethod
    def from_yaml(cls, path: Path) -> PilotConfig:
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if raw.get("llm_enabled"):
            raise ValueError("llm_enabled 已停用，请改用 models 和 judges 两节，见 docs/judge.md")
        timeouts = dict(DEFAULT_STEP_TIMEOUTS)
        if isinstance(raw.get("step_timeouts"), dict):
            for k, v in raw["step_timeouts"].items():
                timeouts[str(k)] = int(v)
        site_dir_raw = raw.get("site_config_dir")
        return cls(
            data_dir=Path(str(raw.get("data_dir", ".pilot-data"))),
            site_config_dir=Path(str(site_dir_raw)) if site_dir_raw else None,
            host=str(raw.get("host", "127.0.0.1")),
            port=int(raw.get("port", 8090)),
            poll_interval_sec=float(raw.get("poll_interval_sec", 5.0)),
            max_relay_ingest_concurrency=min(2, max(1, int(raw.get("max_relay_ingest_concurrency", 2)))),
            skippable_stages=[str(s) for s in raw.get("skippable_stages", [])],
            step_timeouts=timeouts,
            models=_load_models(raw.get("models")),
            judges=_load_judges(raw.get("judges")),
            manual_steps=load_manual_steps(raw.get("step_modes")),
            human_tasks=load_human_tasks(raw.get("human_tasks")),
            step_guides={str(k): str(v).strip() for k, v in (raw.get("step_guides") or {}).items()},
            relay_project=str(raw.get("relay_project", "")).strip(),
            relay_handoff_dir=Path(str(raw["relay_handoff_dir"])) if raw.get("relay_handoff_dir") else None,
            executor_workers=min(16, max(1, int(raw.get("executor_workers", 4)))),
            executor_lease_sec=max(30, int(raw.get("executor_lease_sec", 300))),
        )
