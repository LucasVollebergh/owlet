"""Test the sleep session statistics."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

from freezegun.api import FrozenDateTimeFactory
import pytest
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.owlet.sleep import SleepTracker
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import FRESH_TIME, load_json
from .helpers import setup_integration, state

START = datetime(2026, 12, 1, 20, 0, tzinfo=dt_util.UTC)
ON_FOOT = {"charging": 0, "sock_off": False}
CHARGING = {"charging": 2, "sock_off": False}


def _feed(
    tracker: SleepTracker,
    states: list[int],
    *,
    start: datetime = START,
    step: timedelta = timedelta(seconds=10),
) -> datetime:
    """Feed one reading per step and return the time of the last one."""
    now = start
    for sleep_state in states:
        tracker.update(
            {**ON_FOOT, "sleep_state": sleep_state}, reading_time=now, stale=False
        )
        now += step
    return now - step


async def test_session_counts_sleep_and_wakeups(hass: HomeAssistant) -> None:
    """Sleep time and wake-ups are added up until the sock is charged."""
    tracker = SleepTracker(hass, "S1")
    # 6 readings light sleep, 1 awake, 6 deep sleep, 1 awake: 2 wake-ups.
    last = _feed(tracker, [8] * 6 + [1] + [15] * 6 + [1])
    assert tracker.current is not None
    assert tracker.current.wakeups == 2
    # Sleep is counted between consecutive readings that started asleep: 12 x 10 s.
    assert tracker.current.sleep_seconds == 120

    tracker.update(CHARGING, reading_time=last + timedelta(seconds=10), stale=False)
    assert tracker.current is None
    assert tracker.last is not None
    assert tracker.last.wakeups == 2
    assert tracker.last.sleep_minutes == 2
    assert tracker.last.ended is not None


async def test_long_gap_is_not_counted(hass: HomeAssistant) -> None:
    """A gap longer than five minutes (restart, outage) is not booked as sleep."""
    tracker = SleepTracker(hass, "S1")
    _feed(tracker, [8, 8], step=timedelta(minutes=10))
    assert tracker.current is not None
    assert tracker.current.sleep_seconds == 0


async def test_same_reading_is_not_counted_twice(hass: HomeAssistant) -> None:
    """Polling the same cloud reading again adds nothing."""
    tracker = SleepTracker(hass, "S1")
    _feed(tracker, [8, 8, 8], step=timedelta(0))
    assert tracker.current is not None
    assert tracker.current.sleep_seconds == 0


async def test_stale_and_off_foot_readings_are_ignored(hass: HomeAssistant) -> None:
    """No sleep or wake-up is counted across stale data or a removed sock."""
    tracker = SleepTracker(hass, "S1")
    now = _feed(tracker, [8, 8])
    tracker.update(
        {**ON_FOOT, "sleep_state": 8},
        reading_time=now + timedelta(seconds=10),
        stale=True,
    )
    tracker.update(
        {"charging": 0, "sock_off": True, "sleep_state": 8},
        reading_time=now + timedelta(seconds=20),
        stale=False,
    )
    _feed(tracker, [1], start=now + timedelta(seconds=30))

    assert tracker.current is not None
    assert tracker.current.sleep_seconds == 10
    assert tracker.current.wakeups == 0


async def test_no_session_without_sock_on_foot(hass: HomeAssistant) -> None:
    """A sock lying on the table does not start a session."""
    tracker = SleepTracker(hass, "S1")
    tracker.update(
        {"charging": 0, "sock_off": True, "sleep_state": 1},
        reading_time=START,
        stale=False,
    )
    assert tracker.current is None


async def test_sessions_survive_a_restart(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Saved sessions are restored by a new tracker."""
    tracker = SleepTracker(hass, "S1")
    last = _feed(tracker, [8] * 7 + [1])
    tracker.update(CHARGING, reading_time=last + timedelta(seconds=10), stale=False)
    _feed(tracker, [15, 15], start=last + timedelta(minutes=30))
    await tracker._store.async_save(tracker._data())

    restored = SleepTracker(hass, "S1")
    await restored.async_load()
    assert restored.last is not None
    assert restored.last.wakeups == 1
    assert restored.last.sleep_seconds == 70
    assert restored.current is not None
    assert restored.current.sleep_seconds == 10


@pytest.mark.freeze_time(FRESH_TIME)
async def test_sleep_sensors(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_owlet_api: dict[str, AsyncMock],
    freezer: FrozenDateTimeFactory,
) -> None:
    """The sensors follow the coordinator through a short night."""

    def reading(fixture: str) -> dict[str, Any]:
        data = load_json(fixture)
        data["response"]["REAL_TIME_VITALS"]["data_updated_at"] = (
            dt_util.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
        )
        return data

    current: dict[str, str] = {"fixture": "update_properties_asleep.json"}
    mock_owlet_api["get_properties"].side_effect = lambda *_: reading(
        current["fixture"]
    )

    await setup_integration(hass, mock_config_entry)
    assert state(hass, "sensor", "last_sleep_session_duration").state == "unknown"

    async def poll(fixture: str, times: int = 1) -> None:
        current["fixture"] = fixture
        for _ in range(times):
            freezer.tick(timedelta(seconds=10))
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    await poll("update_properties_asleep.json", 12)
    await poll("update_properties_awake.json")
    assert state(hass, "sensor", "sleep_session_duration").state == "2"
    assert state(hass, "sensor", "sleep_session_wakeups").state == "1"

    await poll("update_properties_charging.json")
    assert state(hass, "sensor", "sleep_session_duration").state == "unknown"
    assert state(hass, "sensor", "last_sleep_session_duration").state == "2"
    assert state(hass, "sensor", "last_sleep_session_wakeups").state == "1"
