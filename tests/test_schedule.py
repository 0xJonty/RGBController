from datetime import datetime, time

import pytest

from rgbctl.core.schedule import DailySchedule, Scheduler, parse_time


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        ("2026-11-26T00:00", ("2026-11-25T08:30", "RGB-ON")),
        ("2026-11-26T00:44:59", ("2026-11-25T08:30", "RGB-ON")),
        ("2026-11-26T00:45", ("2026-11-26T00:45", "RGB-OFF")),
        ("2026-11-26T08:29:59", ("2026-11-26T00:45", "RGB-OFF")),
        ("2026-11-26T08:30", ("2026-11-26T08:30", "RGB-ON")),
        ("2026-11-26T23:59", ("2026-11-26T08:30", "RGB-ON")),
    ],
)
def test_default_switches(now, expected):
    when, name = expected
    assert DailySchedule().current_switch(datetime.fromisoformat(now)) == (
        datetime.fromisoformat(when), name,
    )


def test_custom_schedule_round_trip_across_midnight():
    schedule = DailySchedule(True, time(22), "Night", time(7, 15), "Day")
    assert DailySchedule.from_settings(schedule.to_settings()) == schedule
    assert schedule.current_switch(datetime(2026, 11, 26, 4)) == (
        datetime(2026, 11, 25, 22), "Night",
    )
    assert schedule.current_switch(datetime(2026, 11, 26, 7, 15))[1] == "Day"


def test_scheduler_applies_once_and_catches_up_after_sleep():
    applied = []

    def apply(name):
        applied.append(name)
        return True

    scheduler = Scheduler(DailySchedule(), apply)
    assert scheduler.tick(datetime(2026, 11, 26, 1))
    assert not scheduler.tick(datetime(2026, 11, 26, 2))
    # Two transitions have elapsed. Apply the current one even though its name
    # matches the last handled transition.
    assert scheduler.tick(datetime(2026, 11, 27, 1))
    assert scheduler.tick(datetime(2026, 11, 27, 10))
    assert applied == ["RGB-OFF", "RGB-OFF", "RGB-ON"]


def test_manual_override_holds_through_current_interval():
    applied = []

    def apply(name):
        applied.append(name)
        return True

    scheduler = Scheduler(DailySchedule(), apply)
    scheduler.tick(datetime(2026, 11, 26, 21))
    scheduler.manual_override(datetime(2026, 11, 27, 0, 45))
    scheduler.tick(datetime(2026, 11, 27, 7))
    scheduler.tick(datetime(2026, 11, 27, 8, 30))
    assert applied == ["RGB-ON", "RGB-ON"]


def test_disabled_schedule_leaves_hardware_alone():
    def apply(_name):
        pytest.fail("Disabled schedule applied a preset")

    scheduler = Scheduler(DailySchedule(enabled=False), apply)
    assert not scheduler.tick(datetime(2026, 11, 26, 1))
    scheduler.manual_override()


@pytest.mark.parametrize("value", ["0:45", "24:00", "08:30:00", "08:30+00:00", "bogus"])
def test_rejects_invalid_clock_format(value):
    with pytest.raises(ValueError, match="HH:MM"):
        parse_time(value)


def test_rejects_coincident_switches_and_recovers_from_invalid_settings():
    with pytest.raises(ValueError, match="different time"):
        DailySchedule(night_time=time(8, 30))
    assert not DailySchedule.from_settings({"enabled": False}).enabled
