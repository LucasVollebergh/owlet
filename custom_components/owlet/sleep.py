"""Sleep session statistics derived from the sock's sleep state.

The Owlet cloud reports the current sleep state with every poll. A sleep
session runs from the moment the sock is on the foot until it goes on the
charger. During a session the time spent in light or deep sleep is added up
and every change from sleeping to awake counts as a wake-up. The numbers are
estimates based on polling, so they can differ from the Owlet app.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN

STORAGE_VERSION = 1
SAVE_DELAY = 30

AWAKE = 1
ASLEEP = (8, 15)

# A longer gap between two readings (restart, outage, stale data) is not
# counted, so a missed hour is never booked as sleep.
MAX_GAP = timedelta(minutes=5)


@dataclass
class SleepSession:
    """Totals of one sleep session."""

    started: str
    sleep_seconds: float = 0
    wakeups: int = 0
    ended: str | None = None

    @property
    def sleep_minutes(self) -> int:
        """Return the time asleep in whole minutes."""
        return int(self.sleep_seconds // 60)


class SleepTracker:
    """Track sleep sessions for one sock and persist them across restarts."""

    def __init__(self, hass: HomeAssistant, serial: str) -> None:
        """Initialise the tracker."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.sleep.{serial}"
        )
        self.current: SleepSession | None = None
        self.last: SleepSession | None = None
        self._last_state: int | None = None
        self._last_seen: datetime | None = None

    async def async_load(self) -> None:
        """Restore sessions saved before a restart."""
        data = await self._store.async_load() or {}
        if current := data.get("current"):
            self.current = SleepSession(**current)
        if last := data.get("last"):
            self.last = SleepSession(**last)

    def update(
        self,
        properties: dict[str, Any],
        *,
        reading_time: datetime | None,
        stale: bool,
    ) -> None:
        """Update the statistics with a fresh set of sock properties."""
        now = reading_time or dt_util.utcnow()
        on_foot = not properties.get("charging") and not properties.get("sock_off")

        if properties.get("charging"):
            self._end_session(now)
            return
        if not on_foot or stale:
            # Sock is off the foot or data is old: keep the session, but do not
            # count the gap as sleep nor a later awake reading as a wake-up.
            self._last_seen = None
            self._last_state = None
            return

        state = properties.get("sleep_state")
        if self.current is None:
            self.current = SleepSession(started=now.isoformat())
            self._last_state = None
            self._last_seen = None

        if (
            self._last_seen is not None
            and self._last_state in ASLEEP
            and timedelta(0) < now - self._last_seen <= MAX_GAP
        ):
            self.current.sleep_seconds += (now - self._last_seen).total_seconds()
        if self._last_state in ASLEEP and state == AWAKE:
            self.current.wakeups += 1

        if now != self._last_seen:
            self._last_seen = now
        self._last_state = state
        self._async_save()

    def _end_session(self, now: datetime) -> None:
        """Close the running session when the sock goes on the charger."""
        self._last_state = None
        self._last_seen = None
        if self.current is None:
            return
        self.current.ended = now.isoformat()
        self.last = self.current
        self.current = None
        self._async_save()

    def _async_save(self) -> None:
        self._store.async_delay_save(self._data, SAVE_DELAY)

    def _data(self) -> dict[str, Any]:
        return {
            "current": asdict(self.current) if self.current else None,
            "last": asdict(self.last) if self.last else None,
        }
