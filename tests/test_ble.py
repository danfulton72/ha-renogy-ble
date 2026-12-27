"""Tests for Renogy BLE coordinator error handling."""

import asyncio
import sys
import types
from enum import Enum
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _install_module_stubs() -> None:
    """Install minimal module stubs to import the BLE coordinator."""
    from tests.mocks import ha_bluetooth, ha_coordinator

    bleak_module = cast(Any, types.ModuleType("bleak"))

    class BleakError(Exception):
        """Stub BleakError for testing."""

    class BleakClient:
        """Stub BleakClient for sustained shunt tests."""

        def set_disconnected_callback(self, _callback) -> None:
            """Store disconnect callback."""

        async def start_notify(self, *_args, **_kwargs) -> None:
            """Start notifications."""

        async def stop_notify(self, *_args, **_kwargs) -> None:
            """Stop notifications."""

        async def disconnect(self) -> None:
            """Disconnect the client."""

    bleak_module.BleakError = BleakError
    bleak_module.BleakClient = BleakClient
    sys.modules["bleak"] = bleak_module
    bleak_characteristic_module = cast(
        Any, types.ModuleType("bleak.backends.characteristic")
    )
    bleak_characteristic_module.BleakGATTCharacteristic = object
    sys.modules["bleak.backends.characteristic"] = bleak_characteristic_module
    retry_connector_module = cast(Any, types.ModuleType("bleak_retry_connector"))
    retry_connector_module.clear_cache = AsyncMock(return_value=False)
    retry_connector_module.close_stale_connections_by_address = AsyncMock()
    retry_connector_module.establish_connection = AsyncMock(return_value=BleakClient())
    sys.modules["bleak_retry_connector"] = retry_connector_module

    core_module = cast(Any, types.ModuleType("homeassistant.core"))

    class CoreState(str, Enum):
        """Stub CoreState enum for testing."""

        running = "running"

    def callback(func):
        """Return the function unchanged for testing."""
        return func

    core_module.CoreState = CoreState
    core_module.HomeAssistant = object
    core_module.callback = callback

    helpers_event_module = cast(Any, types.ModuleType("homeassistant.helpers.event"))
    helpers_event_module.async_track_time_interval = MagicMock()

    bluetooth_module = cast(Any, types.ModuleType("homeassistant.components.bluetooth"))
    bluetooth_module.BluetoothChange = ha_bluetooth.BluetoothChange
    bluetooth_module.BluetoothScanningMode = ha_bluetooth.BluetoothScanningMode
    bluetooth_module.BluetoothServiceInfoBleak = ha_bluetooth.BluetoothServiceInfoBleak
    bluetooth_module.async_get_scanner = MagicMock(return_value=MagicMock())
    bluetooth_module.async_scanner_count = MagicMock(return_value=1)
    bluetooth_module.async_last_service_info = MagicMock()
    bluetooth_module.async_ble_device_from_address = MagicMock()
    bluetooth_module.async_register_callback = MagicMock()

    components_module = cast(Any, types.ModuleType("homeassistant.components"))
    components_module.bluetooth = bluetooth_module

    homeassistant_module = cast(Any, types.ModuleType("homeassistant"))
    sys.modules["homeassistant"] = homeassistant_module
    sys.modules["homeassistant.components"] = components_module
    sys.modules["homeassistant.components.bluetooth"] = bluetooth_module
    sys.modules["homeassistant.components.bluetooth.active_update_coordinator"] = (
        ha_coordinator
    )
    sys.modules["homeassistant.core"] = core_module
    sys.modules["homeassistant.helpers.event"] = helpers_event_module
    config_entries_module = cast(Any, types.ModuleType("homeassistant.config_entries"))
    config_entries_module.ConfigEntry = object
    sys.modules["homeassistant.config_entries"] = config_entries_module
    helpers_module = cast(Any, types.ModuleType("homeassistant.helpers"))
    device_registry_module = cast(
        Any, types.ModuleType("homeassistant.helpers.device_registry")
    )
    device_registry_module.async_get = MagicMock()
    sys.modules["homeassistant.helpers"] = helpers_module
    sys.modules["homeassistant.helpers.device_registry"] = device_registry_module
    const_module = cast(Any, types.ModuleType("homeassistant.const"))
    const_module.CONF_ADDRESS = "address"
    const_module.EVENT_HOMEASSISTANT_STARTED = "homeassistant_started"

    class Platform(str, Enum):
        """Stub Platform enum for testing."""

        SENSOR = "sensor"
        NUMBER = "number"
        SELECT = "select"
        SWITCH = "switch"

    const_module.Platform = Platform
    sys.modules["homeassistant.const"] = const_module

    renogy_ble_module = cast(Any, types.ModuleType("renogy_ble"))
    renogy_ble_ble_module = cast(Any, types.ModuleType("renogy_ble.ble"))
    renogy_ble_shunt_module = cast(Any, types.ModuleType("renogy_ble.shunt"))

    class RenogyBleClient:
        """Stub RenogyBleClient for testing."""

        def __init__(self, scanner, transport_mode="per_operation", device_id=0xFF):
            self.scanner = scanner
            self.transport_mode = transport_mode
            self.device_id = device_id
            self.close = AsyncMock()

        async def read_device(self, device):
            return MagicMock(success=True, error=None)

    class RenogyBLEDevice:
        """Stub RenogyBLEDevice for testing."""

        def __init__(
            self,
            ble_device,
            advertisement_rssi,
            device_type=None,
            manufacturer_data=None,
            advertisement_name=None,
            max_failures=3,
            unavailable_retry_interval=10,
        ):
            self.ble_device = ble_device
            self.address = ble_device.address
            self.name = ble_device.name or "Unknown Renogy Device"
            self.advertised_name = advertisement_name or ble_device.name
            self.rssi = advertisement_rssi
            self.device_type = device_type
            self.manufacturer_data = manufacturer_data or {}
            self.max_failures = max_failures
            self.unavailable_retry_interval = unavailable_retry_interval
            self.parsed_data = {}
            self.failure_count = 0
            self.is_available = True
            self.should_retry_connection = True

            def _update_availability(success, _error=None):
                if success:
                    self.failure_count = 0
                    self.is_available = True
                    return

                self.failure_count += 1
                if self.failure_count >= self.max_failures:
                    self.is_available = False

            self.update_availability = MagicMock(side_effect=_update_availability)

    def clean_device_name(name: str) -> str:
        """Return a cleaned device name for testing."""
        return name.strip()

    class RenogyBleReadResult:
        """Stub read result matching the real library interface."""

        def __init__(self, success: bool, parsed_data: dict[str, Any], error=None):
            self.success = success
            self.parsed_data = parsed_data
            self.error = error

    renogy_ble_ble_module.RenogyBleClient = RenogyBleClient
    renogy_ble_ble_module.INVERTER_DEVICE_ID = 0x20
    renogy_ble_ble_module.RenogyBLEDevice = RenogyBLEDevice
    renogy_ble_ble_module.RenogyBleReadResult = RenogyBleReadResult
    renogy_ble_ble_module.clean_device_name = clean_device_name
    renogy_ble_ble_module.LOAD_CONTROL_REGISTER = 0x010A

    class ShuntBleClient:
        """Stub shunt client matching the library interface."""

        async def read_device(self, device):
            return RenogyBleReadResult(True, getattr(device, "parsed_data", {}), None)

    renogy_ble_shunt_module.ShuntBleClient = ShuntBleClient
    renogy_ble_shunt_module.SHUNT_EXPECTED_PAYLOAD_LENGTH = 110
    renogy_ble_shunt_module.SHUNT_NOTIFY_CHAR_UUID = (
        "0000c411-0000-1000-8000-00805f9b34fb"
    )

    class ShuntNotificationDecoder:
        """Stub decoder that completes no readings unless a test overrides it."""

        def feed(self, _data: bytes) -> list[dict[str, Any]]:
            return []

        def reset_buffer(self) -> None:
            """Discard buffered bytes."""

    renogy_ble_shunt_module.ShuntNotificationDecoder = ShuntNotificationDecoder

    sys.modules["renogy_ble"] = renogy_ble_module
    sys.modules["renogy_ble.ble"] = renogy_ble_ble_module
    sys.modules["renogy_ble.shunt"] = renogy_ble_shunt_module


