"""Polling coordinator for BougeRV fridges."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Any

from bleak.exc import BleakError
from bleak_retry_connector import BleakNotFoundError
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ble import BougeRVClient, BougeRVNotFound
from .const import (
    BATTERY_STALE_POLLS,
    CONF_HAS_BATTERY,
    CONF_SCAN_INTERVAL,
    CONF_TEST_TOOLS,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LIVE_CAPTURE_LIMIT,
    MISSED_READS_TOLERATED,
)
from .protocol import Frame, ProtocolError, decode_state

# Seconds without battery data before a short "no battery" frame counts as
# the battery being unplugged. Battery data arrives every ~3 s live and with
# every poll, and stray short frames come within ~2 s of it.
BATTERY_UNPLUG_GRACE = 10

# Seconds a value set from Home Assistant is shown before the fridge confirms
# it; after that the fridge's own value stands (e.g. if it refused it).
PENDING_HOLD = 10

_LOGGER = logging.getLogger(__name__)

_CONNECTION_ERRORS = (BleakError, BleakNotFoundError, BougeRVNotFound, TimeoutError)


class BougeRVCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Polls the fridge and keeps the last known value of every field.

    The fridge does not send every field in every frame, so values are merged
    into the previous state instead of replacing it. A missing field therefore
    keeps its last value rather than dropping to 0 or unknown.
    """

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: BougeRVClient
    ) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"BougeRV {client.address}",
            update_interval=timedelta(seconds=interval),
        )
        self.client = client
        self.has_battery: bool = entry.options.get(CONF_HAS_BATTERY, False)
        self.test_tools: bool = entry.options.get(CONF_TEST_TOOLS, False)
        self._state: dict[str, Any] = {}
        self._battery_seen_at: float | None = None
        self._missed_reads = 0
        # Values shown ahead of the fridge confirming them: key -> (value, until).
        self._pending: dict[str, tuple[Any, float]] = {}
        self._live_timer: CALLBACK_TYPE | None = None
        self.marker_count = 0
        client.on_pushed_frames = self._on_pushed_frames
        client.on_live_changed = self._on_live_changed

    # -- helpers used by entities ------------------------------------------------

    @property
    def battery_available(self) -> bool:
        if self._battery_seen_at is None:
            return False
        stale_after = BATTERY_STALE_POLLS * self.update_interval.total_seconds()
        return time.monotonic() - self._battery_seen_at < stale_after

    async def async_send(
        self, payload: bytes, expect: dict[str, Any] | None = None
    ) -> None:
        """Send a command and refresh state from the fridge's reply.

        ``expect`` is the state the command should produce. It is shown at
        once (a Bluetooth round trip takes a second or two, and a second tap
        must start from the new value), and held until the fridge reports it
        or PENDING_HOLD seconds pass, after which the fridge's value stands.
        """
        previous: dict[str, Any] = {}
        if expect:
            hold_until = time.monotonic() + PENDING_HOLD
            for key, value in expect.items():
                previous[key] = self._state.get(key)
                self._pending[key] = (value, hold_until)
            self._state.update(expect)
            self.async_set_updated_data(dict(self._state))
        try:
            frames = await self.client.write(payload, self.has_battery)
        except _CONNECTION_ERRORS as err:
            for key, value in previous.items():
                self._pending.pop(key, None)
                self._state[key] = value
            if previous:
                self.async_set_updated_data(dict(self._state))
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self.async_set_updated_data(self._merge(frames))

    # -- live capture --------------------------------------------------------------

    async def async_start_live(self) -> None:
        try:
            await self.client.start_live()
        except _CONNECTION_ERRORS as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="command_failed",
                translation_placeholders={"error": str(err)},
            ) from err
        self._cancel_live_timer()
        self._live_timer = async_call_later(
            self.hass, LIVE_CAPTURE_LIMIT, self._live_timeout
        )

    async def async_stop_live(self) -> None:
        self._cancel_live_timer()
        await self.client.stop_live()

    async def async_shutdown(self) -> None:
        self._cancel_live_timer()
        await self.client.stop_live()
        await super().async_shutdown()

    def add_marker(self) -> int:
        self.marker_count += 1
        self.client.note(f"MARKER {self.marker_count}")
        return self.marker_count

    @callback
    def _live_timeout(self, _now: Any) -> None:
        self._live_timer = None
        self.client.note(
            f"live capture auto-stopped after {LIVE_CAPTURE_LIMIT // 60} min"
        )
        self.config_entry.async_create_background_task(
            self.hass, self.client.stop_live(), f"{DOMAIN}_stop_live"
        )

    def _cancel_live_timer(self) -> None:
        if self._live_timer is not None:
            self._live_timer()
            self._live_timer = None

    @callback
    def _on_pushed_frames(self, frames: list[Frame]) -> None:
        self.async_set_updated_data(self._merge(frames))

    @callback
    def _on_live_changed(self, _live: bool) -> None:
        self.async_update_listeners()

    # -- DataUpdateCoordinator ---------------------------------------------------

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            frames = await self.client.read(self.has_battery)
            if not frames:
                raise UpdateFailed("The fridge did not reply")
        except (*_CONNECTION_ERRORS, ProtocolError, UpdateFailed) as err:
            self._missed_reads += 1
            message = (
                str(err)
                if isinstance(err, UpdateFailed)
                else f"Could not reach the fridge: {err}"
            )
            if self._missed_reads <= MISSED_READS_TOLERATED and self._state:
                # Keep showing the last values through a dropped read or two.
                _LOGGER.debug(
                    "%s (missed read %s of %s tolerated)",
                    message,
                    self._missed_reads,
                    MISSED_READS_TOLERATED,
                )
                return dict(self._state)
            raise UpdateFailed(message) from err
        self._missed_reads = 0
        return self._merge(frames)

    def _merge(self, frames: list[Frame]) -> dict[str, Any]:
        update = decode_state(frames)
        unplug_hint = update.pop("unplug_hint", False)
        if update.pop("battery_seen", False):
            self._battery_seen_at = time.monotonic()
        elif (
            unplug_hint
            and self._battery_seen_at is not None
            and time.monotonic() - self._battery_seen_at > BATTERY_UNPLUG_GRACE
        ):
            # Short "no battery" frames but no battery data for a while: the
            # battery has been unplugged. (A stray short frame shortly after
            # real data is normal and ignored.)
            self._battery_seen_at = None
        if update.get("battery_present") is False:
            # Fridge reports no battery: battery entities go unavailable at
            # once rather than showing 0 % (which would trip low-battery alerts).
            self._battery_seen_at = None
        self._state.update(update)
        now = time.monotonic()
        for key, (value, hold_until) in list(self._pending.items()):
            if update.get(key) == value or now > hold_until:
                del self._pending[key]  # confirmed, or the fridge's value stands
            else:
                self._state[key] = value  # reply to an earlier command; keep ours
        if self.has_battery:
            self._state["battery_connected"] = self.battery_available
        return dict(self._state)
