"""Music Assistant Amp Zone Player — Composer-style sessions over a decoder + amp zones."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.start import async_at_started
from homeassistant.helpers.typing import ConfigType

from .const import DOMAIN, PLATFORMS
from .repairs import async_check_source_issue

SERVICE_TURN_ALL_ZONES_ON = "turn_all_zones_on"
SERVICE_TURN_ALL_ZONES_OFF = "turn_all_zones_off"
SERVICE_WARM_UP_AMP = "warm_up_amp"
ATTR_CONFIG_ENTRY_ID = "config_entry_id"

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

_SERVICE_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


_WARM_UP_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_CONFIG_ENTRY_ID): cv.string,
    }
)


def _async_register_services(hass: HomeAssistant) -> None:
    """Register domain services once."""

    if hass.services.has_service(DOMAIN, SERVICE_TURN_ALL_ZONES_ON):
        return

    async def _async_turn_all(call: ServiceCall, *, turn_on: bool) -> None:
        entry_id = call.data[ATTR_CONFIG_ENTRY_ID]
        entry = hass.config_entries.async_get_entry(entry_id)
        session = (
            getattr(entry, "runtime_data", None)
            if entry is not None
            and entry.domain == DOMAIN
            and entry.state is ConfigEntryState.LOADED
            else None
        )
        if session is None:
            raise HomeAssistantError(
                f"No Amp Zone Player session for config entry {entry_id}"
            )
        facades = [
            session.facade_for_entity(entity_id)
            for entity_id in sorted(session.known_facade_ids())
        ]
        for facade in facades:
            if facade is None:
                continue
            if turn_on:
                await facade.async_turn_on()
            else:
                await facade.async_turn_off()

    async def async_turn_all_on(call: ServiceCall) -> None:
        await _async_turn_all(call, turn_on=True)

    async def async_turn_all_off(call: ServiceCall) -> None:
        await _async_turn_all(call, turn_on=False)

    hass.services.async_register(
        DOMAIN,
        SERVICE_TURN_ALL_ZONES_ON,
        async_turn_all_on,
        schema=_SERVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_TURN_ALL_ZONES_OFF,
        async_turn_all_off,
        schema=_SERVICE_SCHEMA,
    )

    async def async_warm_up_amp(call: ServiceCall) -> None:
        """Power the amp ahead of use; returns at once, the amp boots meanwhile."""
        wanted = call.data.get(ATTR_CONFIG_ENTRY_ID)
        for entry in hass.config_entries.async_entries(DOMAIN):
            if wanted and entry.entry_id != wanted:
                continue
            if entry.state is not ConfigEntryState.LOADED:
                continue
            session = getattr(entry, "runtime_data", None)
            power = getattr(session, "power", None) if session is not None else None
            if power is None:
                continue
            hass.async_create_background_task(
                power.async_warm_up(), f"{DOMAIN} warm up amp {entry.entry_id}"
            )

    hass.services.async_register(
        DOMAIN,
        SERVICE_WARM_UP_AMP,
        async_warm_up_amp,
        schema=_WARM_UP_SCHEMA,
    )


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register services once, so automations validate even before an entry loads."""
    _async_register_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Music Assistant Amp Zone Player from a config entry."""
    # media_player sets the session; stays None when zones/decoder are not configured.
    entry.runtime_data = None
    await hass.config_entries.async_forward_entry_setups(
        entry, [Platform(p) for p in PLATFORMS]
    )
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    async def _when_started(_hass: HomeAssistant) -> None:
        async_check_source_issue(hass, entry)

    async_check_source_issue(hass, entry)
    entry.async_on_unload(async_at_started(hass, _when_started))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(
        entry, [Platform(p) for p in PLATFORMS]
    )


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when options change."""
    await hass.config_entries.async_reload(entry.entry_id)