def _load_ble_module():
    """Load the BLE module with stubs in place."""
    _install_module_stubs()
    sys.modules.pop("custom_components.renogy_ble.ble", None)
    sys.modules.pop("custom_components.renogy_ble", None)

    import importlib

    return importlib.import_module("custom_components.renogy_ble.ble")


def _decoder_returning(*payloads: tuple[bytes, dict[str, Any]]) -> MagicMock:
    """Return a decoder stub completing one reading per fed notification."""
    queue = list(payloads)

    def _feed(_data: bytes) -> list[dict[str, Any]]:
        raw, parsed = queue.pop(0) if len(queue) > 1 else queue[0]
        reading = dict(parsed)
        reading["raw_payload"] = raw.hex()
        reading["raw_words"] = [
            int.from_bytes(raw[i : i + 2], "big") for i in range(0, len(raw) - 1, 2)
        ]
        return [reading]

    return MagicMock(feed=MagicMock(side_effect=_feed), reset_buffer=MagicMock())


class _GraceDevice:
    """Device fake with the same consecutive-failure grace contract."""

    def __init__(self, max_failures: int = 3) -> None:
        self.failure_count = 0
        self.max_failures = max_failures
        self.available = True
        self.parsed_data = {"battery_voltage": 12.6}

    @property
    def is_available(self) -> bool:
        """Return whether the failure grace remains."""
        return self.available and self.failure_count < self.max_failures

    def update_availability(self, success: bool, _error=None) -> None:
        """Update consecutive failures like RenogyBLEDevice."""
        if success:
            self.failure_count = 0
            self.available = True
            return

        self.failure_count += 1
        if self.failure_count >= self.max_failures:
            self.available = False


def test_refresh_without_service_info_exhausts_device_grace() -> None:
    """Repeated refresh failures must eventually mark cached entities unavailable."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    device = _GraceDevice()
    coordinator.device = device
    coordinator.data = dict(device.parsed_data)
    coordinator._service_info_for_operation = MagicMock(return_value=None)
    coordinator._can_use_cached_device_without_service_info = MagicMock(
        return_value=False
    )
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    for _ in range(2):
        asyncio.run(coordinator.async_request_refresh())
        assert device.is_available is True

    asyncio.run(coordinator.async_request_refresh())

    assert device.is_available is False
    assert coordinator.last_update_success is False
    assert listener.call_count == 3


def test_unavailable_event_updates_device_grace() -> None:
    """A Bluetooth unavailable event must count toward device failure grace."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    device = _GraceDevice()
    coordinator.device = device
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )

    coordinator._async_handle_unavailable(service_info)

    assert device.failure_count == 1
    assert coordinator.last_update_success is False
    listener.assert_called_once_with()


