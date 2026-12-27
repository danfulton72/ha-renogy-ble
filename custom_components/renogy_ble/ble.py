"""BLE communication module for Renogy devices."""

from __future__ import annotations

import asyncio
import importlib
import logging
import time
import traceback
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from types import ModuleType
from typing import Any, cast

import bleak_retry_connector
from bleak import BleakClient, BleakError
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak_retry_connector import (
    close_stale_connections_by_address,
    establish_connection,
)
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothChange,
    BluetoothScanningMode,
    BluetoothServiceInfoBleak,
)
from homeassistant.components.bluetooth.active_update_coordinator import (
    ActiveBluetoothDataUpdateCoordinator,
)
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from renogy_ble import ble as renogy_ble_module
from renogy_ble.ble import (
    INVERTER_DEVICE_ID,
    RenogyBleClient,
    RenogyBLEDevice,
    clean_device_name,
)

from .const import (
    DEFAULT_DEVICE_TYPE,
    DEFAULT_MAX_FAILURES,
    DEFAULT_NON_SHUNT_CONNECTION_MODE,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_SHUNT_CONNECTION_MODE,
    DEFAULT_UNAVAILABLE_RETRY_INTERVAL,
    RIV_INVERTER_MODEL_PREFIX,
    STATIC_DEVICE_INFO_KEYS,
    DeviceType,
    InverterRegister,
    NonShuntConnectionMode,
    ShuntConnectionMode,
)
from .device_name import (
    detect_device_type_from_ble_name,
    detect_device_type_from_model,
    has_real_device_name,
)
from .energy import AC_INPUT_FIELDS, InverterEnergyMeter

# Check if write_register is available in the library.
try:
    renogy_ble_ble: ModuleType | None = importlib.import_module("renogy_ble.ble")
except ImportError:
    renogy_ble_ble = None

if renogy_ble_ble is not None:
    create_modbus_write_request = getattr(
        renogy_ble_ble, "create_modbus_write_request", None
    )
    HAS_WRITE_SUPPORT = create_modbus_write_request is not None
else:
    create_modbus_write_request = None
    HAS_WRITE_SUPPORT = False

try:
    renogy_ble_shunt: ModuleType | None = importlib.import_module("renogy_ble.shunt")
except ImportError:
    renogy_ble_shunt = None

if renogy_ble_shunt is not None:
    shunt_client_class = getattr(renogy_ble_shunt, "ShuntBleClient", None)
    # The decoder buffers notification fragments, so a 110-byte reading that
    # arrives as two 55-byte notifications is reassembled instead of dropped.
    shunt_decoder_class = getattr(renogy_ble_shunt, "ShuntNotificationDecoder", None)
    shunt_notify_char_uuid = getattr(
        renogy_ble_shunt,
        "SHUNT_NOTIFY_CHAR_UUID",
        "0000c411-0000-1000-8000-00805f9b34fb",
    )
else:
    shunt_client_class = None
    shunt_decoder_class = None
    shunt_notify_char_uuid = "0000c411-0000-1000-8000-00805f9b34fb"

LOAD_CONTROL_REGISTER = getattr(renogy_ble_module, "LOAD_CONTROL_REGISTER", 0x010A)
RIV_INVERTER_INIT_CHAR_UUID = getattr(
    renogy_ble_module,
    "INVERTER_INIT_CHAR_UUID",
    "0000ffd4-0000-1000-8000-00805f9b34fb",
)
RIV_INVERTER_INIT_DELAY = float(getattr(renogy_ble_module, "INVERTER_INIT_DELAY", 1.0))
RIV_INVERTER_INTER_COMMAND_DELAY = float(
    getattr(renogy_ble_module, "INVERTER_INTER_COMMAND_DELAY", 0.3)
)
RIV_INVERTER_COMMAND_TIMEOUT = float(
    getattr(renogy_ble_module, "INVERTER_COMMAND_TIMEOUT", 10.0)
)

# Confirmed RIV1230PCH-23S settings read back from the same Modbus register
# blocks observed in the Renogy app HCI capture. Each field tuple is
# (coordinator key, word offset, scale). Unmapped words are intentionally ignored.
RIV_CONTROL_READ_SPECS: tuple[
    tuple[int, int, tuple[tuple[str, int, float], ...]], ...
] = (
    (
        InverterRegister.BEEP,
        2,
        (("inverter_beep", 0, 1.0), ("inverter_output", 1, 1.0)),
    ),
    (
        InverterRegister.CHARGE_CURRENT,
        10,
        (
            ("inverter_charge_current", 0, 0.1),
            ("inverter_equalization_voltage", 3, 0.1),
            ("inverter_boost_voltage", 4, 0.1),
            ("inverter_float_voltage", 5, 0.1),
            ("inverter_low_voltage_warn", 8, 0.1),
            ("inverter_overdischarge_shutdown", 9, 0.1),
        ),
    ),
    (
        InverterRegister.OUTPUT_PRIORITY,
        1,
        (("inverter_output_priority", 0, 1.0),),
    ),
    (
        InverterRegister.BATTERY_OVER_VOLTAGE,
        6,
        (
            ("inverter_over_voltage", 0, 0.1),
            ("inverter_overvoltage_recovery", 1, 0.1),
            ("inverter_undervoltage_recovery", 2, 0.1),
            ("inverter_lithium_activation", 5, 1.0),
        ),
    ),
)

SHUNT_RECONNECT_DELAY_SECONDS = 10
# Cap on the exponential backoff applied after repeated shunt reconnect failures.
SHUNT_RECONNECT_MAX_DELAY_SECONDS = 300
# Tear down and reconnect a sustained shunt listener that holds an open link but
# stops delivering payloads. Without this the loop can idle forever on a peer
# that has silently stopped notifying.
SHUNT_DATA_TIMEOUT_SECONDS = 180
SHUNT_FORCE_UPDATE_INTERVAL_SECONDS = 300
# Reject implausible Smart Shunt SOC jumps while continuing to publish the
# rest of a valid payload. This is an absolute percentage-point delta.
SHUNT_SOC_MAX_JUMP_PERCENTAGE_POINTS = 20.0
# Bounds for the data-read share of the per-poll BLE timeout, derived from the
# configured scan interval.
POLL_TIMEOUT_FLOOR_SECONDS = 30.0
POLL_TIMEOUT_CEILING_SECONDS = 120.0
# The renogy-ble clients connect through bleak_retry_connector with up to three
# attempts, each bounded by its BLEAK_TIMEOUT, plus short waits between them.
# The poll budget reserves that time on top of the read budget; otherwise a
# slow first attempt leaves the retries no time and they are cancelled.
POLL_CONNECT_ATTEMPTS = 3
POLL_CONNECT_MARGIN_SECONDS = 10.0
POLL_CONNECT_BUDGET_SECONDS = (
    POLL_CONNECT_ATTEMPTS * float(getattr(bleak_retry_connector, "BLEAK_TIMEOUT", 20.0))
    + POLL_CONNECT_MARGIN_SECONDS
)
# The interval timer and poll timestamp can differ by a small amount of scheduler
# jitter. Allow only a fixed one-second early window rather than a percentage of
# the configured interval, which could otherwise become a full minute at long
# scan intervals.
POLL_INTERVAL_JITTER_SECONDS = 1.0
# Once a device has crossed its failure threshold, cached service info older than
# this is not proof that it is reachable. Wait for a recent advertisement before
# trying the stale BLEDevice again.
RECONNECT_SERVICE_INFO_MAX_AGE_SECONDS = 60.0
SHUNT_DISCONNECT_TIMEOUT_SECONDS = 5.0
SHUNT_STARTUP_READY_TIMEOUT_SECONDS = 30.0


