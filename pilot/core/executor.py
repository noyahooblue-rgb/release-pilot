"""Step executor (RB3, D-RP1): the web layer validates and moves state; this runs the steps.

- One bounded thread pool per process. SQLite stays the source of truth: a step is only run
  after a compare-and-set lease on the order row, so two workers (or two processes) never run
  the same order at once, and a crashed run's lease simply expires.
- After a step returns, the next stage is queued automatically until the order reaches a
  stage that waits for a person (PENDING_APPROVAL, NEEDS_ACTION) or a terminal stage.
- Exceptions from a step never escape: the order goes to NEEDS_ACTION with the reason
  redacted. Side-effecting calls are never retried automatically.
- A database error never ends the work silently: the store call (never the step) is tried again
  until it works or the service stops, because an order left in a running stage has no button.
- Credentials are read through a CredentialProvider right before a step builds its client.
"""

from __future__ import annotations

import logging
import os
import socket
import sqlite3
import threading
import traceback
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Protocol, TypeVar

from pilot.core.disk import DISK_FULL, DISK_FULL_TEXT, is_disk_full
from pilot.core.state_machine import (
    InvalidTransitionError,
    Order,
    OrderNotFoundError,
    OrderStore,
    Stage,
)

log = logging.getLogger("pilot.executor")

T = TypeVar("T")

# Waits between tries while the database cannot be read or written; the last one repeats.
RETRY_WAITS_SEC: tuple[float, ...] = (0.2, 1, 5, 15, 30)

# Stages the executor runs. PENDING_APPROVAL, NEEDS_ACTION and terminal stages wait for people.
RUNNABLE_STAGES: frozenset[Stage] = frozenset(
    {
        Stage.COLLECT_PLAN,
        Stage.CHECK_MATERIALS,
        Stage.BUILD,
        Stage.PACKAGE,
        Stage.INGEST,
        Stage.PUBLISHING,
    }
)


def _where(exc: BaseException) -> str:
    """Files and lines only: the text of an exception may hold a credential."""
    frames = traceback.extract_tb(exc.__traceback__)
    return " > ".join(f"{os.path.basename(f.filename)}:{f.lineno} {f.name}" for f in frames)


class StepRunner(Protocol):
    def run(self, order: Order, actor: str) -> Order:
        """Run the body of order.stage once and return the order afterwards."""
        ...


def host_owner_prefix() -> str:
    return f"{socket.gethostname()}:"


