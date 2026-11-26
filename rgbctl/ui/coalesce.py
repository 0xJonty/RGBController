"""Coalesce bursts of zone color updates into one hardware write per device.

A colour-picker drag fires dozens of events per second. Writing each one to the rig
serialises USB round-trips and the GPU's 20 ms inter-zone delay on the Tk thread, so
the UI keeps only the latest color per zone and flushes on a short timer. Tk-free:
the scheduler is injected (`root.after` / `root.after_cancel` in the app, a fake in
tests).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from typing import Generic, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")

Schedule = Callable[[int, Callable[[], None]], object]
Cancel = Callable[[object], None]


class Coalescer(Generic[T]):
    """Latest-value-wins buffer of {target: {key: value}} with one pending timer."""

    def __init__(
        self,
        flush: Callable[[str, dict[str, T]], None],
        schedule: Schedule,
        cancel: Cancel,
        delay_ms: int = 40,
    ):
        self._flush = flush
        self._schedule = schedule
        self._cancel = cancel
        self._delay_ms = delay_ms
        self._pending: dict[str, dict[str, T]] = {}
        self._timer: object | None = None

    @property
    def pending(self) -> dict[str, dict[str, T]]:
        return {target: dict(values) for target, values in self._pending.items()}

    def update(self, target: str, values: Mapping[str, T]) -> None:
        """Record new values; arm the flush timer unless one is already armed."""
        if not values:
            return
        self._pending.setdefault(target, {}).update(values)
        if self._timer is None:
            self._timer = self._schedule(self._delay_ms, self._on_timer)

    def flush_now(self) -> None:
        """Write everything pending immediately (before reading or replacing state)."""
        self._disarm()
        pending, self._pending = self._pending, {}
        for target, values in pending.items():
            try:
                self._flush(target, values)
            except Exception:
                # One device's failure must not drop the other devices' final colors.
                log.exception("Coalesced write for %s failed.", target)

    def discard(self) -> None:
        """Drop pending values so they cannot overwrite state applied after them."""
        self._disarm()
        self._pending = {}

    def _on_timer(self) -> None:
        self._timer = None  # already fired: cancelling it again is meaningless
        self.flush_now()

    def _disarm(self) -> None:
        timer, self._timer = self._timer, None
        if timer is not None:
            self._cancel(timer)