def test_refresh_exception_notifies_after_updating_device_grace() -> None:
    """An unexpected polling error must publish its availability transition."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    device = _GraceDevice(max_failures=1)
    coordinator.device = device
    coordinator._service_info_for_operation = MagicMock(return_value=MagicMock())
    coordinator._async_poll_device = AsyncMock(side_effect=RuntimeError("poll failed"))
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    asyncio.run(coordinator.async_request_refresh())

    assert device.is_available is False
    assert coordinator.last_update_success is False
    listener.assert_called_once_with()


def test_listener_exception_does_not_update_device_grace() -> None:
    """A listener bug after a successful poll is not a BLE communication failure."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    device = _GraceDevice(max_failures=1)
    coordinator.device = device
    coordinator._service_info_for_operation = MagicMock(return_value=MagicMock())
    coordinator._async_poll_device = AsyncMock(return_value={"battery_voltage": 12.6})
    coordinator.async_add_listener(MagicMock(side_effect=RuntimeError("listener")))

    with pytest.raises(RuntimeError, match="listener"):
        asyncio.run(coordinator.async_request_refresh())

    assert device.failure_count == 0
    assert device.is_available is True
    assert coordinator.last_update_success is True


def test_read_device_data_handles_ble_errors():
    """Ensure BLE read exceptions update availability and return False."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )

    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )

    coordinator._ble_client.read_device = AsyncMock(
        side_effect=ble_module.BleakError("read failed")
    )

    success = asyncio.run(coordinator._read_device_data(service_info))

    assert success is False
    assert coordinator.last_update_success is False
    assert coordinator.device.is_available is True
    coordinator.device.update_availability.assert_called_once()
    call_args = coordinator.device.update_availability.call_args[0]
    assert call_args[0] is False
    assert "read failed" in str(call_args[1])


def test_read_failures_respect_configured_availability_grace():
    """Entities stay available until the configured failure threshold is reached."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        max_failures=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._ble_client.read_device = AsyncMock(
        side_effect=ble_module.BleakError("read failed")
    )

    assert asyncio.run(coordinator._read_device_data(service_info)) is False
    assert coordinator.last_update_success is False
    assert coordinator.device.is_available is True

    assert asyncio.run(coordinator._read_device_data(service_info)) is False
    assert coordinator.last_update_success is False
    assert coordinator.device.is_available is False


def test_sustained_shunt_device_defaults_to_generic_client():
    """Ensure sustained SHUNT300 mode avoids the library shunt read client."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )

    assert coordinator._ble_client.__class__.__name__ == "RenogyBleClient"


def test_update_device_detects_battery_from_manufacturer_data_only():
    """Battery manufacturer data should override missing battery name prefixes."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-123456",
        rssi=-60,
    )
    service_info.advertisement.manufacturer_data = {0xE14C: b"\x01"}

    device = coordinator._update_device_from_service_info(service_info)

    assert coordinator.device_type == "battery"
    assert device.device_type == "battery"
    assert device.manufacturer_data == {0xE14C: b"\x01"}


def test_update_device_applies_configured_grace_and_reconnect_interval():
    """The coordinator constructs the device with its grace/reconnect settings."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        max_failures=5,
        unavailable_retry_interval=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-123456",
        rssi=-60,
    )

    device = coordinator._update_device_from_service_info(service_info)

    assert device.max_failures == 5
    assert device.unavailable_retry_interval == 2


def test_poll_skips_connection_during_unavailable_retry_cooldown():
    """An unavailable intermittent device should not reconnect before cooldown."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        unavailable_retry_interval=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-123456",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator.device.should_retry_connection = False
    coordinator._ble_client.read_device = AsyncMock()

    result = asyncio.run(coordinator._async_poll_device(service_info))

    assert result == {}
    coordinator._ble_client.read_device.assert_not_awaited()


def test_update_device_preserves_cached_manufacturer_data() -> None:
    """Later advertisements should not erase cached manufacturer data."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    initial_service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name=None,
        rssi=-60,
    )
    initial_service_info.advertisement.manufacturer_data = {0xE14C: b"\x01"}
    coordinator._update_device_from_service_info(initial_service_info)

    later_service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name=None,
        rssi=-55,
    )
    later_service_info.advertisement.manufacturer_data = {}

    device = coordinator._update_device_from_service_info(later_service_info)

    assert coordinator.device_type == "battery"
    assert device.device_type == "battery"
    assert device.manufacturer_data == {0xE14C: b"\x01"}


def test_intermittent_shunt_device_uses_library_shunt_client():
    """Ensure intermittent SHUNT300 mode keeps using the library shunt client."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="intermittent",
    )

    assert coordinator._ble_client.__class__.__name__ == "ShuntBleClient"


def test_non_shunt_device_defaults_to_intermittent_client():
    """Ensure non-shunt devices default to reconnect-per-refresh transport."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )

    assert coordinator._ble_client.__class__.__name__ == "RenogyBleClient"
    assert coordinator._ble_client.transport_mode == "per_operation"


def test_inverter_client_uses_inverter_modbus_device_id() -> None:
    """Inverter writes should use the same device ID as inverter reads."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="inverter",
    )

    assert coordinator._ble_client.device_id == 0x20


def test_non_shunt_persistent_mode_uses_library_persistent_transport():
    """Ensure non-shunt persistent mode opts into the library session transport."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )

    assert coordinator._ble_client.__class__.__name__ == "RenogyBleClient"
    assert coordinator._ble_client.transport_mode == "persistent_session"


def test_non_shunt_persistent_mode_does_not_rebuild_client_on_update():
    """Ensure persistent non-shunt updates keep the same library client instance."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )
    original_client = coordinator._ble_client
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )

    coordinator._update_device_from_service_info(service_info)
    coordinator._update_device_from_service_info(service_info)

    assert coordinator._ble_client is original_client


