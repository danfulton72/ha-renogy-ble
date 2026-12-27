"""Tests for the inverter AC input energy accumulator and persistence."""

from datetime import UTC, datetime, timedelta
from importlib import import_module
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from tests.test_ble import _load_ble_module


def _module():
    """Load the energy logic with the existing Home Assistant stubs."""
    _load_ble_module()
    return import_module("custom_components.renogy_ble.energy")


def _reading(voltage=200, current=5):
    return {"ac_input_voltage": voltage, "ac_input_current": current}


def _start():
    return datetime(2026, 1, 1, 12, tzinfo=UTC)


def test_one_kwh_and_zero_input():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 61)
    start = _start()
    assert meter.value(module.AC_INPUT_ENERGY_TOTAL) is None
    for minute in range(61):
        meter.record(_reading(), start + timedelta(minutes=minute))
    assert meter.total == pytest.approx(1)
    assert meter.daily == pytest.approx(1)
    assert meter.monthly == pytest.approx(1)
    meter.record(_reading(200, 0), start + timedelta(minutes=61))
    stopped_total = meter.total
    meter.record(_reading(200, 0), start + timedelta(minutes=62))
    assert meter.total == stopped_total
    assert meter.power == 0


@pytest.mark.parametrize(
    "invalid", [None, "unavailable", float("nan"), -1, float("inf"), True]
)
def test_invalid_reading_and_gap_are_not_integrated(invalid):
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    start = _start()
    meter.record(_reading(), start)
    meter.record(_reading(current=invalid), start + timedelta(minutes=1))
    assert meter.power is None
    meter.record(_reading(), start + timedelta(minutes=2))
    assert meter.total == 0
    meter.record(_reading(), start + timedelta(minutes=10))
    assert meter.total == 0
    meter.record(_reading(), start + timedelta(minutes=11))
    assert meter.total == pytest.approx(1 / 60)


def test_duplicate_sample_and_failed_poll_break_baseline():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    start = _start()
    meter.record(_reading(), start)
    meter.record(_reading(), start + timedelta(minutes=1))
    meter.record(_reading(), start + timedelta(minutes=1))
    assert meter.total == pytest.approx(1 / 60)
    meter.invalidate()
    meter.record(_reading(), start + timedelta(minutes=2))
    assert meter.total == pytest.approx(1 / 60)


def test_local_month_boundary_splits_interval():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("Europe/Brussels"), 121)
    before = datetime(2026, 1, 31, 22, 59, tzinfo=UTC)
    meter.record(_reading(), before)
    meter.record(_reading(), before + timedelta(seconds=30))
    meter.rollover(before + timedelta(minutes=1))
    assert meter.daily == meter.monthly == 0
    meter.record(_reading(), before + timedelta(minutes=2))
    assert meter.total == pytest.approx(2 / 60)
    assert meter.daily == pytest.approx(1 / 60)
    assert meter.monthly == pytest.approx(1 / 60)


def test_daily_reset_does_not_reset_month():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    before = datetime(2026, 1, 2, 23, 58, tzinfo=UTC)
    meter.record(_reading(), before)
    meter.record(_reading(), before + timedelta(minutes=1))
    meter.rollover(before + timedelta(minutes=2))
    assert meter.daily == 0
    assert meter.monthly == pytest.approx(1 / 60)


def test_restore_and_expired_periods_do_not_count_downtime():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    start = _start()
    meter.record(_reading(), start)
    meter.record(_reading(), start + timedelta(minutes=1))
    restored = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    restored.restore(meter.snapshot(), start + timedelta(minutes=2))
    assert restored.total == restored.daily == restored.monthly == meter.total
    assert restored.power is None
    restored.record(_reading(), start + timedelta(minutes=3))
    assert restored.total == meter.total
    restored.restore(meter.snapshot(), start + timedelta(days=32))
    assert restored.total == meter.total
    assert restored.daily == restored.monthly == 0


def test_dst_fall_back_uses_elapsed_utc_time():
    module = _module()
    meter = module.InverterEnergyAccumulator(ZoneInfo("Europe/London"), 125)
    before = datetime(2026, 10, 25, 0, 59, tzinfo=UTC)
    meter.record(_reading(), before)
    meter.record(_reading(), before + timedelta(minutes=2))
    assert meter.total == pytest.approx(2 / 60)
    assert meter.daily == pytest.approx(2 / 60)


@pytest.mark.asyncio
async def test_meter_persists_and_notifies_at_midnight():
    module = _module()
    accumulator = module.InverterEnergyAccumulator(ZoneInfo("UTC"), 125)
    store = MagicMock(async_save=AsyncMock())
    notify = MagicMock()
    meter = module.InverterEnergyMeter(accumulator, store, notify)
    cancel = MagicMock()
    meter._cancel_rollover = cancel
    start = _start()
    meter.record(_reading(), start)
    meter.record(_reading(), start + timedelta(minutes=1))
    store.async_delay_save.assert_called_once()
    snapshot_fn, _ = store.async_delay_save.call_args.args
    assert snapshot_fn()["total"] == pytest.approx(1 / 60)
    await meter._async_rollover(start + timedelta(days=1))
    notify.assert_called_once()
    assert accumulator.daily == 0
    await meter.async_close()
    cancel.assert_called_once()
    store.async_save.assert_awaited_once_with(accumulator.snapshot())
    meter.record(_reading(), start + timedelta(days=1, minutes=1))
    assert accumulator.total == pytest.approx(1 / 60)