class RenogyActiveBluetoothCoordinator(
    ActiveBluetoothDataUpdateCoordinator[dict[str, Any]]
):
    """Class to manage fetching Renogy BLE data via active connections."""

    def __init__(
        self,
        hass: HomeAssistant,
        logger: logging.Logger,
        *,
        address: str,
        scan_interval: int = DEFAULT_SCAN_INTERVAL,
        device_type: str = DEFAULT_DEVICE_TYPE,
        shunt_connection_mode: str = DEFAULT_SHUNT_CONNECTION_MODE,
        non_shunt_connection_mode: str = DEFAULT_NON_SHUNT_CONNECTION_MODE,
        max_failures: int = DEFAULT_MAX_FAILURES,
        unavailable_retry_interval: int = DEFAULT_UNAVAILABLE_RETRY_INTERVAL,
        device_name: str | None = None,
        device_data_callback: Callable[[RenogyBLEDevice], Awaitable[None]]
        | None = None,
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass=hass,
            logger=logger,
            address=address,
            needs_poll_method=self._needs_poll,
            poll_method=self._async_poll_device,
            mode=BluetoothScanningMode.ACTIVE,
            connectable=True,
        )
        self.device: RenogyBLEDevice | None = None
        self._last_advertised_name: str | None = None
        # The name resolved when the device was added, kept across restarts by
        # the config entry. Advertisements are an unreliable source for it: the
        # local name rides in the scan response only, so it is absent under
        # passive scanning and intermittent under active scanning.
        self.configured_name = (
            device_name if has_real_device_name(device_name, address) else None
        )
        self.scan_interval = scan_interval
        self.shunt_connection_mode = shunt_connection_mode
        self.non_shunt_connection_mode = non_shunt_connection_mode
        self.max_failures = max_failures
        self.unavailable_retry_interval = unavailable_retry_interval
        self.device_type = device_type
        self.last_poll_time: datetime | None = None
        self.device_data_callback = device_data_callback
        self.input_energy: InverterEnergyMeter | None = None
        self.logger.debug(
            "Initialized coordinator for %s as %s with %ss interval "
            "(%s shunt mode, %s non-shunt mode)",
            address,
            device_type,
            scan_interval,
            shunt_connection_mode,
            non_shunt_connection_mode,
        )

        self._ble_client = self._build_ble_client_for_type(device_type)
        self._shunt_listener_task: asyncio.Task[Any] | None = None
        self._active_shunt_client: Any | None = None
        self._shunt_startup_gate_complete = False
        self._last_sustained_shunt_push = 0.0
        self._last_sustained_shunt_data: dict[str, Any] = {}
        # One decoder per device keeps fragment buffering and energy totals
        # scoped to this shunt. Energy totals survive reconnects.
        self._shunt_decoder: Any | None = (
            shunt_decoder_class() if shunt_decoder_class is not None else None
        )

        # Add required properties for Home Assistant CoordinatorEntity compatibility
        self.last_update_success = True
        self._update_listeners: list[Callable[[], None]] = []
        self.update_interval = timedelta(seconds=scan_interval)
        self._unsub_refresh = None
        self._request_refresh_task = None

        # Add connection lock to prevent multiple concurrent connections
        self._connection_lock = asyncio.Lock()
        self._connection_in_progress = False

        # Shared poll bookkeeping. Both the advertisement-driven path and the
        # timer path consult this so they cannot double-poll each other.
        self._last_poll_monotonic: float | None = None

        # Sustained shunt listener state: reconnect backoff and data watchdog.
        self._shunt_reconnect_delay = float(SHUNT_RECONNECT_DELAY_SECONDS)
        self._last_shunt_payload_monotonic: float | None = None
        # Manual refreshes notify listeners themselves; direct Bluetooth polls do not.
        self._manual_refresh_in_progress = False

        # Warn only once when the reported model contradicts the configured type
        self._model_mismatch_warned = False

    def _build_ble_client_for_type(self, device_type: str) -> RenogyBleClient:
        """Build a BLE client suitable for the configured device type."""
        scanner = bluetooth.async_get_scanner(self.hass)
        if (
            self._uses_intermittent_shunt_reads(device_type)
            and shunt_client_class is not None
        ):
            return cast(RenogyBleClient, shunt_client_class())

        if self._uses_intermittent_shunt_reads(device_type):
            self.logger.warning(
                "ShuntBleClient not available in installed renogy-ble; "
                "falling back to RenogyBleClient for %s",
                self.address,
            )
        return self._build_generic_ble_client(scanner)

    def _build_generic_ble_client(self, scanner: Any) -> RenogyBleClient:
        """Build the generic library client for the active device mode."""
        client_kwargs: dict[str, Any] = {"scanner": scanner}
        if self.device_type == DeviceType.INVERTER.value:
            client_kwargs["device_id"] = INVERTER_DEVICE_ID
        if self._uses_persistent_non_shunt_session():
            client_kwargs["transport_mode"] = (
                NonShuntConnectionMode.PERSISTENT_SESSION.value
            )

        return RenogyBleClient(**client_kwargs)

    def _client_transport_mode(self) -> str:
        """Return the active transport mode reported by the current BLE client."""
        return getattr(
            self._ble_client,
            "transport_mode",
            getattr(
                self._ble_client,
                "_transport_mode",
                NonShuntConnectionMode.INTERMITTENT.value,
            ),
        )

    def _uses_sustained_shunt_listener(self, device_type: str | None = None) -> bool:
        """Return whether this coordinator should keep a sustained shunt listener."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type == DeviceType.SHUNT300.value
            and self.shunt_connection_mode == ShuntConnectionMode.SUSTAINED.value
        )

    def _uses_intermittent_shunt_reads(self, device_type: str | None = None) -> bool:
        """Return whether this coordinator should use intermittent shunt reads."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type == DeviceType.SHUNT300.value
            and self.shunt_connection_mode == ShuntConnectionMode.INTERMITTENT.value
        )

    def _uses_persistent_non_shunt_session(
        self, device_type: str | None = None
    ) -> bool:
        """Return whether persistent mode is enabled for a non-shunt device."""
        resolved_type = device_type or self.device_type
        return (
            resolved_type != DeviceType.SHUNT300.value
            and self.non_shunt_connection_mode
            == NonShuntConnectionMode.PERSISTENT_SESSION.value
        )

    @property
    def device_type(self) -> str:
        """Get the device type from configuration."""
        return self._device_type

    @device_type.setter
    def device_type(self, value: str) -> None:
        """Set the device type."""
        self._device_type = value

    async def async_request_refresh(self) -> None:
        """Request a refresh."""
        self.logger.debug("Manual refresh requested for device %s", self.address)

        if self._uses_sustained_shunt_listener():
            self.logger.debug(
                "Skipping refresh for sustained shunt %s; listener owns updates",
                self.address,
            )
            return

        # If a connection is already in progress, don't start another one
        if self._connection_busy():
            self.logger.debug(
                "Connection already in progress, skipping refresh request"
            )
            return

        service_info = self._service_info_for_operation()
        if (
            service_info is None
            and not self._can_use_cached_device_without_service_info()
        ):
            error = RuntimeError(f"No service info available for device {self.address}")
            self.logger.error(
                "No service info available for device %s. Ensure device is within "
                "range and powered on.",
                self.address,
            )
            self._record_poll_availability(False, error)
            self.async_update_listeners()
            return
        if service_info is None:
            self.logger.debug(
                "No service info available for %s; using cached device context for "
                "persistent session refresh",
                self.address,
            )

        try:
            self._manual_refresh_in_progress = True
            await self._async_poll_device(service_info)
        except Exception as err:
            error_traceback = traceback.format_exc()
            self.logger.debug(
                "Error refreshing device %s: %s\n%s",
                self.address,
                str(err),
                error_traceback,
            )
            self._record_poll_availability(False, err)
        finally:
            self._manual_refresh_in_progress = False

        self.async_update_listeners()

    def async_add_listener(
        self, update_callback: Callable[[], None], context: Any = None
    ) -> Callable[[], None]:
        """Listen for data updates."""
        if update_callback not in self._update_listeners:
            self._update_listeners.append(update_callback)

        def remove_listener() -> None:
            """Remove update callback."""
            if update_callback in self._update_listeners:
                self._update_listeners.remove(update_callback)

        return remove_listener

    def async_update_listeners(self) -> None:
        """Update all registered listeners."""
        for update_callback in self._update_listeners:
            update_callback()

    def _record_poll_availability(
        self, success: bool, error: Exception | None = None
    ) -> None:
        """Apply one poll result while honoring the device failure threshold."""
        if not success and self.input_energy is not None:
            self.input_energy.invalidate()
        if self.device is None:
            self.last_update_success = success
            return

        self.device.update_availability(success, error)
        # Keep coordinator success tied to the most recent operation. Entity
        # availability is resolved separately from the device's failure grace.
        self.last_update_success = success

    def _seconds_since_last_poll(self) -> float | None:
        """Return seconds since the last poll attempt, or None if never polled."""
        if self._last_poll_monotonic is None:
            return None
        return time.monotonic() - self._last_poll_monotonic

    def _mark_poll_started(self) -> None:
        """Record a poll attempt so both poll drivers share one interval.

        The Bluetooth-driven path and the interval timer both reach
        ``_read_device_data``. Stamping here is what keeps them from stacking
        polls on top of each other.
        """
        self._last_poll_monotonic = time.monotonic()

    def _connection_busy(self) -> bool:
        """Return whether a BLE operation is reserved or currently holding the lock."""
        return self._connection_in_progress or self._connection_lock.locked()

    def _try_reserve_connection(self) -> bool:
        """Synchronously reserve the next BLE operation if the connection is idle.

        Callers run on the Home Assistant event loop, so setting the reservation
        flag before the next await closes the check-then-acquire race that would
        otherwise let two operations both queue on ``_connection_lock``.
        """
        if self._connection_busy():
            return False
        self._connection_in_progress = True
        return True

    def _release_connection_reservation(self) -> None:
        """Release a connection reservation after an operation finishes."""
        self._connection_in_progress = False

    def _poll_timeout(self) -> float:
        """Return the wall-clock budget for one complete BLE poll.

        The budget covers connection setup, telemetry, and any RIV settings
        readback. Without a single outer bound, each phase can consume a full
        timeout and keep ``_connection_lock`` occupied for several intervals.
        Connection setup gets its own fixed share so the library's connection
        retries can finish before the read budget is counted.
        """
        read_budget = min(
            max(float(self.scan_interval), POLL_TIMEOUT_FLOOR_SECONDS),
            POLL_TIMEOUT_CEILING_SECONDS,
        )
        return POLL_CONNECT_BUDGET_SECONDS + read_budget

    async def _async_reset_client_session(self) -> None:
        """Drop any pooled BLE session so the next attempt reconnects cleanly."""
        close_client = getattr(self._ble_client, "close", None)
        if not callable(close_client):
            return
        try:
            async with asyncio.timeout(SHUNT_DISCONNECT_TIMEOUT_SECONDS):
                await close_client()
        except Exception:  # noqa: BLE001
            self.logger.debug(
                "Unable to reset BLE session for %s",
                self.address,
                exc_info=True,
            )

    def _should_attempt_connection(self) -> bool:
        """Return whether the device's reconnect cooldown allows an attempt.

        ``RenogyBLEDevice.should_retry_connection`` restarts the cooldown clock
        as a side effect of being read, so it must be consulted exactly once per
        decision. Route every check through here rather than reading the
        property directly.
        """
        if self.device is None:
            return True
        return bool(self.device.should_retry_connection)

    def _schedule_refresh(self) -> None:
        """Schedule a refresh with the update interval."""
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        # Schedule the next refresh based on our scan interval
        self._unsub_refresh = async_track_time_interval(
            self.hass, self._handle_refresh_interval, self.update_interval
        )
        self.logger.debug("Scheduled next refresh in %s seconds", self.scan_interval)

    async def _handle_refresh_interval(self, _now=None):
        """Handle a refresh interval occurring.

        The timer is a safety net for when advertisements stop arriving. When
        the Bluetooth-driven path is keeping up, defer to it instead of adding a
        second connection attempt per interval.
        """
        time_since_poll = self._seconds_since_last_poll()
        poll_due_after = max(
            float(self.scan_interval) - POLL_INTERVAL_JITTER_SECONDS,
            0.0,
        )
        if time_since_poll is not None and time_since_poll < poll_due_after:
            self.logger.debug(
                "Skipping interval refresh for %s; polled %.1fs ago",
                self.address,
                time_since_poll,
            )
            return

        self.logger.debug("Regular interval refresh for %s", self.address)
        await self.async_request_refresh()

    def async_start(self) -> Callable[[], None]:
        """Start polling."""
        self.logger.debug("Starting polling for device %s", self.address)

        def _unsub() -> None:
            """Unsubscribe from updates."""
            if self._unsub_refresh:
                self._unsub_refresh()
                self._unsub_refresh = None

        _unsub()  # Cancel any previous subscriptions

        if self._uses_sustained_shunt_listener():
            create_task = getattr(self.hass, "async_create_background_task", None)
            if callable(create_task):
                self._shunt_listener_task = create_task(
                    self._shunt_notification_loop(),
                    name=f"renogy_shunt_{self.address}",
                )
            else:
                self._shunt_listener_task = self.hass.async_create_task(
                    self._shunt_notification_loop()
                )
            return _unsub

        # We use the active update coordinator's start method
        # which already handles the bluetooth subscriptions
        result = super().async_start()

        # Schedule regular refreshes at our configured interval
        self._schedule_refresh()

        # Perform an initial refresh to get data as soon as possible
        self.hass.async_create_task(self.async_request_refresh())

        return result

    def _async_cancel_bluetooth_subscription(self) -> None:
        """Cancel the bluetooth subscription."""
        if hasattr(self, "_unsubscribe_bluetooth") and self._unsubscribe_bluetooth:
            self._unsubscribe_bluetooth()
            self._unsubscribe_bluetooth = None

    def _service_info_for_operation(self) -> BluetoothServiceInfoBleak | None:
        """Return usable Home Assistant Bluetooth service info, if available."""
        service_info = bluetooth.async_last_service_info(self.hass, self.address)
        if service_info is None:
            return None

        if (
            self.device is not None
            and not self.device.is_available
            and not self._is_fresh_reconnect_service_info(service_info)
        ):
            self.logger.debug(
                "Ignoring stale Bluetooth service info for unavailable device %s",
                self.address,
            )
            return None

        return service_info

    def _is_fresh_reconnect_service_info(
        self, service_info: BluetoothServiceInfoBleak
    ) -> bool:
        """Return whether service info is recent enough for an unavailable reconnect."""
        seen_time = getattr(service_info, "time", None)
        if seen_time is None:
            return True

        try:
            age = max(0.0, time.monotonic() - float(seen_time))
        except TypeError, ValueError:
            return True
        return age <= RECONNECT_SERVICE_INFO_MAX_AGE_SECONDS

    def _can_use_cached_device_without_service_info(self) -> bool:
        """Return whether operations can fall back to the cached BLE device.

        The fallback is bounded by the device's failure grace. Once the device
        has been marked unavailable, the cached ``BLEDevice`` is assumed stale
        (a rebooted proxy leaves one bound to a scanner that no longer exists),
        so a fresh advertisement is required before trying again.
        """
        if self.device is None:
            return False
        if (
            self._client_transport_mode()
            != NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            return False
        return bool(self.device.is_available)

    async def async_setup_input_energy(self, entry_id: str) -> None:
        """Restore the inverter's energy meter before starting scheduled polls."""
        self.input_energy = await InverterEnergyMeter.async_setup(
            self.hass, entry_id, self.scan_interval, self.async_update_listeners
        )

    def async_stop(self) -> None:
        """Stop polling."""
        if self._unsub_refresh:
            self._unsub_refresh()
            self._unsub_refresh = None

        if self._shunt_listener_task is not None:
            # Keep the task reference until async_shutdown() has awaited
            # cancellation cleanup so a replacement entry cannot race it.
            self._shunt_listener_task.cancel()

        self._async_cancel_bluetooth_subscription()

        # Clean up any other resources that might need to be released
        self._update_listeners = []

    async def async_shutdown(self) -> None:
        """Stop polling and fully release BLE sessions before reload."""
        self.async_stop()

        if self.input_energy is not None:
            meter, self.input_energy = self.input_energy, None
            await meter.async_close()

        shunt_task = self._shunt_listener_task
        if shunt_task is not None:
            try:
                await asyncio.wait_for(
                    shunt_task, timeout=SHUNT_DISCONNECT_TIMEOUT_SECONDS
                )
            except asyncio.CancelledError:
                # Expected after async_stop() cancels the sustained listener.
                pass
            except TimeoutError:
                self.logger.debug(
                    "Timed out waiting for Smart Shunt listener cleanup for %s",
                    self.address,
                )
            finally:
                if self._shunt_listener_task is shunt_task:
                    self._shunt_listener_task = None

        active_shunt_client = self._active_shunt_client
        if active_shunt_client is not None:
            await self._async_disconnect_shunt_client(active_shunt_client)
            if self._active_shunt_client is active_shunt_client:
                self._active_shunt_client = None

        # A cancelled/in-flight BlueZ connection can outlive the BleakClient
        # object that created it and keep HA's adapter connection slot occupied.
        try:
            await close_stale_connections_by_address(self.address)
        except Exception:  # noqa: BLE001
            self.logger.debug(
                "Unable to close stale Smart Shunt connection for %s during shutdown",
                self.address,
                exc_info=True,
            )

        close_client = getattr(self._ble_client, "close", None)
        if callable(close_client):
            await close_client()

    def _resolve_name(self, service_info: BluetoothServiceInfoBleak) -> str | None:
        """Return the best available device name for this advertisement.

        Sources are tried in order: the last real local name seen in an
        advertisement, Home Assistant's service-info name, BlueZ's cached name
        on the BLEDevice, and finally the name saved in the config entry. Each
        candidate is rejected when it is only the device address.
        """
        local_name = getattr(service_info.advertisement, "local_name", None)
        if has_real_device_name(local_name, service_info.address):
            self._last_advertised_name = clean_device_name(local_name)
        for candidate in (
            self._last_advertised_name,
            service_info.name,
            getattr(service_info.device, "name", None),
            self.configured_name,
        ):
            if has_real_device_name(candidate, service_info.address):
                return clean_device_name(candidate)
        return None

    def _update_device_from_service_info(
        self, service_info: BluetoothServiceInfoBleak
    ) -> RenogyBLEDevice:
        """Ensure the device instance is updated from Bluetooth service info."""
        manufacturer_data = getattr(service_info.advertisement, "manufacturer_data", {})
        if not manufacturer_data and self.device is not None:
            # Some follow-up advertisements omit manufacturer data entirely.
            manufacturer_data = self.device.manufacturer_data
        resolved_name = self._resolve_name(service_info)
        detected_type = detect_device_type_from_ble_name(
            resolved_name,
            self.device_type,
            manufacturer_data=manufacturer_data,
            address=service_info.address,
        )
        if self.device_type != detected_type:
            self.logger.debug(
                "Detected %s device from BLE name: %s",
                detected_type,
                resolved_name,
            )
            self.device_type = detected_type

        if not self.device:
            self.logger.debug(
                "Creating new RenogyBLEDevice for %s as %s",
                service_info.address,
                detected_type,
            )
            self.device = RenogyBLEDevice(
                service_info.device,
                service_info.advertisement.rssi,
                device_type=detected_type,
                manufacturer_data=manufacturer_data,
                advertisement_name=resolved_name,
                max_failures=self.max_failures,
                unavailable_retry_interval=self.unavailable_retry_interval,
            )
            # The library names the device from BLEDevice.name, which can be
            # the address under passive scanning. Prefer the resolved name.
            if resolved_name:
                self.device.name = resolved_name
        else:
            old_name = self.device.name
            self.device.ble_device = service_info.device
            self.device.manufacturer_data = dict(manufacturer_data)
            # A name read from the device's own registers is authoritative, so
            # advertisements only rename devices that have not reported one.
            hardware_name = self.device.parsed_data.get("device_name")
            if resolved_name:
                # Battery protocol detection keys on the advertised name.
                self.device.advertised_name = resolved_name
                if (
                    not has_real_device_name(hardware_name, self.address)
                    and old_name != resolved_name
                ):
                    self.device.name = resolved_name
                    self.logger.debug(
                        "Updated device name from '%s' to '%s'",
                        old_name,
                        resolved_name,
                    )

            self.device.rssi = (
                service_info.advertisement.rssi
                if service_info.advertisement.rssi is not None
                else service_info.device.rssi
            )

            if self.device.device_type != self.device_type:
                self.logger.debug(
                    "Updating device type from '%s' to '%s'",
                    self.device.device_type,
                    self.device_type,
                )
                self.device.device_type = self.device_type

        if (
            self._uses_intermittent_shunt_reads(self.device.device_type)
            and shunt_client_class is not None
            and not isinstance(self._ble_client, shunt_client_class)
        ):
            self.logger.debug(
                "Switching BLE client to Smart Shunt handler for %s",
                service_info.address,
            )
            self._ble_client = cast(RenogyBleClient, shunt_client_class())
        elif self._uses_sustained_shunt_listener(self.device.device_type) and (
            shunt_client_class is None
            or isinstance(self._ble_client, shunt_client_class)
        ):
            self.logger.debug(
                "Switching BLE client to generic handler for sustained shunt %s",
                service_info.address,
            )
            self._ble_client = RenogyBleClient(
                scanner=bluetooth.async_get_scanner(self.hass)
            )
        elif (
            self.device.device_type != DeviceType.SHUNT300.value
            and self._uses_persistent_non_shunt_session(self.device.device_type)
            and self._client_transport_mode()
            != NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            self.logger.debug(
                "Switching BLE client to persistent non-shunt mode for %s",
                service_info.address,
            )
            self._ble_client = self._build_generic_ble_client(
                bluetooth.async_get_scanner(self.hass)
            )
        elif (
            self.device.device_type != DeviceType.SHUNT300.value
            and not self._uses_persistent_non_shunt_session(self.device.device_type)
            and self._client_transport_mode()
            == NonShuntConnectionMode.PERSISTENT_SESSION.value
        ):
            self.logger.debug(
                "Switching BLE client to intermittent non-shunt mode for %s",
                service_info.address,
            )
            self._ble_client = self._build_generic_ble_client(
                bluetooth.async_get_scanner(self.hass)
            )

        return self.device

    @callback
    def _needs_poll(
        self,
        service_info: BluetoothServiceInfoBleak,
        last_poll: float | None,
    ) -> bool:
        """Determine if device needs polling based on time since last poll."""
        if self._uses_sustained_shunt_listener():
            return False

        # Only poll if hass is running and device is connectable
        if self.hass.state != CoreState.running:
            return False

        # Check if we have a connectable device
        connectable_device = bluetooth.async_ble_device_from_address(
            self.hass, service_info.device.address, connectable=True
        )
        if not connectable_device:
            # A device that has dropped off advertises without being reachable,
            # so this fires on every advertisement. Keep it at debug.
            self.logger.debug(
                "No connectable device found for %s", service_info.address
            )
            return False

        # If a connection is already in progress, don't start another one
        if self._connection_busy():
            self.logger.debug("Connection already in progress, skipping poll")
            return False

        # Use our own bookkeeping rather than the `last_poll` argument. The base
        # coordinator only stamps its clock for polls it drives itself, and the
        # interval timer calls the poll method directly, so its value does not
        # account for every poll this coordinator performs.
        time_since_poll = self._seconds_since_last_poll()

        # If we've never polled, poll now.
        if time_since_poll is None:
            self.logger.debug("First poll for device %s", service_info.address)
            return True

        # Check if enough time has elapsed since the last poll
        should_poll = time_since_poll >= self.scan_interval

        if should_poll:
            self.logger.debug(
                "Time to poll device %s after %.1fs",
                service_info.address,
                time_since_poll,
            )

        return should_poll

    def _filter_shunt_soc_jump(self, parsed_data: dict[str, Any]) -> None:
        """Preserve the last accepted shunt SOC across implausible jumps."""
        if self.device_type != DeviceType.SHUNT300.value:
            return

        current_soc = parsed_data.get("shunt_soc")
        previous_soc = (
            self.data.get("shunt_soc") if isinstance(self.data, dict) else None
        )
        if current_soc is None or previous_soc is None:
            return

        try:
            current_value = float(current_soc)
            previous_value = float(previous_soc)
        except TypeError, ValueError:
            return

        delta = abs(current_value - previous_value)
        if delta <= SHUNT_SOC_MAX_JUMP_PERCENTAGE_POINTS:
            return

        self.logger.debug(
            "Ignoring Smart Shunt SOC jump for %s from %.1f%% to %.1f%% "
            "(%.1f percentage points)",
            self.address,
            previous_value,
            current_value,
            delta,
        )
        parsed_data["shunt_soc"] = previous_soc

    def _process_sustained_shunt_notification(self, data: bytes) -> bool:
        """Feed one notification fragment and publish any completed readings.

        Returns True when the fragment completed at least one valid reading.
        """
        if self._shunt_decoder is None:
            raise RuntimeError(
                "Installed renogy-ble does not provide ShuntNotificationDecoder"
            )

        readings = self._shunt_decoder.feed(data)
        for parsed_data in readings:
            self._publish_sustained_shunt_reading(parsed_data)
        return bool(readings)

    def _publish_sustained_shunt_reading(self, parsed_data: dict[str, Any]) -> None:
        """Publish one decoded sustained Smart Shunt reading."""
        now = time.monotonic()
        # Feeds the sustained-listener watchdog; a decoded payload is the only
        # proof the link is actually carrying data.
        self._last_shunt_payload_monotonic = now
        self._filter_shunt_soc_jump(parsed_data)

        changed = any(
            parsed_data.get(key) != self._last_sustained_shunt_data.get(key)
            for key in (
                "shunt_voltage",
                "shunt_current",
                "shunt_power",
                "shunt_soc",
                "energy_charged_total",
                "energy_discharged_total",
            )
        )
        stale = (
            now - self._last_sustained_shunt_push >= SHUNT_FORCE_UPDATE_INTERVAL_SECONDS
        )
        was_available = self.last_update_success
        self._record_poll_availability(True)
        # Keep the recovery path alive after a transient listener failure even
        # when the first restored payload matches the previous values.
        if not changed and not stale:
            if not was_available and self.last_update_success:
                self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
            return

        if self.device is not None:
            existing_data = (
                dict(self.device.parsed_data)
                if isinstance(self.device.parsed_data, dict)
                else {}
            )
            existing_data.update(parsed_data)
            self.device.parsed_data = existing_data

        current_data = dict(self.data) if isinstance(self.data, dict) else {}
        current_data.update(parsed_data)
        self.data = current_data
        self.last_update_success = True
        self._last_sustained_shunt_data = dict(parsed_data)
        self._last_sustained_shunt_push = now
        self.hass.loop.call_soon_threadsafe(self.async_update_listeners)

    async def _async_disconnect_shunt_client(self, client: Any) -> None:
        """Attempt to disconnect a shunt listener client without hanging."""
        disconnect = getattr(client, "disconnect", None)
        if not callable(disconnect):
            return

        try:
            await asyncio.wait_for(
                disconnect(), timeout=SHUNT_DISCONNECT_TIMEOUT_SECONDS
            )
        except Exception:
            pass

    def _schedule_shunt_disconnect(self, client: Any) -> None:
        """Schedule shunt disconnect cleanup without blocking task cancellation."""
        create_task = getattr(self.hass, "async_create_background_task", None)
        if callable(create_task):
            create_task(
                self._async_disconnect_shunt_client(client),
                name=f"renogy_shunt_disconnect_{self.address}",
            )
            return

        self.hass.async_create_task(self._async_disconnect_shunt_client(client))

    def _has_connectable_scanner(self) -> bool:
        """Return whether Home Assistant has a connectable scanner available."""
        async_scanner_count = getattr(bluetooth, "async_scanner_count", None)
        if not callable(async_scanner_count):
            return True

        return async_scanner_count(self.hass, connectable=True) > 0

    def _is_fresh_startup_service_info(
        self,
        service_info: BluetoothServiceInfoBleak | None,
        startup_monotonic: float,
    ) -> bool:
        """Return whether service info was seen after startup completed."""
        if service_info is None:
            return False

        seen_time = getattr(service_info, "time", None)
        if seen_time is None:
            return True

        return seen_time >= startup_monotonic

    async def _async_wait_for_shunt_startup_ready(self) -> None:
        """Delay the first sustained shunt connect until HA bluetooth is ready."""
        if self._shunt_startup_gate_complete:
            return

        if getattr(self.hass, "state", None) == CoreState.running:
            self._shunt_startup_gate_complete = True
            return

        startup_monotonic = time.monotonic()
        ready_event = asyncio.Event()
        # Home Assistant's one-time event listener removes itself before invoking
        # the callback. Track that so cleanup does not try to unsubscribe an
        # already-consumed listener and raise ValueError during startup.
        started_listener_fired = False

        @callback
        def _async_is_ready(
            service_info: BluetoothServiceInfoBleak | None = None,
        ) -> bool:
            if getattr(self.hass, "state", None) != CoreState.running:
                return False

            if not self._has_connectable_scanner():
                return False

            latest_service_info = service_info or bluetooth.async_last_service_info(
                self.hass,
                self.address,
            )
            return self._is_fresh_startup_service_info(
                latest_service_info,
                startup_monotonic,
            )

        @callback
        def _async_started(_event: Any) -> None:
            nonlocal started_listener_fired
            started_listener_fired = True
            if _async_is_ready():
                ready_event.set()

        @callback
        def _async_bluetooth_event(
            service_info: BluetoothServiceInfoBleak,
            change: BluetoothChange,
        ) -> None:
            if change == BluetoothChange.ADVERTISEMENT and _async_is_ready(
                service_info
            ):
                ready_event.set()

        unsub_started = None
        if hasattr(self.hass, "bus") and hasattr(self.hass.bus, "async_listen_once"):
            unsub_started = self.hass.bus.async_listen_once(
                EVENT_HOMEASSISTANT_STARTED,
                _async_started,
            )

        unsub_bluetooth = bluetooth.async_register_callback(
            self.hass,
            _async_bluetooth_event,
            {"address": self.address, "connectable": True},
            BluetoothScanningMode.ACTIVE,
        )

        try:
            if not _async_is_ready():
                try:
                    await asyncio.wait_for(
                        ready_event.wait(),
                        timeout=SHUNT_STARTUP_READY_TIMEOUT_SECONDS,
                    )
                except TimeoutError:
                    self.logger.debug(
                        "Timed out waiting for Smart Shunt startup readiness on %s; "
                        "continuing with reconnect",
                        self.address,
                    )
        finally:
            # async_listen_once removes itself before calling _async_started.
            # Only unsubscribe when that one-time listener is still pending.
            if callable(unsub_started) and not started_listener_fired:
                unsub_started()
            unsub_bluetooth()
            self._shunt_startup_gate_complete = True

    async def _async_prepare_shunt_reconnect(self, _existing_device: Any) -> Any | None:
        """Close stale connections and refresh the BLE handle before reconnect."""
        try:
            await close_stale_connections_by_address(self.address)
        except Exception as err:  # noqa: BLE001
            # Best effort: a fresh Home Assistant Bluetooth handle may still work.
            self.logger.debug(
                "Failed to close stale Smart Shunt connection for %s: %s",
                self.address,
                err,
            )

        refreshed_device = bluetooth.async_ble_device_from_address(
            self.hass, self.address, connectable=True
        )
        if refreshed_device is None:
            self.logger.debug(
                "Smart Shunt %s is not connectable after stale-connection cleanup",
                self.address,
            )
            return None

        return refreshed_device

    async def _async_shunt_backoff_sleep(self, reset: bool = False) -> None:
        """Wait before the next shunt reconnect, backing off on repeat failures.

        A flat retry interval means an out-of-range shunt gets a full connection
        attempt every few seconds indefinitely, which is a meaningful drain on a
        shared adapter or proxy. Back off instead, and reset once the device has
        delivered real data again.
        """
        if reset:
            self._shunt_reconnect_delay = float(SHUNT_RECONNECT_DELAY_SECONDS)

        delay = self._shunt_reconnect_delay
        self._shunt_reconnect_delay = min(
            delay * 2, float(SHUNT_RECONNECT_MAX_DELAY_SECONDS)
        )
        await asyncio.sleep(delay)

    async def _shunt_notification_loop(self) -> None:
        """Maintain a sustained notification listener for Smart Shunt devices."""
        if self._shunt_decoder is None:
            # Without the decoder every notification would be discarded, so
            # fail visibly instead of reconnecting forever without data.
            self.logger.error(
                "Installed renogy-ble does not provide ShuntNotificationDecoder; "
                "sustained Smart Shunt mode cannot run for %s",
                self.address,
            )
            self._record_poll_availability(
                False, RuntimeError("Smart Shunt decoder unavailable")
            )
            self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
            return

        while True:
            client: Any = None
            got_live_data = False
            disconnect_attempted = False
            try:
                await self._async_wait_for_shunt_startup_ready()
                service_info = self._service_info_for_operation()
                if not service_info:
                    self.logger.debug(
                        "No Smart Shunt service info available for %s; retrying in %ss",
                        self.address,
                        self._shunt_reconnect_delay,
                    )
                    await self._async_shunt_backoff_sleep()
                    continue

                self._update_device_from_service_info(service_info)
                # Sustained Smart Shunts already own their reconnect cadence via
                # _async_shunt_backoff_sleep(). Do not also apply the generic
                # RenogyBLEDevice unavailable cooldown (10 minutes by default):
                # a fresh connectable advertisement is enough to permit the next
                # backoff-governed attempt. Layering both cooldowns can strand an
                # advertising shunt for many minutes after three failures.
                connect_device = await self._async_prepare_shunt_reconnect(
                    service_info.device
                )
                if connect_device is None:
                    await self._async_shunt_backoff_sleep()
                    continue

                if self.device is not None:
                    self.device.ble_device = connect_device

                client = await establish_connection(
                    BleakClient,
                    connect_device,
                    self.device.name if self.device is not None else self.address,
                    max_attempts=3,
                )
                self._active_shunt_client = client

                def notification_handler(
                    _sender: BleakGATTCharacteristic | int | str, data: bytearray
                ) -> None:
                    nonlocal got_live_data
                    try:
                        if self._process_sustained_shunt_notification(bytes(data)):
                            got_live_data = True
                    except Exception as err:  # noqa: BLE001
                        self.logger.warning(
                            "Smart Shunt notification handling failed for %s: %s",
                            self.address,
                            err,
                            exc_info=True,
                        )

                # Partial bytes from a previous connection cannot be completed
                # by this one, so start each connection with an empty buffer.
                self._shunt_decoder.reset_buffer()
                await client.start_notify(shunt_notify_char_uuid, notification_handler)
                self._last_shunt_payload_monotonic = time.monotonic()
                while getattr(client, "is_connected", True):
                    await asyncio.sleep(5)
                    # A peer can hold the link open while silently ceasing to
                    # notify. Without this check the loop idles forever and
                    # entities keep serving stale values.
                    last_payload = self._last_shunt_payload_monotonic
                    if (
                        last_payload is not None
                        and time.monotonic() - last_payload
                        >= SHUNT_DATA_TIMEOUT_SECONDS
                    ):
                        self.logger.info(
                            "No Smart Shunt payload from %s in %ss; reconnecting",
                            self.address,
                            SHUNT_DATA_TIMEOUT_SECONDS,
                        )
                        self._record_poll_availability(
                            False,
                            RuntimeError(
                                f"Smart Shunt {self.address} stopped sending data"
                            ),
                        )
                        self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
                        break
            except asyncio.CancelledError:
                # Disconnect inline so config-entry teardown cannot finish
                # while BlueZ still owns the sustained shunt connection.
                if client is not None:
                    await self._async_disconnect_shunt_client(client)
                    disconnect_attempted = True
                if self._active_shunt_client is client:
                    self._active_shunt_client = None
                return
            except Exception as err:
                self._record_poll_availability(False, err)
                self.hass.loop.call_soon_threadsafe(self.async_update_listeners)
                self.logger.debug(
                    "Smart Shunt listener error for %s: %s",
                    self.address,
                    err,
                )
                if client is not None:
                    await self._async_disconnect_shunt_client(client)
                    disconnect_attempted = True

            if (
                client is not None
                and not disconnect_attempted
                and getattr(client, "is_connected", False)
            ):
                await self._async_disconnect_shunt_client(client)

            if client is not None and self._active_shunt_client is client:
                self._active_shunt_client = None

            if client is not None and not got_live_data:
                self.logger.debug(
                    "Smart Shunt listener for %s disconnected before a live payload",
                    self.address,
                )

            await self._async_shunt_backoff_sleep(reset=got_live_data)

    async def _read_device_data(
        self, service_info: BluetoothServiceInfoBleak | None
    ) -> bool:
        """Read data from a Renogy BLE device using active connection."""
        if not self._try_reserve_connection():
            self.logger.debug(
                "Connection already reserved, skipping duplicate BLE read"
            )
            return False

        try:
            async with self._connection_lock:
                self._mark_poll_started()
                success = False
                error: Exception | None = None
                if service_info is not None:
                    device = self._update_device_from_service_info(service_info)
                elif self.device is not None:
                    device = self.device
                    self.logger.debug(
                        "Using cached BLE device for %s without fresh service info",
                        device.address,
                    )
                else:
                    raise RuntimeError(
                        "No cached BLE device is available without service info"
                    )
                self.logger.debug(
                    "Polling %s device: %s (%s)",
                    device.device_type,
                    device.name,
                    device.address,
                )

                poll_timeout = self._poll_timeout()
                # The library connects inside read_device, so this phase covers
                # connection setup as well as the telemetry read.
                phase = "connection setup or telemetry read"
                try:
                    async with asyncio.timeout(poll_timeout):
                        try:
                            # The library merges inverter register responses into
                            # cached data even on partial success. Temporarily
                            # remove the input fields so only newly read values
                            # can feed the energy meter.
                            meter = self.input_energy
                            previous_input = {}
                            if meter is not None:
                                previous_input = {
                                    key: device.parsed_data.pop(key)
                                    for key in AC_INPUT_FIELDS
                                    if key in device.parsed_data
                                }
                            try:
                                read_result = await self._ble_client.read_device(device)
                                if meter is not None and read_result.success:
                                    meter.record(device.parsed_data, datetime.now(UTC))
                            finally:
                                # Preserve the existing sensor cache semantics.
                                for key, value in previous_input.items():
                                    device.parsed_data.setdefault(key, value)
                        except BleakError as err:
                            success = False
                            error = err
                            self.logger.debug(
                                "BLE read failed for %s: %s",
                                device.address,
                                err,
                            )
                        else:
                            success = read_result.success
                            error = read_result.error
                            if error is not None and not isinstance(error, Exception):
                                error = Exception(str(error))

                        # Read the writable RIV settings as part of every successful
                        # inverter poll. Keep this inside the same wall-clock budget as
                        # telemetry so a wedged secondary read cannot double the poll
                        # timeout.
                        if success and device.parsed_data:
                            phase = "RIV control state readback"
                            await self.async_read_riv_control_state()
                except asyncio.TimeoutError as err:
                    # A timeout in either phase means the transport may be wedged.
                    # Preserve successful telemetry if only the optional RIV readback
                    # timed out, but always drop pooled state before the next poll.
                    if not success:
                        # TimeoutError has no message, which left the failure
                        # log reading "Error message: " with nothing after it.
                        error = TimeoutError(
                            f"BLE poll exceeded {poll_timeout:.0f}s during {phase}"
                        )
                        error.__cause__ = err
                    self.logger.info(
                        "BLE poll for %s exceeded %.0fs during %s; resetting session",
                        device.address,
                        poll_timeout,
                        phase,
                    )
                    await self._async_reset_client_session()

                # Keep entities available until the configured failure threshold.
                self._record_poll_availability(success, error)

                if success and device.parsed_data:
                    self._filter_shunt_soc_jump(device.parsed_data)
                    # Sensors and registry callbacks read the device directly,
                    # so carry static info on both the device and coordinator.
                    device.parsed_data = self._merge_static_device_info(
                        dict(device.parsed_data)
                    )
                    self.data = dict(device.parsed_data)
                    self.logger.debug("Updated coordinator data: %s", self.data)
                    self._warn_if_model_mismatch()

                return success
        finally:
            self._release_connection_reservation()

    @staticmethod
    def _decode_modbus_words(response: bytes, word_count: int) -> list[int] | None:
        """Decode words from a validated Modbus 0x03 response."""
        if len(response) < 5 or response[1] != 0x03:
            return None
        byte_count = response[2]
        expected_bytes = word_count * 2
        if byte_count < expected_bytes or len(response) < 3 + byte_count + 2:
            return None
        return [
            int.from_bytes(response[3 + index : 5 + index], "big")
            for index in range(0, expected_bytes, 2)
        ]

    async def async_read_riv_control_state(self) -> dict[str, int | float]:
        """Read confirmed RIV writable settings and merge them into coordinator data."""
        device = self.device
        if device is None or self.device_type != DeviceType.INVERTER.value:
            return {}

        model = str(device.parsed_data.get("model", "")).upper()
        if not model.startswith(RIV_INVERTER_MODEL_PREFIX):
            return {}

        prepare_session = getattr(self._ble_client, "_prepare_session", None)
        ensure_session_ready = getattr(self._ble_client, "_ensure_session_ready", None)
        read_modbus_register = getattr(self._ble_client, "_read_modbus_register", None)
        close_session = getattr(self._ble_client, "_close_session", None)
        if (
            not callable(prepare_session)
            or not callable(ensure_session_ready)
            or not callable(read_modbus_register)
            or not callable(close_session)
        ):
            self.logger.debug(
                "Installed renogy-ble does not expose the session helpers needed "
                "for RIV setting readback"
            )
            return {}

        prepare_session_fn = cast(
            Callable[[RenogyBLEDevice], Awaitable[Any]], prepare_session
        )
        ensure_session_ready_fn = cast(
            Callable[[RenogyBLEDevice, Any], Awaitable[None]], ensure_session_ready
        )
        read_modbus_register_fn = cast(
            Callable[..., Awaitable[bytes | None]], read_modbus_register
        )
        close_session_fn = cast(Callable[..., Awaitable[None]], close_session)

        session = await prepare_session_fn(device)
        session_lock = getattr(session, "lock", None)
        if session_lock is None:
            await close_session_fn(device.address, device.name, session, remove=True)
            return {}

        updates: dict[str, int | float] = {}
        remove_session = False
        async with session_lock:
            try:
                await ensure_session_ready_fn(device, session)
                client = getattr(session, "client", None)
                if client is None:
                    raise RuntimeError("BLE session is not connected")

                await asyncio.sleep(RIV_INVERTER_INIT_DELAY)
                try:
                    await client.read_gatt_char(RIV_INVERTER_INIT_CHAR_UUID)
                except Exception as err:  # noqa: BLE001
                    self.logger.debug(
                        "RIV init read failed before settings readback for %s: %s",
                        device.name,
                        err,
                    )

                for index, (register, word_count, fields) in enumerate(
                    RIV_CONTROL_READ_SPECS
                ):
                    if index > 0:
                        await asyncio.sleep(RIV_INVERTER_INTER_COMMAND_DELAY)

                    response = await read_modbus_register_fn(
                        session,
                        device_id=INVERTER_DEVICE_ID,
                        function_code=0x03,
                        register=register,
                        word_count=word_count,
                        cmd_name=f"RIV setting register {register}",
                        device_name=device.name,
                        timeout=RIV_INVERTER_COMMAND_TIMEOUT,
                    )
                    if response is None:
                        if getattr(session, "desynchronized", False):
                            break
                        continue

                    words = self._decode_modbus_words(response, word_count)
                    if words is None:
                        continue

                    for key, word_offset, scale in fields:
                        raw_value = words[word_offset]
                        updates[key] = raw_value if scale == 1.0 else raw_value * scale
            except Exception as err:  # noqa: BLE001
                remove_session = True
                self.logger.debug(
                    "Unable to read RIV control state from %s: %s",
                    device.name,
                    err,
                )
            finally:
                desynchronized = bool(getattr(session, "desynchronized", False))
                if (
                    remove_session
                    or desynchronized
                    or self._client_transport_mode()
                    != NonShuntConnectionMode.PERSISTENT_SESSION.value
                ):
                    try:
                        await close_session_fn(
                            device.address,
                            device.name,
                            session,
                            remove=remove_session or desynchronized,
                        )
                    except Exception:  # noqa: BLE001
                        self.logger.debug(
                            "Unable to close RIV settings readback session for %s",
                            device.name,
                            exc_info=True,
                        )

        if updates:
            device.parsed_data.update(updates)
            current_data = dict(self.data) if isinstance(self.data, dict) else {}
            current_data.update(updates)
            self.data = current_data
            self.logger.debug("Updated RIV control state: %s", updates)

        return updates

    def _merge_static_device_info(self, fresh: dict[str, Any]) -> dict[str, Any]:
        """Carry static device-info keys forward when a poll could not read them.

        Only STATIC_DEVICE_INFO_KEYS are carried. A measurement missing from a
        poll stays missing so a stale reading is never reported as current, and
        a poll that does read the device-info registers wins over the carried
        copy.
        """
        previous = self.data if isinstance(self.data, dict) else {}
        for key in STATIC_DEVICE_INFO_KEYS:
            if key not in fresh and key in previous:
                fresh[key] = previous[key]
        return fresh

    def _warn_if_model_mismatch(self) -> None:
        """Warn once when the reported model implies a different device type.

        A BT-TH module advertises the same BLE name regardless of the device
        behind it, so entries can end up configured as the default type even
        though the model register identifies e.g. a DC-DC charger.
        """
        if self._model_mismatch_warned or not self.data:
            return

        model = self.data.get("model")
        detected_type = detect_device_type_from_model(model)
        if detected_type is None or detected_type == self.device_type:
            return

        self._model_mismatch_warned = True
        self.logger.warning(
            "Device %s reports model %s, which is a '%s' device, but this "
            "entry is configured as '%s'. Reconfigure the integration entry "
            "to switch the device type and unlock the correct entities.",
            self.address,
            model,
            detected_type,
            self.device_type,
        )

    async def async_set_load_state(self, state: bool) -> bool:
        """Set the DC load on/off."""
        if not self._try_reserve_connection():
            self.logger.debug("Connection already in progress, skipping load write")
            return False

        try:
            service_info = self._service_info_for_operation()
            if (
                service_info is None
                and not self._can_use_cached_device_without_service_info()
            ):
                self.logger.error(
                    "No service info available for device %s. Ensure device is within "
                    "range and powered on.",
                    self.address,
                )
                return False
            if service_info is None:
                self.logger.debug(
                    "No service info available for %s; using cached device context for "
                    "persistent session load write",
                    self.address,
                )

            async with self._connection_lock:
                if service_info is not None:
                    device = self._update_device_from_service_info(service_info)
                elif self.device is not None:
                    device = self.device
                else:
                    self.logger.error(
                        "Cannot write load state for %s without a cached BLE device",
                        self.address,
                    )
                    self.last_update_success = False
                    return False
                value = 1 if state else 0
                write_single_register = getattr(
                    self._ble_client, "write_single_register", None
                )
                if write_single_register is None:
                    self.logger.error(
                        "Renogy BLE library does not support write_single_register"
                    )
                    device.update_availability(False, None)
                    self.last_update_success = False
                    return False

                write_result = await write_single_register(
                    device, LOAD_CONTROL_REGISTER, value
                )
                device.update_availability(write_result.success, write_result.error)
                self.last_update_success = write_result.success

                if write_result.success:
                    load_state = "on" if state else "off"
                    if device.parsed_data is not None:
                        device.parsed_data["load_status"] = load_state
                    if isinstance(self.data, dict):
                        self.data["load_status"] = load_state
                    else:
                        self.data = {"load_status": load_state}
                    self.async_update_listeners()

                return write_result.success
        finally:
            self._release_connection_reservation()

    async def _async_poll_device(
        self, service_info: BluetoothServiceInfoBleak | None
    ) -> dict[str, Any]:
        """Poll the device and return parsed data."""
        if self._uses_sustained_shunt_listener():
            return self.data if isinstance(self.data, dict) else {}

        # Fast-path busy check avoids unnecessary cooldown/logging work. The
        # atomic reservation inside _read_device_data is the final guard against
        # two callers passing this check in the same event-loop turn.
        if self._connection_busy():
            self.logger.debug("Connection already in progress, skipping poll")
            return self.data if isinstance(self.data, dict) else {}

        self.last_poll_time = datetime.now()
        if not self._should_attempt_connection():
            self.logger.debug(
                "Skipping poll for %s during unavailable reconnect cooldown",
                self.address,
            )
            return self.data if isinstance(self.data, dict) else {}

        if service_info is not None:
            self.logger.debug(
                "Polling device: %s (%s)", service_info.name, service_info.address
            )
        elif self.device is not None:
            self.logger.debug(
                "Polling device from cached context: %s (%s)",
                self.device.name,
                self.device.address,
            )

        success = await self._read_device_data(service_info)

        if success and self.device and self.device.parsed_data:
            self.logger.debug("Parsed data: %s", self.device.parsed_data)

            if self.device_data_callback:
                try:
                    await self.device_data_callback(self.device)
                except Exception as e:
                    self.logger.error("Error in device data callback: %s", str(e))

            # Bluetooth-driven polls call this method directly, bypassing
            # async_request_refresh(). Notify our custom entity listeners here so
            # physical inverter changes are pushed into Home Assistant.
            if not self._manual_refresh_in_progress:
                self.async_update_listeners()
            return dict(self.device.parsed_data)

        failed_address = (
            service_info.address if service_info is not None else self.address
        )
        self.logger.info("Failed to retrieve data from %s", failed_address)
        # Availability changes from direct Bluetooth polls also need to reach
        # entities; async_request_refresh() is not necessarily involved.
        if not self._manual_refresh_in_progress:
            self.async_update_listeners()
        return self.data if isinstance(self.data, dict) else {}

    @callback
    def _async_handle_unavailable(
        self, service_info: BluetoothServiceInfoBleak
    ) -> None:
        """Handle the device going unavailable."""
        self.logger.info("Device %s is no longer available", service_info.address)
        self._record_poll_availability(
            False,
            RuntimeError(f"Bluetooth device {service_info.address} is unavailable"),
        )
        self.async_update_listeners()

    @callback
    def _async_handle_bluetooth_event(
        self,
        service_info: BluetoothServiceInfoBleak,
        change: BluetoothChange,
    ) -> None:
        """Handle a Bluetooth event."""
        # Update RSSI if device exists
        if self.device:
            self.device.rssi = service_info.advertisement.rssi
            self.device.last_seen = datetime.now()

    async def async_write_register(self, register: int, value: int) -> bool:
        """Write a single register value to the device.

        Args:
            register: Register address to write (e.g., 0xE004 for battery type)
            value: 16-bit value to write

        Returns:
            True if write was successful, False otherwise
        """
        if not self.device:
            self.logger.error("Cannot write register: no device connected")
            return False

        # Check if write support is available in renogy-ble library
        if not HAS_WRITE_SUPPORT:
            self.logger.error(
                "Write support not available in renogy-ble library. "
                "Please update to a version with write_register support."
            )
            return False

        # Try to use the library's write method if available.
        write_register_fn = getattr(self._ble_client, "write_register", None)
        if callable(write_register_fn):
            write_register = cast(
                Callable[[RenogyBLEDevice, int, int], Awaitable[bool]],
                write_register_fn,
            )
            try:
                success = await write_register(self.device, register, value)
                if success:
                    # Trigger a refresh to update the new value
                    await self.async_request_refresh()
                return success
            except Exception as e:
                self.logger.error("Error writing register %s: %s", hex(register), e)
                return False
        else:
            self.logger.error(
                "write_register method not available in RenogyBleClient. "
                "Please update renogy-ble library."
            )
            return False