def test_async_shutdown_closes_persistent_library_client():
    """Ensure coordinator shutdown releases any persistent library session."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )

    asyncio.run(coordinator.async_shutdown())

    coordinator._ble_client.close.assert_awaited_once()


def test_persistent_refresh_uses_cached_device_when_service_info_expires():
    """Ensure persistent sessions still poll after HA drops advertisement cache."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator._async_poll_device = AsyncMock(return_value={})
    ble_module.bluetooth.async_last_service_info.return_value = None

    asyncio.run(coordinator.async_request_refresh())

    coordinator._async_poll_device.assert_awaited_once_with(None)
    logger.error.assert_not_called()


def test_refresh_without_service_info_still_fails_without_cached_device():
    """Ensure missing service info still fails without persistent cached context."""
    ble_module = _load_ble_module()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    ble_module.bluetooth.async_last_service_info.return_value = None

    asyncio.run(coordinator.async_request_refresh())

    assert coordinator.last_update_success is False
    logger.error.assert_called_once()


def test_missing_service_info_respects_configured_availability_grace():
    """Advertisement loss should count toward the same configured threshold."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        max_failures=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    ble_module.bluetooth.async_last_service_info.return_value = None
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    asyncio.run(coordinator.async_request_refresh())
    assert coordinator.last_update_success is False
    assert coordinator.device.is_available is True

    asyncio.run(coordinator.async_request_refresh())
    assert coordinator.last_update_success is False
    assert listener.call_count == 2


def test_bluetooth_unavailable_event_respects_configured_grace():
    """Bluetooth unavailable events should honor the failure threshold."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        max_failures=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)

    coordinator._async_handle_unavailable(service_info)
    assert coordinator.last_update_success is False
    assert coordinator.device.is_available is True

    coordinator._async_handle_unavailable(service_info)
    assert coordinator.last_update_success is False


def test_read_device_data_uses_cached_device_without_service_info():
    """Ensure reads can reuse the cached BLE device for persistent sessions."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator._ble_client.read_device = AsyncMock(
        return_value=MagicMock(success=True, error=None)
    )
    coordinator.device.parsed_data = {"battery_voltage": 14.4}

    success = asyncio.run(coordinator._read_device_data(None))

    assert success is True
    coordinator._ble_client.read_device.assert_awaited_once_with(coordinator.device)
    assert coordinator.data == {"battery_voltage": 14.4}


def test_persistent_load_write_uses_cached_device_when_service_info_expires():
    """Ensure load writes can reuse persistent cached device context."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
        non_shunt_connection_mode="persistent_session",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator._ble_client.write_single_register = AsyncMock(
        return_value=MagicMock(success=True, error=None)
    )
    ble_module.bluetooth.async_last_service_info.return_value = None

    success = asyncio.run(coordinator.async_set_load_state(True))

    assert success is True
    coordinator._ble_client.write_single_register.assert_awaited_once_with(
        coordinator.device,
        0x010A,
        1,
    )


def test_direct_poll_notifies_entities_after_external_control_change():
    """Bluetooth-driven polls must publish physical inverter state changes."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="inverter",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator.device.parsed_data = {
        "model": "RIV1230PCH-23S",
        "inverter_output": 0,
    }
    coordinator.data = dict(coordinator.device.parsed_data)

    async def read_external_change(_service_info):
        coordinator.device.parsed_data["inverter_output"] = 1
        coordinator.data = dict(coordinator.device.parsed_data)
        return True

    coordinator._read_device_data = AsyncMock(side_effect=read_external_change)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    result = asyncio.run(coordinator._async_poll_device(service_info))

    assert result["inverter_output"] == 1
    listener.assert_called_once_with()


def test_manual_refresh_does_not_double_notify_after_successful_poll():
    """Manual refresh should publish one entity update, not two."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="BT-TH-12345",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator.device.parsed_data = {"battery_voltage": 14.2}
    coordinator._ble_client.read_device = AsyncMock(
        return_value=MagicMock(success=True, error=None)
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    asyncio.run(coordinator.async_request_refresh())

    listener.assert_called_once_with()


def test_sustained_shunt_refresh_does_not_poll():
    """Ensure sustained SHUNT300 refresh requests do not open a competing read."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    coordinator._async_poll_device = AsyncMock()

    asyncio.run(coordinator.async_request_refresh())

    coordinator._async_poll_device.assert_not_awaited()


def test_sustained_shunt_notification_ignores_duplicate_payloads():
    """Ensure identical sustained shunt payloads do not spam listeners."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.loop.call_soon_threadsafe = lambda callback: callback()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    coordinator.device = MagicMock(parsed_data={})
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    payload = (
        b"\x01\x02",
        {
            "shunt_voltage": 13.2,
            "shunt_current": 1.5,
            "shunt_power": 19.8,
            "shunt_soc": 85.0,
        },
    )
    coordinator._shunt_decoder = _decoder_returning(payload)

    with patch.object(ble_module.time, "monotonic", side_effect=[100.0, 110.0]):
        coordinator._process_sustained_shunt_notification(b"first")
        coordinator._process_sustained_shunt_notification(b"second")

    assert coordinator.data["shunt_voltage"] == 13.2
    assert listener.call_count == 1


def test_sustained_shunt_notification_rejects_large_soc_jump():
    """Ensure SOC jumps over 20 points do not replace the last accepted SOC."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.loop.call_soon_threadsafe = lambda callback: callback()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    coordinator.device = MagicMock(parsed_data={})
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    coordinator._shunt_decoder = _decoder_returning(
        *[
            (
                b"\x01\x02",
                {
                    "shunt_voltage": 13.2,
                    "shunt_current": 1.5,
                    "shunt_power": 19.8,
                    "shunt_soc": 85.0,
                },
            ),
            (
                b"\x03\x04",
                {
                    "shunt_voltage": 13.3,
                    "shunt_current": 1.6,
                    "shunt_power": 21.3,
                    "shunt_soc": 40.0,
                },
            ),
        ]
    )

    with patch.object(ble_module.time, "monotonic", side_effect=[100.0, 110.0]):
        coordinator._process_sustained_shunt_notification(b"first")
        coordinator._process_sustained_shunt_notification(b"second")

    assert coordinator.data["shunt_soc"] == 85.0
    assert coordinator.device.parsed_data["shunt_soc"] == 85.0
    assert coordinator.data["shunt_voltage"] == 13.3
    assert listener.call_count == 2


def test_shunt_soc_guard_accepts_twenty_point_change():
    """Ensure an SOC change of exactly 20 percentage points is accepted."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="intermittent",
    )
    coordinator.data = {"shunt_soc": 80.0}
    parsed_data = {"shunt_soc": 60.0}

    coordinator._filter_shunt_soc_jump(parsed_data)

    assert parsed_data["shunt_soc"] == 60.0


