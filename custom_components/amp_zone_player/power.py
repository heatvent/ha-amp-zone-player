"""Power the amp's outlet on when music needs a zone, and off when the zones rest.

The amp itself stays reachable only while its outlet (a smart plug or power-strip
channel) is on. Turning a zone on first powers the outlet and waits for the amp's
integration to report the zones again (about 45 s for a Control4 amp). Once every
amp zone has been off for the off delay, the outlet is turned off.

An unpowered Control4 amp's zones keep reading "off" for a while before they turn
unavailable, so readiness is a fresh, available zone state after the outlet came
on, not just "not unavailable".
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# The amp's network comes up ~35 s after power; its zones show in HA ~45 s.
READY_TIMEOUT_SEC = 120.0
# Before this, a zone state may still be the stale "off" from before the power cut.
READY_MIN_SEC = 20.0
# Ask the amp integration for a fresh state this often while waiting.
READY_POLL_SEC = 3.0

_NOT_READY = (STATE_UNAVAILABLE, STATE_UNKNOWN, None)


class AmpPower:
    """The outlet that powers the amp, switched with the zones' use."""

    def __init__(
        self,
        hass: HomeAssistant,
        switch_entity_id: str,
        zone_entity_ids: list[str],
        off_delay_min: float,
    ) -> None:
        self.hass = hass
        self.switch = switch_entity_id
        self.zones = list(zone_entity_ids)
        self.off_delay_sec = max(0.0, float(off_delay_min) * 60)
        self._lock = asyncio.Lock()
        self._off_timer: CALLBACK_TYPE | None = None
        self._unsub: Callable[[], None] | None = None
        self._powering = False
        self.last_powered_on: float | None = None  # monotonic
        # Called when the outlet or a zone changes (the session tells its facades).
        self.on_change: Callable[[], None] | None = None

    # Lifecycle

    @callback
    def async_start(self) -> None:
        self._unsub = async_track_state_change_event(
            self.hass, [*self.zones, self.switch], self._on_state
        )
        self._check_idle()

    @callback
    def async_stop(self) -> None:
        if self._unsub:
            self._unsub()
            self._unsub = None
        self._cancel_off()

    # State

    def amp_resting(self) -> bool:
        """Powered down by us, or still starting: its zones' unavailable is expected."""
        return self._powering or not self.outlet_on()

    def outlet_on(self) -> bool:
        state = self.hass.states.get(self.switch)
        return state is not None and state.state == STATE_ON

    def any_zone_on(self) -> bool:
        for zone in self.zones:
            state = self.hass.states.get(zone)
            if state is not None and state.state not in (STATE_OFF, *_NOT_READY):
                return True
        return False

    @callback
    def _on_state(self, _event: Event) -> None:
        self._check_idle()
        if self.on_change is not None:
            self.on_change()

    @callback
    def _check_idle(self) -> None:
        if self._powering or not self.outlet_on() or self.any_zone_on():
            self._cancel_off()
            return
        if self._off_timer is None:
            _LOGGER.debug(
                "All amp zones off: %s off in %.0f min", self.switch, self.off_delay_sec / 60
            )
            self._off_timer = async_call_later(self.hass, self.off_delay_sec, self._off_due)

    @callback
    def _cancel_off(self) -> None:
        if self._off_timer is not None:
            self._off_timer()
            self._off_timer = None

    @callback
    def _off_due(self, _now: Any) -> None:
        self._off_timer = None
        if self._powering or self._lock.locked() or not self.outlet_on() or self.any_zone_on():
            self._check_idle()
            return
        self.hass.async_create_task(self._async_power_off(), eager_start=False)

    async def _async_power_off(self) -> None:
        async with self._lock:
            if not self.outlet_on() or self.any_zone_on():
                return
            _LOGGER.info(
                "Amp zones off for %.0f min: turning %s off", self.off_delay_sec / 60, self.switch
            )
            try:
                await self.hass.services.async_call(
                    "switch", "turn_off", {"entity_id": self.switch}, blocking=True
                )
            except HomeAssistantError as err:
                _LOGGER.warning("Could not turn %s off: %s", self.switch, err)

    # Power on

    async def async_warm_up(self) -> None:
        """Power the amp ahead of use (someone opened a music page).

        A room turned on soon after then needs no wait. An amp that is already on
        starts its idle time again, so it stays up while someone picks music.
        """
        if self._powering:
            return
        if self.outlet_on():
            if not self.any_zone_on():
                self._cancel_off()
                self._check_idle()
            return
        if not self.zones:
            return
        await self.async_ensure_on(self.zones[0])

    def _zone_ready(self, zone: str, since_utc: Any) -> bool:
        state = self.hass.states.get(zone)
        return (
            state is not None
            and state.state not in _NOT_READY
            and state.last_updated >= since_utc
        )

    async def async_ensure_on(self, zone: str) -> bool:
        """Power the outlet if needed and wait until the amp answers for `zone`.

        True when the amp is (or already was) ready; False when it did not come
        up in time (the caller still tries, and the zone call reports the error).
        """
        self._cancel_off()
        if self.outlet_on() and not self._powering:
            return True
        async with self._lock:
            if self.outlet_on() and not self._powering:
                return True
            self._powering = True
            if self.on_change is not None:
                self.on_change()
            try:
                started = time.monotonic()
                since = dt_util.utcnow()
                _LOGGER.info("Amp needed for %s: turning %s on", zone, self.switch)
                try:
                    await self.hass.services.async_call(
                        "switch", "turn_on", {"entity_id": self.switch}, blocking=True
                    )
                except HomeAssistantError as err:
                    _LOGGER.warning("Could not turn %s on: %s", self.switch, err)
                    return False
                self.last_powered_on = started
                while time.monotonic() - started < READY_TIMEOUT_SEC:
                    elapsed = time.monotonic() - started
                    if elapsed >= READY_MIN_SEC:
                        if self._zone_ready(zone, since):
                            _LOGGER.info(
                                "Amp ready for %s %.0f s after power on", zone, elapsed
                            )
                            return True
                        try:
                            await self.hass.services.async_call(
                                "homeassistant",
                                "update_entity",
                                {"entity_id": zone},
                                blocking=True,
                            )
                        except HomeAssistantError:
                            pass
                        if self._zone_ready(zone, since):
                            _LOGGER.info(
                                "Amp ready for %s %.0f s after power on",
                                zone,
                                time.monotonic() - started,
                            )
                            return True
                    await asyncio.sleep(READY_POLL_SEC)
                _LOGGER.warning(
                    "Amp did not answer for %s within %.0f s of power on",
                    zone,
                    READY_TIMEOUT_SEC,
                )
                return False
            finally:
                self._powering = False
                self._check_idle()
