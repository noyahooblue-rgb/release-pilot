"""Put past cases with a known answer to one model and print how it did.

    python tools/judge_exam.py --config config.yaml --judge build_failure --model NAME cases.jsonl

Each line: {"material": "log text", "answer": "code"}. Case files hold internal logs: keep them on
the deployment machine, never in this repository. Pass --real only for cases from real releases;
those count towards unlocking suggest and auto.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pilot.core.audit import AuditLogger  # noqa: E402
from pilot.core.config import PilotConfig  # noqa: E402
from pilot.core.credential_provider import VaultCredentialProvider  # noqa: E402
from pilot.core.credentials import CredentialStore, current_account  # noqa: E402
from pilot.core.db import Database  # noqa: E402
from pilot.core.judge import JudgeService  # noqa: E402
from pilot.core.sanitize import SecretRedactor  # noqa: E402
from pilot.steps.failure_analysis import JUDGE_BUILD_FAILURE  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="判断模型考题")
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--judge", default=JUDGE_BUILD_FAILURE.id)
    parser.add_argument("--model", required=True)
    parser.add_argument("--real", action="store_true", help="案例来自真实发版，计入成绩")
    parser.add_argument("cases", type=Path)
    args = parser.parse_args(argv)
    db: Database | None = None
    try:
        lines = args.cases.read_text(encoding="utf-8").splitlines()
        cases = [(str(c["material"]), str(c["answer"])) for c in (json.loads(x) for x in lines if x.strip())]
        cfg = PilotConfig.from_yaml(args.config)
        redactor = SecretRedactor()
        db = Database(cfg.db_path)
        service = JudgeService(
            db,
            redactor,
            AuditLogger(db, redactor),
            specs=[JUDGE_BUILD_FAILURE],
            endpoints=cfg.models,
            settings=cfg.judges,
            credentials=VaultCredentialProvider(CredentialStore(cfg.credentials_dir, redactor)),
        )
        tally = service.examine(args.judge, args.model, cases, real_cases=args.real, actor=f"cli:{current_account()}")
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"没有考完：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    finally:
        if db is not None:
            db.close()
    print(json.dumps(tally, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