class StepExecutor:
    def __init__(
        self,
        store: OrderStore,
        runner: StepRunner,
        *,
        workers: int = 4,
        lease_sec: int = 300,
        on_error: Callable[[str, BaseException], None] | None = None,
    ) -> None:
        self._store = store
        self._runner = runner
        self._lease_sec = lease_sec
        self._owner = f"{host_owner_prefix()}{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._pool = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="rp-step")
        self._lock = threading.Lock()
        self._queued: set[str] = set()
        self._again: dict[str, str] = {}
        self._closed = False
        self._closing = threading.Event()
        self._on_error = on_error

    @property
    def owner(self) -> str:
        return self._owner

    def submit(self, order_id: str, *, actor: str = "system") -> Future[Any] | None:
        """Queue one order. While it is queued or running, a second submit only asks for another look.

        The running worker may already have decided to stop when a person moves the order on, so the
        request is remembered and checked before that worker lets go of the order.
        """
        with self._lock:
            if self._closed:
                return None
            if order_id in self._queued:
                self._again[order_id] = actor
                return None
            self._queued.add(order_id)
        try:
            return self._pool.submit(self._drive, order_id, actor)
        except RuntimeError:  # pool shut down between the check and the submit
            with self._lock:
                self._queued.discard(order_id)
            return None

    def submit_runnable(self) -> int:
        """Queue every active order whose lease is free (startup, after resume)."""
        n = 0
        for order in self._store.list_runnable():
            if order.stage in RUNNABLE_STAGES and self.submit(order.id) is not None:
                n += 1
        return n

    def is_idle(self) -> bool:
        """No step is queued or running."""
        with self._lock:
            return not self._queued

    def shutdown(self, *, wait: bool = True) -> None:
        with self._lock:
            self._closed = True
        self._closing.set()
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def _patiently(self, what: str, order_id: str, call: Callable[[], T]) -> T:
        """Call the store; on a database or disk error wait and ask again until the service stops."""
        tries = 0
        while True:
            try:
                return call()
            except (sqlite3.Error, OSError) as exc:
                wait = RETRY_WAITS_SEC[min(tries, len(RETRY_WAITS_SEC) - 1)]
                tries += 1
                log.error(
                    "order %s: %s failed (%s), try %d, next in %.1f s", order_id, what, type(exc).__name__, tries, wait
                )
                if self._closing.wait(wait):
                    raise

    def _look(self, order_id: str) -> Order:
        return self._patiently("reading the order", order_id, lambda: self._store.get_order(order_id))

    def _lease(self, order_id: str) -> bool:
        return self._patiently(
            "taking the order",
            order_id,
            lambda: self._store.try_lease(order_id, owner=self._owner, seconds=self._lease_sec),
        )

    def _drive(self, order_id: str, actor: str) -> None:
        try:
            while True:
                left = self._drive_once(order_id, actor)
                while True:
                    with self._lock:
                        if order_id not in self._again or self._closed:
                            self._queued.discard(order_id)
                            self._again.pop(order_id, None)
                            return
                        actor = self._again.pop(order_id)
                    # A double click must not run a step twice: go on only if somebody moved the order.
                    if left is not None and self._look(order_id) != left:
                        break
        except BaseException as exc:
            log.error("order %s: the worker stopped (%s) at %s", order_id, type(exc).__name__, _where(exc))
            with self._lock:
                self._queued.discard(order_id)
                self._again.pop(order_id, None)
            raise

    def _drive_once(self, order_id: str, actor: str) -> Order | None:
        """Run steps until the order waits; return it as it was then (None: not ours to run)."""
        order: Order | None = None
        if not self._lease(order_id):
            log.info("order %s is leased by another worker; skipped", order_id)
            return None
        try:
            while not self._is_closed():
                order = self._look(order_id)
                if order.stage not in RUNNABLE_STAGES:
                    return order
                # Renew before each step: a step may legitimately run up to its timeout.
                self._lease(order_id)
                reopened = self._reopened(order_id)
                after = self._run_one(order, actor, reopened)
                if after.stage == order.stage and after.checkpoint == order.checkpoint:
                    # No progress: do not spin. But a retry can land before the failed step is read
                    # back; then hand back the older state, so that the request counts as a change.
                    return after if self._reopened(order_id) == reopened else order
            return order
        finally:
            self._patiently(
                "letting the order go",
                order_id,
                lambda: self._store.release_lease(order_id, owner=self._owner),
            )

    def _reopened(self, order_id: str) -> int:
        """How often a person has put the order back to work."""
        return self._patiently(
            "reading the order", order_id, lambda: self._store.times_reopened(order_id)
        )

    def _run_one(self, order: Order, actor: str, reopened: int) -> Order:
        try:
            return self._runner.run(order, actor)
        except BaseException as exc:  # noqa: BLE001 - every failure must land in NEEDS_ACTION
            if self._on_error is not None:
                self._on_error(order.id, exc)
            name = f"步骤 {order.stage.value} 意外出错（{type(exc).__name__}）"
            evidence = {"stage": order.stage.value, "error_type": type(exc).__name__}
            try:
                if is_disk_full(exc):
                    return self._stop_order(order, reopened, DISK_FULL_TEXT, evidence, DISK_FULL)
                return self._stop_order(order, reopened, f"{name}：{exc}", evidence)
            except (InvalidTransitionError, OrderNotFoundError):  # the stage moved meanwhile
                return self._look(order.id)
            except (sqlite3.Error, OSError):  # the service is stopping
                raise
            except Exception:  # noqa: BLE001 - the text itself cannot be stored
                return self._stop_order(order, reopened, f"{name}，出错说明存不下来", evidence)

    def _stop_order(self, order: Order, reopened: int, message: str, evidence: dict[str, Any], code: str = "STEP_EXCEPTION") -> Order:
        """Record a failed step. One that was recorded, and retried by a person since, is left alone."""

        def record() -> Order:
            if self._store.times_reopened(order.id) != reopened:
                return self._store.get_order(order.id)
            return self._store.fail_to_needs_action(
                order.id,
                reason_code=code,
                reason_message=message,
                actor="system",
                evidence=evidence,
            )

        return self._patiently("recording a failed step", order.id, record)

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed
