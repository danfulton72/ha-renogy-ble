"""Estimate inverter AC input energy from fresh BLE telemetry."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store

AC_INPUT_FIELDS = ("ac_input_voltage", "ac_input_current")
AC_INPUT_POWER = "ac_input_power"
AC_INPUT_ENERGY_TOTAL = "ac_input_energy_total"
AC_INPUT_ENERGY_DAILY = "ac_input_energy_daily"
AC_INPUT_ENERGY_MONTHLY = "ac_input_energy_monthly"
AC_INPUT_ENERGY_KEYS = (
    AC_INPUT_POWER,
    AC_INPUT_ENERGY_TOTAL,
    AC_INPUT_ENERGY_DAILY,
    AC_INPUT_ENERGY_MONTHLY,
)
# The inverter does not report input power factor. These are estimates, not
# measurements of active power.
POWER_FACTOR = 1.0
STORAGE_VERSION = 1
SAVE_DELAY = 5


def _nonnegative_number(value: Any) -> float | None:
    """Return a finite nonnegative number, or None for invalid telemetry."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except TypeError, ValueError, OverflowError:
        return None
    return number if math.isfinite(number) and number >= 0 else None


def estimate_ac_input_power(data: Mapping[str, Any]) -> float | None:
    """Estimate watts from voltage and current, assuming unity power factor."""
    voltage = _nonnegative_number(data.get(AC_INPUT_FIELDS[0]))
    current = _nonnegative_number(data.get(AC_INPUT_FIELDS[1]))
    if voltage is None or current is None:
        return None
    power = voltage * current * POWER_FACTOR
    return power if math.isfinite(power) else None


class InverterEnergyAccumulator:
    """Accumulate estimated kWh from consecutive valid samples."""

    def __init__(self, timezone: ZoneInfo, max_gap_seconds: float) -> None:
        self.timezone = timezone
        self.max_gap_seconds = max_gap_seconds
        self.total = self.daily = self.monthly = 0.0
        self.day: str | None = None
        self.month: str | None = None
        self.has_sample = False
        self.power: float | None = None
        self._last_sample: datetime | None = None

    def snapshot(self) -> dict[str, Any]:
        """Serialize counters, never the integration baseline."""
        return {
            "total": self.total,
            "daily": self.daily,
            "monthly": self.monthly,
            "day": self.day,
            "month": self.month,
            "has_sample": self.has_sample,
        }

    def restore(self, data: Mapping[str, Any], now: datetime) -> None:
        """Restore persisted counters without estimating energy during downtime."""
        self.total = _nonnegative_number(data.get("total")) or 0.0
        self.daily = _nonnegative_number(data.get("daily")) or 0.0
        self.monthly = _nonnegative_number(data.get("monthly")) or 0.0
        self.day = data.get("day")
        self.month = data.get("month")
        self.has_sample = data.get("has_sample") is True
        self.invalidate()
        self.rollover(now)

    def rollover(self, now: datetime) -> bool:
        """Reset expired calendar periods even when no BLE samples arrive."""
        local = now.astimezone(self.timezone)
        day = local.date().isoformat()
        month = day[:7]
        changed = False
        if self.day != day:
            self.day = day
            self.daily = 0.0
            changed = True
        if self.month != month:
            self.month = month
            self.monthly = 0.0
            changed = True
        return changed

    def invalidate(self) -> None:
        """Break the integration interval on failure or invalid telemetry."""
        self.power = None
        self._last_sample = None

    def record(self, data: Mapping[str, Any], now: datetime) -> bool:
        """Integrate the previous reading over the elapsed valid interval."""
        now = now.astimezone(UTC)
        changed = self.rollover(now)
        power = estimate_ac_input_power(data)
        if power is None:
            self.invalidate()
            return changed

        previous = self._last_sample
        if previous is not None and self.power is not None:
            seconds = (now - previous).total_seconds()
            if seconds == 0:
                return changed
            if 0 < seconds <= self.max_gap_seconds:
                local = now.astimezone(self.timezone)
                day_start = local.replace(
                    hour=0, minute=0, second=0, microsecond=0
                ).astimezone(UTC)
                month_start = local.replace(
                    day=1, hour=0, minute=0, second=0, microsecond=0
                ).astimezone(UTC)
                rate = self.power / 3_600_000
                self.total += rate * seconds
                # Only the part of the interval inside the current calendar
                # period belongs to that period's counter.
                self.daily += rate * (now - max(previous, day_start)).total_seconds()
                self.monthly += (
                    rate * (now - max(previous, month_start)).total_seconds()
                )
                changed |= self.power > 0

        changed |= not self.has_sample
        self.has_sample = True
        self.power = power
        self._last_sample = now
        return changed

    def value(self, key: str) -> float | None:
        """Return the requested entity value without changing counters."""
        if key == AC_INPUT_POWER:
            return self.power
        if not self.has_sample:
            return None
        return {
            AC_INPUT_ENERGY_TOTAL: self.total,
            AC_INPUT_ENERGY_DAILY: self.daily,
            AC_INPUT_ENERGY_MONTHLY: self.monthly,
        }.get(key)


