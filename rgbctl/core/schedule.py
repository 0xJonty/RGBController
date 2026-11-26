"""Two daily preset switches in local Windows time."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta

log = logging.getLogger(__name__)


def parse_time(value: str) -> time:
    try:
        parsed = time.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        raise ValueError("Enter both times in 24-hour HH:MM format.") from None
    if parsed.strftime("%H:%M") != value.strip():
        raise ValueError("Enter both times in 24-hour HH:MM format.")
    return parsed


@dataclass(frozen=True)
class DailySchedule:
    enabled: bool = True
    night_time: time = time(0, 45)
    night_preset: str = "RGB-OFF"
    morning_time: time = time(8, 30)
    morning_preset: str = "RGB-ON"

    def __post_init__(self) -> None:
        if self.night_time == self.morning_time:
            raise ValueError("Choose a different time for each switch.")

    @classmethod
    def from_settings(cls, value: object) -> DailySchedule:
        if not isinstance(value, dict):
            return cls()
        try:
            enabled = value["enabled"]
            night_preset = value["night_preset"]
            morning_preset = value["morning_preset"]
            if type(enabled) is not bool or not all(
                isinstance(name, str) and name for name in (night_preset, morning_preset)
            ):
                raise ValueError
            return cls(enabled, parse_time(value["night_time"]), night_preset,
                       parse_time(value["morning_time"]), morning_preset)
        except (KeyError, ValueError, AttributeError, TypeError):
            log.warning("Invalid profile schedule in settings. Scheduling is disabled.")
            return cls(enabled=False)

    def to_settings(self) -> dict:
        return {
            "enabled": self.enabled,
            "night_time": self.night_time.strftime("%H:%M"),
            "night_preset": self.night_preset,
            "morning_time": self.morning_time.strftime("%H:%M"),
            "morning_preset": self.morning_preset,
        }

    def current_switch(self, now: datetime) -> tuple[datetime, str]:
        """Resolve the latest switch, including the previous day's last switch."""
        night = datetime.combine(now.date(), self.night_time)
        morning = datetime.combine(now.date(), self.morning_time)
        switches = ((night, self.night_preset), (morning, self.morning_preset))
        return max(
            (when if when <= now else when - timedelta(days=1), name)
            for when, name in switches
        )


class Scheduler:
    def __init__(self, schedule: DailySchedule, apply: Callable[[str], bool]):
        self.schedule = schedule
        self._apply = apply
        self._handled: tuple[datetime, str] | None = None
        self._missing: str | None = None

    def tick(self, now: datetime | None = None) -> bool:
        if not self.schedule.enabled:
            return False
        switch = self.schedule.current_switch(now or datetime.now())
        if switch == self._handled:
            return False
        self._handled = switch
        name = switch[1]
        if self._apply(name):
            self._missing = None
            return True
        self._missing = name
        log.warning("Scheduled preset %r is unavailable.", name)
        return False

    def update(self, schedule: DailySchedule) -> None:
        if schedule != self.schedule:
            self.schedule = schedule
            self._handled = None
            self._missing = None
            self.tick()

    def manual_override(self, now: datetime | None = None) -> None:
        if self.schedule.enabled:
            self._handled = self.schedule.current_switch(now or datetime.now())
        self._missing = None

    def preset_saved(self, name: str) -> None:
        if name == self._missing:
            self._handled = None
            self.tick()