def test_sustained_shunt_notification_populates_raw_words():
    """Ensure sustained shunt updates expose raw_words for diagnostics."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.loop.call_soon_threadsafe = lambda callback: callback()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    coordinator.device = MagicMock(parsed_data={})

    payload = (
        b"\x12\x34\xab\xcd",
        {
            "shunt_voltage": 13.2,
            "shunt_current": 1.5,
            "shunt_power": 19.8,
            "shunt_soc": 85.0,
        },
    )
    coordinator._shunt_decoder = _decoder_returning(payload)

    with patch.object(ble_module.time, "monotonic", return_value=100.0):
        assert coordinator._process_sustained_shunt_notification(b"payload") is True

    assert coordinator.data["raw_payload"] == "1234abcd"
    assert coordinator.data["raw_words"] == [0x1234, 0xABCD]
    assert coordinator.device.parsed_data["raw_words"] == [0x1234, 0xABCD]


def test_sustained_shunt_notification_recovers_from_duplicate_payload_after_error():
    """Ensure duplicate payloads still restore availability after listener errors."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.loop.call_soon_threadsafe = lambda callback: callback()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
        max_failures=1,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    coordinator._update_device_from_service_info(service_info)
    listener = MagicMock()
    coordinator.async_add_listener(listener)

    payload = (
        b"\x01\x02",
        {
            "shunt_voltage": 13.2,
            "shunt_current": 1.5,
            "shunt_power": 19.8,
            "shunt_soc": 85.0,
        },
    )
    coordinator._shunt_decoder = _decoder_returning(payload)

    with patch.object(ble_module.time, "monotonic", side_effect=[100.0, 110.0]):
        coordinator._process_sustained_shunt_notification(b"first")
        coordinator._record_poll_availability(False, RuntimeError("disconnected"))
        assert coordinator.device.failure_count == 1
        coordinator._process_sustained_shunt_notification(b"second")

    assert coordinator.last_update_success is True
    assert coordinator.device.failure_count == 0
    assert listener.call_count == 2
    assert coordinator.device.update_availability.call_args_list[-1][0] == (True, None)


def test_sustained_shunt_listener_cancellation_awaits_disconnect():
    """Ensure listener cancellation releases the active client inline."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    client = MagicMock()
    client.is_connected = True
    client.start_notify = AsyncMock()
    client.disconnect = AsyncMock()
    ble_module.establish_connection = AsyncMock(return_value=client)
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        try:
            asyncio.run(coordinator._shunt_notification_loop())
        except asyncio.CancelledError:
            pass
    finally:
        ble_module.asyncio.sleep = original_sleep

    client.disconnect.assert_awaited_once()
    assert coordinator._active_shunt_client is None


def test_sustained_shunt_notification_handler_logs_and_recovers():
    """Ensure callback exceptions are logged instead of escaping the notify handler."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    coordinator._process_sustained_shunt_notification = MagicMock(
        side_effect=RuntimeError("bad packet")
    )
    client = MagicMock()
    client.is_connected = False

    async def _start_notify(_uuid, callback) -> None:
        callback("sender", bytearray(b"packet"))

    client.start_notify = AsyncMock(side_effect=_start_notify)
    client.disconnect = AsyncMock()
    ble_module.establish_connection = AsyncMock(return_value=client)
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        try:
            asyncio.run(coordinator._shunt_notification_loop())
        except asyncio.CancelledError:
            pass
    finally:
        ble_module.asyncio.sleep = original_sleep

    logger.warning.assert_called_once()
    client.disconnect.assert_not_awaited()


def test_sustained_shunt_listener_error_notifies_entities():
    """Ensure sustained listener errors notify listeners about availability changes."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    hass.loop.call_soon_threadsafe = lambda callback: callback()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
        max_failures=1,
    )
    listener = MagicMock()
    coordinator.async_add_listener(listener)
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    client = MagicMock()
    client.start_notify = AsyncMock(side_effect=RuntimeError("notify failed"))
    client.stop_notify = AsyncMock()
    client.disconnect = AsyncMock()
    ble_module.establish_connection = AsyncMock(return_value=client)
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        try:
            asyncio.run(coordinator._shunt_notification_loop())
        except asyncio.CancelledError:
            pass
    finally:
        ble_module.asyncio.sleep = original_sleep

    assert coordinator.last_update_success is False
    coordinator.device.update_availability.assert_called_with(
        False, client.start_notify.side_effect
    )
    assert listener.call_count == 1
    assert client.disconnect.await_count == 1


def test_sustained_shunt_bypasses_unavailable_retry_cooldown():
    """A sustained shunt should reconnect using its own backoff."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
        unavailable_retry_interval=2,
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    coordinator._update_device_from_service_info(service_info)
    coordinator.device.should_retry_connection = False
    ble_module.establish_connection = AsyncMock()
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        asyncio.run(coordinator._shunt_notification_loop())
    finally:
        ble_module.asyncio.sleep = original_sleep

    ble_module.establish_connection.assert_awaited_once()


