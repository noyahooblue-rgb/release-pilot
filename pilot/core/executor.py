"""Step executor (RB3, D-RP1): the web layer validates and moves state; this runs the steps.

- One bounded thread pool per process. SQLite stays the source of truth: a step is only run
  after a compare-and-set lease on the order row, so two workers (or two processes) never run
  the same order at once, and a crashed run's lease simply expires.
- After a step returns, the next stage is queued automatically until the order reaches a
  stage that waits for a person (PENDING_APPROVAL, NEEDS_ACTION) or a terminal stage.
- Exceptions from a step never escape: the order goes to NEEDS_ACTION with the reason
  redacted. Side-effecting calls are never retried automatically.
- Credentials are read through a CredentialProvider right before a step builds its client.
"""

from __future__ import annotations

import logging
import os
import socket
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, Protocol

from pilot.core.state_machine import Order, OrderStore, Stage

log = logging.getLogger("pilot.executor")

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
        self._pool.shutdown(wait=wait, cancel_futures=True)

    def _drive(self, order_id: str, actor: str) -> None:
        try:
            while True:
                left = self._drive_once(order_id, actor)
                with self._lock:
                    if order_id not in self._again or self._closed:
                        self._queued.discard(order_id)
                        self._again.pop(order_id, None)
                        return
                    actor = self._again.pop(order_id)
                if left is None or self._store.get_order(order_id) == left:
                    # Nobody moved it since: a double click must not run a step twice.
                    with self._lock:
                        if order_id not in self._again:
                            self._queued.discard(order_id)
                            return
        except BaseException:
            with self._lock:
                self._queued.discard(order_id)
                self._again.pop(order_id, None)
            raise

    def _drive_once(self, order_id: str, actor: str) -> Order | None:
        """Run steps until the order waits; return it as it was then (None: not ours to run)."""
        order: Order | None = None
        if not self._store.try_lease(order_id, owner=self._owner, seconds=self._lease_sec):
            log.info("order %s is leased by another worker; skipped", order_id)
            return None
        try:
            while not self._is_closed():
                order = self._store.get_order(order_id)
                if order.stage not in RUNNABLE_STAGES:
                    return order
                # Renew before each step: a step may legitimately run up to its timeout.
                self._store.try_lease(order_id, owner=self._owner, seconds=self._lease_sec)
                after = self._run_one(order, actor)
                if after.stage == order.stage and after.checkpoint == order.checkpoint:
                    return after  # no progress: do not spin
            return order
        finally:
            self._store.release_lease(order_id, owner=self._owner)

    def _run_one(self, order: Order, actor: str) -> Order:
        try:
            return self._runner.run(order, actor)
        except BaseException as exc:  # noqa: BLE001 - every failure must land in NEEDS_ACTION
            if self._on_error is not None:
                self._on_error(order.id, exc)
            try:
                return self._store.fail_to_needs_action(
                    order.id,
                    reason_code="STEP_EXCEPTION",
                    reason_message=f"步骤 {order.stage.value} 意外出错（{type(exc).__name__}）：{exc}",
                    actor="system",
                    evidence={"stage": order.stage.value, "error_type": type(exc).__name__},
                )
            except Exception:  # noqa: BLE001 - the stage may have moved meanwhile
                return self._store.get_order(order.id)

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed
