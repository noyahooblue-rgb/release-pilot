"""RB1 / P1-RP6, RP-O2: session tokens are recognised by their prefix, not registered one by
one; the redactor rebuilds its pattern only when the set of static secrets changes."""

from __future__ import annotations

from pathlib import Path

from pilot.core.audit import AuditLogger
from pilot.core.auth import AuthManager
from pilot.core.config import PilotConfig
from pilot.core.db import Database
from pilot.core.sanitize import SESSION_TOKEN_PREFIX, SecretRedactor


def _auth(tmp_path: Path) -> tuple[AuthManager, SecretRedactor]:
    cfg = PilotConfig(data_dir=tmp_path)
    redactor = SecretRedactor()
    db = Database(cfg.db_path)
    return AuthManager(db, redactor, AuditLogger(db, redactor)), redactor


def test_session_tokens_carry_the_fixed_prefix_and_are_not_registered(tmp_path: Path) -> None:
    auth, redactor = _auth(tmp_path)
    auth.create_user(username="dev-a", password="demo-pass-123", role="approver")
    base = redactor.secret_count
    tokens = []
    for _ in range(25):
        result = auth.authenticate(username="dev-a", password="demo-pass-123")
        assert result is not None
        tokens.append(result.session_token)
    assert all(t.startswith(SESSION_TOKEN_PREFIX) for t in tokens)
    assert redactor.secret_count == base  # 25 logins registered nothing
    for t in tokens:
        assert t not in redactor.redact(f"cookie={t} and again {t}")


def test_any_prefixed_token_is_masked_even_if_this_process_never_issued_it() -> None:
    redactor = SecretRedactor()
    leaked = SESSION_TOKEN_PREFIX + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0"
    assert leaked not in redactor.redact(f"seen in a log: {leaked}")


def test_ordinary_words_with_the_prefix_text_are_left_alone() -> None:
    redactor = SecretRedactor()
    assert redactor.redact("the rps_ prefix is documented") == "the rps_ prefix is documented"


def test_the_pattern_is_rebuilt_only_when_the_static_secrets_change() -> None:
    redactor = SecretRedactor()
    redactor.register_secrets([f"static-secret-{i:03d}" for i in range(50)])
    for _ in range(1000):
        redactor.redact("nothing to hide here")
    assert redactor.pattern_rebuilds == 1
    redactor.register_secret("static-secret-000")  # already known
    redactor.redact("x")
    assert redactor.pattern_rebuilds == 1
    redactor.register_secret("another-static-secret")
    assert "another-static-secret" not in redactor.redact("see another-static-secret")
    assert redactor.pattern_rebuilds == 2


def test_the_longest_secret_wins_over_its_own_prefix() -> None:
    redactor = SecretRedactor()
    redactor.register_secrets(["abcd", "abcdef"])
    assert redactor.redact("value abcdef end") == "value [REDACTED] end"