def test_sustained_shunt_listener_waits_for_started_scanner_and_fresh_advertisement():
    """Ensure the first sustained shunt connect waits for startup readiness."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = "starting"
    started_callbacks = []

    def _listen_once(_event, callback):
        started_callbacks.append(callback)

        def _unsub() -> None:
            return None

        return _unsub

    hass.bus.async_listen_once = _listen_once
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    stale_service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    stale_service_info.time = 90.0
    fresh_service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    fresh_service_info.time = 105.0
    ble_module.bluetooth.async_last_service_info.return_value = stale_service_info
    ble_module.bluetooth.async_scanner_count.return_value = 0

    async def _run_wait() -> None:
        with patch.object(ble_module.time, "monotonic", return_value=100.0):
            wait_task = asyncio.create_task(
                coordinator._async_wait_for_shunt_startup_ready()
            )
            await asyncio.sleep(0)
            assert not wait_task.done()

            hass.state = ble_module.CoreState.running
            started_callbacks[0](None)
            await asyncio.sleep(0)
            assert not wait_task.done()

            ble_module.bluetooth.async_scanner_count.return_value = 1
            bluetooth_callback = ble_module.bluetooth.async_register_callback.call_args[
                0
            ][1]
            bluetooth_callback(
                fresh_service_info,
                ble_module.BluetoothChange.ADVERTISEMENT,
            )
            await wait_task

    asyncio.run(_run_wait())

    assert coordinator._shunt_startup_gate_complete is True


def test_sustained_shunt_listener_closes_stale_connection_before_reconnect():
    """Ensure sustained reconnect closes stale address-level connections."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    refreshed_device = MagicMock()
    refreshed_device.address = service_info.address
    refreshed_device.name = service_info.name
    ble_module.bluetooth.async_ble_device_from_address.return_value = refreshed_device
    client = MagicMock()
    client.is_connected = False
    client.start_notify = AsyncMock()
    client.disconnect = AsyncMock()
    call_order: list[str] = []

    async def _close_stale(_address: str) -> None:
        call_order.append("close_stale")

    async def _establish_connection(*_args, **_kwargs):
        call_order.append("establish_connection")
        assert _args[1] is refreshed_device
        return client

    ble_module.close_stale_connections_by_address = AsyncMock(side_effect=_close_stale)
    ble_module.establish_connection = AsyncMock(side_effect=_establish_connection)
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        try:
            asyncio.run(coordinator._shunt_notification_loop())
        except asyncio.CancelledError:
            pass
    finally:
        ble_module.asyncio.sleep = original_sleep

    assert call_order[:2] == ["close_stale", "establish_connection"]
    ble_module.close_stale_connections_by_address.assert_awaited_once_with(
        "AA:BB:CC:DD:EE:FF"
    )
    ble_module.bluetooth.async_ble_device_from_address.assert_called_once_with(
        hass, "AA:BB:CC:DD:EE:FF", connectable=True
    )
    assert coordinator.device.ble_device is refreshed_device