class InverterEnergyMeter:
    """Manage persistent per-entry inverter counters and calendar resets."""

    def __init__(
        self,
        accumulator: InverterEnergyAccumulator,
        store: Store[dict[str, Any]],
        notify: Callable[[], None],
    ) -> None:
        self.accumulator = accumulator
        self._store = store
        self._notify = notify
        self._cancel_rollover: Callable[[], None] | None = None
        self._save_pending = False
        self._closed = False

    @classmethod
    async def async_setup(
        cls,
        hass: HomeAssistant,
        entry_id: str,
        scan_interval: int,
        notify: Callable[[], None],
    ) -> InverterEnergyMeter:
        """Restore state and subscribe to local calendar boundaries."""
        from homeassistant.helpers.event import async_track_time_change
        from homeassistant.helpers.storage import Store

        accumulator = InverterEnergyAccumulator(
            ZoneInfo(hass.config.time_zone), max_gap_seconds=2 * scan_interval + 5
        )
        store = Store[dict[str, Any]](
            hass,
            STORAGE_VERSION,
            f"renogy_ble.{entry_id}.ac_input_energy",
            atomic_writes=True,
        )
        meter = cls(accumulator, store, notify)
        stored = await store.async_load()
        accumulator.restore(stored or {}, datetime.now(UTC))
        meter._cancel_rollover = async_track_time_change(
            hass, meter._async_rollover, hour=0, minute=0, second=0
        )
        return meter

    def record(self, data: Mapping[str, Any], now: datetime) -> None:
        """Update counters once per successful telemetry read."""
        if not self._closed and self.accumulator.record(data, now):
            self._schedule_save()

    def invalidate(self) -> None:
        """Stop integrating across failed or unavailable reads."""
        self.accumulator.invalidate()

    async def _async_rollover(self, now: datetime) -> None:
        """Reset and publish expired counters even while the device is offline."""
        if not self._closed and self.accumulator.rollover(now):
            self._schedule_save()
            self._notify()

    def _schedule_save(self) -> None:
        """Coalesce writes without postponing them indefinitely."""
        if self._save_pending:
            return
        self._save_pending = True
        self._store.async_delay_save(self._snapshot_for_save, SAVE_DELAY)

    def _snapshot_for_save(self) -> dict[str, Any]:
        """Provide the latest state when Home Assistant writes the store."""
        self._save_pending = False
        return self.accumulator.snapshot()

    async def async_close(self) -> None:
        """Cancel the reset subscription and flush counters before reload."""
        self._closed = True
        if self._cancel_rollover is not None:
            self._cancel_rollover()
            self._cancel_rollover = None
        await self._store.async_save(self.accumulator.snapshot())