def test_sustained_shunt_listener_waits_for_connectable_device_after_cleanup():
    """Ensure reconnect waits until HA has a connectable BLE handle."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    hass.state = ble_module.CoreState.running
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="sustained",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )
    ble_module.bluetooth.async_last_service_info.return_value = service_info
    ble_module.bluetooth.async_ble_device_from_address.return_value = None
    ble_module.close_stale_connections_by_address = AsyncMock()
    ble_module.establish_connection = AsyncMock()
    original_sleep = ble_module.asyncio.sleep
    ble_module.asyncio.sleep = AsyncMock(side_effect=asyncio.CancelledError())

    try:
        try:
            asyncio.run(coordinator._shunt_notification_loop())
        except asyncio.CancelledError:
            pass
    finally:
        ble_module.asyncio.sleep = original_sleep

    ble_module.close_stale_connections_by_address.assert_awaited_once_with(
        "AA:BB:CC:DD:EE:FF"
    )
    ble_module.establish_connection.assert_not_awaited()


def test_shunt_poll_keeps_last_good_data_when_library_read_fails():
    """Ensure HA preserves the last good shunt snapshot on library read failure."""
    ble_module = _load_ble_module()
    hass = MagicMock()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=hass,
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="shunt300",
        shunt_connection_mode="intermittent",
        max_failures=1,
    )
    cached_data = {"shunt_voltage": 13.2, "reading_verified": True}
    failed_read_data = {"shunt_voltage": 15.7, "reading_verified": False}
    coordinator.data = dict(cached_data)

    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF",
        name="RTMShunt300A1B2",
        rssi=-60,
    )

    coordinator._ble_client.read_device = AsyncMock(
        return_value=MagicMock(
            success=False,
            parsed_data=failed_read_data,
            error=RuntimeError("history-only payload"),
        )
    )

    result = asyncio.run(coordinator._async_poll_device(service_info))

    assert result == cached_data
    assert coordinator.data == cached_data
    assert coordinator.last_update_success is False
    coordinator.device.update_availability.assert_called_once()
    call_args = coordinator.device.update_availability.call_args[0]
    assert call_args[0] is False
    assert "history-only payload" in str(call_args[1])


def test_model_mismatch_warns_once_for_dcc_model_on_controller_entry():
    """A DCC model on a controller entry should log a single warning."""
    ble_module = _load_ble_module()
    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=logger,
        address="CC:45:A5:8A:8F:D4",
        scan_interval=30,
        device_type="controller",
    )

    coordinator.data = {"model": "RBC50D1S-G6", "battery_voltage": 13.3}
    logger.warning.reset_mock()

    coordinator._warn_if_model_mismatch()
    coordinator._warn_if_model_mismatch()

    logger.warning.assert_called_once()
    warning_args = logger.warning.call_args[0]
    assert "RBC50D1S-G6" in warning_args
    assert "dcc" in warning_args


def test_model_mismatch_silent_when_type_matches_or_model_unknown():
    """Matching or unrecognized models should not produce warnings."""
    ble_module = _load_ble_module()

    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=logger,
        address="CC:45:A5:8A:8F:D4",
        scan_interval=30,
        device_type="dcc",
    )
    coordinator.data = {"model": "RBC50D1S-G6"}
    logger.warning.reset_mock()
    coordinator._warn_if_model_mismatch()
    logger.warning.assert_not_called()

    logger = MagicMock()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=logger,
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    coordinator.data = {"model": "RNG-CTRL-RVR40"}
    logger.warning.reset_mock()
    coordinator._warn_if_model_mismatch()
    logger.warning.assert_not_called()


def test_riv_control_state_readback_decodes_confirmed_blocks() -> None:
    """Readback should expose the captured RIV settings with correct scaling."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="CC:45:A5:8A:7B:70",
        scan_interval=30,
        device_type="inverter",
    )

    device = MagicMock()
    device.address = "CC:45:A5:8A:7B:70"
    device.name = "BT-TH-A58A7B70"
    device.device_type = "inverter"
    device.parsed_data = {"model": "RIV1230PCH-23S"}
    coordinator.device = device
    coordinator.data = dict(device.parsed_data)

    class Session:
        def __init__(self) -> None:
            self.lock = asyncio.Lock()
            self.client = MagicMock()
            self.client.read_gatt_char = AsyncMock(return_value=b"\x00")
            self.desynchronized = False

    session = Session()

    def response(values: list[int]) -> bytes:
        payload = bytearray([0x20, 0x03, len(values) * 2])
        for value in values:
            payload.extend(value.to_bytes(2, "big"))
        payload.extend(b"\x00\x00")
        return bytes(payload)

    responses = {
        0x1005: response([1, 2]),
        0x1146: response([800, 0, 14, 148, 138, 142, 132, 126, 120, 111]),
        0x1159: response([1]),
        0x1164: response([158, 148, 126, 2300, 0, 1]),
    }

    fake_client = MagicMock()
    fake_client.transport_mode = "per_operation"
    fake_client._prepare_session = AsyncMock(return_value=session)
    fake_client._ensure_session_ready = AsyncMock()
    fake_client._read_modbus_register = AsyncMock(
        side_effect=lambda _session, **kwargs: responses[kwargs["register"]]
    )
    fake_client._close_session = AsyncMock()
    coordinator._ble_client = fake_client

    updates = asyncio.run(coordinator.async_read_riv_control_state())

    assert updates == {
        "inverter_beep": 1,
        "inverter_output": 2,
        "inverter_charge_current": 80.0,
        "inverter_equalization_voltage": pytest.approx(14.8),
        "inverter_boost_voltage": pytest.approx(13.8),
        "inverter_float_voltage": pytest.approx(14.2),
        "inverter_low_voltage_warn": pytest.approx(12.0),
        "inverter_overdischarge_shutdown": pytest.approx(11.1),
        "inverter_output_priority": 1,
        "inverter_over_voltage": pytest.approx(15.8),
        "inverter_overvoltage_recovery": pytest.approx(14.8),
        "inverter_undervoltage_recovery": pytest.approx(12.6),
        "inverter_lithium_activation": 1,
    }
    assert coordinator.data["inverter_output_priority"] == 1
    assert device.parsed_data["inverter_output"] == 2
    fake_client._close_session.assert_awaited_once()


ADDRESS = "14:9C:EF:03:68:81"


def _battery_coordinator(ble_module, device_name: str | None = None):
    """Return a battery coordinator for name-resolution tests."""
    return ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address=ADDRESS,
        scan_interval=30,
        device_type="battery",
        device_name=device_name,
    )


def _service_info(ble_module, name, *, local_name=None, os_name=None):
    """Build service info with explicit advertisement and BlueZ names."""
    service_info = ble_module.BluetoothServiceInfoBleak(
        address=ADDRESS, name=name, rssi=-60
    )
    service_info.advertisement.local_name = local_name
    service_info.advertisement.manufacturer_data = {}
    service_info.device.name = os_name
    return service_info


def test_passive_scan_address_does_not_overwrite_real_name() -> None:
    """An address-only advertisement keeps the last real local name."""
    ble_module = _load_ble_module()
    coordinator = _battery_coordinator(ble_module)

    coordinator._update_device_from_service_info(
        _service_info(ble_module, "RNGPRO123456", local_name="RNGPRO123456")
    )
    device = coordinator._update_device_from_service_info(
        _service_info(ble_module, ADDRESS)
    )

    assert device.name == "RNGPRO123456"
    assert device.advertised_name == "RNGPRO123456"


def test_passive_scan_falls_back_to_bluez_name() -> None:
    """BlueZ's cached name is used when no advertisement carries a name."""
    ble_module = _load_ble_module()
    coordinator = _battery_coordinator(ble_module, device_name="RNGPRO000000")

    device = coordinator._update_device_from_service_info(
        _service_info(ble_module, ADDRESS, os_name="RNGPRO123456")
    )

    assert device.name == "RNGPRO123456"
    assert device.advertised_name == "RNGPRO123456"


def test_passive_scan_falls_back_to_configured_name() -> None:
    """The config entry name is used when no other source has a real name."""
    ble_module = _load_ble_module()
    coordinator = _battery_coordinator(ble_module, device_name="RNGPRO123456")

    device = coordinator._update_device_from_service_info(
        _service_info(ble_module, ADDRESS, os_name=ADDRESS)
    )

    assert device.name == "RNGPRO123456"
    assert device.advertised_name == "RNGPRO123456"


def test_configured_address_name_is_ignored() -> None:
    """A config entry saved with an address placeholder is not a fallback."""
    ble_module = _load_ble_module()
    coordinator = _battery_coordinator(ble_module, device_name=ADDRESS)

    assert coordinator.configured_name is None


def test_hardware_name_is_not_replaced_by_advertisement() -> None:
    """A name the device reported from its registers stays authoritative."""
    ble_module = _load_ble_module()
    coordinator = _battery_coordinator(ble_module)
    device = coordinator._update_device_from_service_info(
        _service_info(ble_module, "RNGPRO123456", local_name="RNGPRO123456")
    )
    device.parsed_data = {"device_name": "House Battery"}
    device.name = "House Battery"

    coordinator._update_device_from_service_info(
        _service_info(ble_module, "RNGPRO123456", local_name="RNGPRO123456")
    )

    assert device.name == "House Battery"
    assert device.advertised_name == "RNGPRO123456"


def test_static_device_info_carries_across_partial_poll() -> None:
    """Model and device ID survive a poll that skipped the info registers."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    coordinator.data = {"model": "RNG-CTRL-RVR40", "device_id": 1, "pv_power": 10}

    merged = coordinator._merge_static_device_info({"pv_power": 20})

    assert merged == {"model": "RNG-CTRL-RVR40", "device_id": 1, "pv_power": 20}


def test_static_device_info_does_not_carry_measurements() -> None:
    """A measurement missing from a poll stays missing."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    coordinator.data = {"model": "OLD", "battery_voltage": 12.8}

    merged = coordinator._merge_static_device_info({"model": "NEW"})

    assert merged == {"model": "NEW"}


def test_partial_poll_keeps_model_on_device_and_coordinator() -> None:
    """A successful poll without info registers keeps the model everywhere."""
    ble_module = _load_ble_module()
    coordinator = ble_module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=30,
        device_type="controller",
    )
    service_info = ble_module.BluetoothServiceInfoBleak(
        address="AA:BB:CC:DD:EE:FF", name="BT-TH-123456", rssi=-60
    )
    coordinator._update_device_from_service_info(service_info)
    coordinator.data = {"model": "RNG-CTRL-RVR40", "device_id": 1}

    async def _read(device):
        device.parsed_data = {"pv_power": 25}
        return sys.modules["renogy_ble.ble"].RenogyBleReadResult(
            True, device.parsed_data, None
        )

    coordinator._ble_client.read_device = AsyncMock(side_effect=_read)

    asyncio.run(coordinator._read_device_data(service_info))

    assert coordinator.data["model"] == "RNG-CTRL-RVR40"
    assert coordinator.device.parsed_data["model"] == "RNG-CTRL-RVR40"
    assert coordinator.data["pv_power"] == 25


def test_inverter_energy_uses_only_fresh_input_fields() -> None:
    """Partial inverter reads must not integrate cached input measurements."""
    module = _load_ble_module()
    coordinator = module.RenogyActiveBluetoothCoordinator(
        hass=MagicMock(),
        logger=MagicMock(),
        address="AA:BB:CC:DD:EE:FF",
        scan_interval=60,
        device_type="inverter",
    )
    service_info = module.BluetoothServiceInfoBleak(
        address=coordinator.address, name="RNGRIU123", rssi=-60
    )
    device = coordinator._update_device_from_service_info(service_info)
    device.parsed_data = {"ac_input_voltage": 230, "ac_input_current": 4}
    coordinator.async_read_riv_control_state = AsyncMock()
    meter = MagicMock()
    coordinator.input_energy = meter
    observed = []

    async def read_partial(dev):
        # The dependency may report success for a non-input register.
        assert "ac_input_voltage" not in dev.parsed_data
        assert "ac_input_current" not in dev.parsed_data
        dev.parsed_data["battery_voltage"] = 12.8
        return MagicMock(success=True, error=None)

    def capture(data, _now):
        observed.append(dict(data))

    meter.record.side_effect = capture
    coordinator._ble_client.read_device = AsyncMock(side_effect=read_partial)
    assert asyncio.run(coordinator._read_device_data(None))
    assert observed == [{"battery_voltage": 12.8}]
    assert device.parsed_data["ac_input_voltage"] == 230
    assert device.parsed_data["ac_input_current"] == 4

    async def read_full(dev):
        dev.parsed_data.update(ac_input_voltage=240, ac_input_current=3)
        return MagicMock(success=True, error=None)

    coordinator._ble_client.read_device = AsyncMock(side_effect=read_full)
    assert asyncio.run(coordinator._read_device_data(None))
    assert observed[-1]["ac_input_voltage"] == 240
    assert observed[-1]["ac_input_current"] == 3

    coordinator._ble_client.read_device = AsyncMock(
        return_value=MagicMock(success=False, error=RuntimeError("no data"))
    )
    assert not asyncio.run(coordinator._read_device_data(None))
    meter.invalidate.assert_called_once()
    assert len(observed) == 2
