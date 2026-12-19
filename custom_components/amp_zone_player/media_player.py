"""Facade media players: Composer-style session (leader + joinable zones)."""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from homeassistant.components.media_player import (
    ATTR_MEDIA_VOLUME_LEVEL,
    ATTR_MEDIA_VOLUME_MUTED,
    DOMAIN as MP_DOMAIN,
    MediaPlayerEntity,
    MediaPlayerEntityFeature,
    MediaPlayerState,
    MediaType,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    ATTR_ENTITY_ID,
    SERVICE_MEDIA_NEXT_TRACK,
    SERVICE_MEDIA_PAUSE,
    SERVICE_MEDIA_PLAY,
    SERVICE_MEDIA_PREVIOUS_TRACK,
    SERVICE_MEDIA_SEEK,
    SERVICE_MEDIA_STOP,
    SERVICE_TURN_OFF,
    SERVICE_TURN_ON,
    SERVICE_VOLUME_MUTE,
    SERVICE_VOLUME_SET,
    STATE_OFF,
    STATE_PLAYING,
    STATE_PAUSED,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
)
from homeassistant.core import Event, HomeAssistant, State, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.entity_registry import EVENT_ENTITY_REGISTRY_UPDATED
from homeassistant.helpers.event import async_track_state_change_event

from .const import (
    CONF_AMP_POWER,
    CONF_AMP_POWER_OFF_DELAY,
    DEFAULT_AMP_POWER_OFF_DELAY,
    CONF_DECODER,
    CONF_DIGITAL_SOUND_MODE,
    CONF_DIGITAL_OFF_SOUND_MODE,
    CONF_DIGITAL_POWER_OFF,
    CONF_DIGITAL_SOUND_MODES,
    CONF_STARTUP_VOLUMES,
    CONF_DIGITAL_ZONES,
    CONF_NAME_PREFIX,
    CONF_PLAYBACK,
    CONF_SOURCE,
    CONF_ZONES,
    DOMAIN,
    ZONE_KIND_AMP,
    ZONE_KIND_DIGITAL,
)
from .helpers import (
    STATE_MAP as _STATE_VALUE_MAP,
    area_for_facade,
    digital_zone_in_sync_group,
    effective_sound_mode,
    receiver_power_entity,
    startup_volume,
    normalize_zones,
    resolve_sound_mode_entity,
    sound_mode_entity_candidates,
    wiim_native_unique_id,
)
from .naming import facade_name
from .power import AmpPower
from .session import AmpSession

_LOGGER = logging.getLogger(__name__)

DEVICE_NAME_FALLBACK = "Amp zones"
# Debounce before dropping a room that left outside this integration.
_EXTERNAL_OFF_GRACE_SEC = 1.5
# Music Assistant stops the feed and starts it again for Next and seek.
_RESTART_SEC = 5.0
# Turning off the lead room makes Music Assistant take the other rooms out and put
# them back within a second or so. A room that comes back this soon keeps its
# volume and mute, and its receiver stays on.
_HANDOVER_SEC = 5.0
_RECEIVER_OFF_DELAY_SEC = 3.0
# After the off sound mode, before power off; then how long the power off may
# take to show, and how often it is sent.
_RECEIVER_MODE_SETTLE_SEC = 2.0
_RECEIVER_OFF_CONFIRM_SEC = 6.0
_RECEIVER_OFF_ATTEMPTS = 2
# How long after a turn on the zone may still report off.
_TURN_ON_SETTLE_SEC = 5.0
# How long a digital join may look on before the SyncGroup must list it.
_DIGITAL_JOIN_CONFIRM_SEC = 8.0
# A receiver takes the AirPlay stream some seconds after it joins and then reports
# its own last volume, which replaces the startup volume. Within this long after a
# join, the startup volume is set again once the receiver starts playing.
_STARTUP_VOLUME_WINDOW_SEC = 120.0
_STARTUP_VOLUME_SETTLE_SEC = 2.0
# The lead room leaves while others keep the music: Music Assistant hands its
# queue to another room. How long to wait for that before the room leaves anyway.
_MA_HANDOVER_TIMEOUT_SEC = 20.0
# HA runs one turn_off for several rooms side by side: wait this long so the
# other rooms in the same call are marked as leaving before a hand-over.
_LEAVE_SETTLE_SEC = 0.1
# Music Assistant sends "leave" to the other rooms of a lead room that turns off.
# With music that the decoder plays from its own queue (started with no room on)
# there is no queue to hand over, so a leave from Music Assistant this soon after
# the lead room left is that cascade, not a person turning the room off.
_CASCADE_LEAVE_SEC = 3.0

_STATE_ENUM = {
    "off": MediaPlayerState.OFF,
    "on": MediaPlayerState.ON,
    "playing": MediaPlayerState.PLAYING,
    "paused": MediaPlayerState.PAUSED,
    "idle": MediaPlayerState.IDLE,
}


def _map_state(raw: str | None) -> MediaPlayerState | None:
    mapped = _STATE_VALUE_MAP.get(raw) if raw else None
    if mapped is None:
        return None
    return _STATE_ENUM.get(mapped)

# Only advertise transport bits we actually implement as passthrough.
_PASSTHROUGH_FEATURES = MediaPlayerEntityFeature.SEEK


def _merged_config(entry: ConfigEntry) -> dict[str, Any]:
    return {**entry.data, **entry.options}


def _is_on_state(state: State | None) -> bool:
    if state is None or state.state in (STATE_OFF, STATE_UNAVAILABLE, STATE_UNKNOWN):
        return False
    return True


def _is_off_state(state: State | None) -> bool:
    """Really off. A zone that is missing or unavailable for a moment is not off."""
    return state is not None and state.state == STATE_OFF


def _short_media_id(media_id: str, limit: int = 80) -> str:
    if len(media_id) <= limit:
        return media_id
    return media_id[:limit] + "…"


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Set up one facade per configured amp and digital zone."""
    config = _merged_config(entry)
    decoder = config[CONF_DECODER]
    zones: list[str] = normalize_zones(config.get(CONF_ZONES))
    digital_zones: list[str] = normalize_zones(config.get(CONF_DIGITAL_ZONES))
    source = (config.get(CONF_SOURCE) or "").strip() or None
    prefix = (config.get(CONF_NAME_PREFIX) or "").strip()
    sound_mode = (config.get(CONF_DIGITAL_SOUND_MODE) or "").strip() or None
    sound_modes = config.get(CONF_DIGITAL_SOUND_MODES)
    if not isinstance(sound_modes, dict):
        sound_modes = {}
    volumes = config.get(CONF_STARTUP_VOLUMES)
    power_off = bool(config.get(CONF_DIGITAL_POWER_OFF))
    off_sound_mode = (config.get(CONF_DIGITAL_OFF_SOUND_MODE) or "").strip() or None
    playback = (config.get(CONF_PLAYBACK) or "").strip() or None
    if playback == decoder:
        playback = None

    if not zones and not digital_zones:
        _LOGGER.error(
            "No zones configured for %s — reconfigure and select amp and/or "
            "digital (receiver) media players",
            entry.title,
        )
        return

    if not decoder:
        _LOGGER.error("No decoder configured for %s", entry.title)
        return

    session = AmpSession(hass, entry.entry_id)
    entry.runtime_data = session
    amp_power = (config.get(CONF_AMP_POWER) or "").strip()
    if amp_power and zones:
        try:
            delay = float(config.get(CONF_AMP_POWER_OFF_DELAY) or DEFAULT_AMP_POWER_OFF_DELAY)
        except (TypeError, ValueError):
            delay = DEFAULT_AMP_POWER_OFF_DELAY
        session.power = AmpPower(hass, amp_power, zones, delay)
        session.power.on_change = session.async_notify
        session.power.async_start()
        entry.async_on_unload(session.power.async_stop)
        _LOGGER.info("Amp power on demand: %s, off after %.0f min idle", amp_power, delay)
    session.expect(len(zones) + len(digital_zones))

    _LOGGER.info(
        "Creating %s amp + %s digital facade(s) (decoder=%s playback=%s)",
        len(zones),
        len(digital_zones),
        decoder,
        playback or decoder,
    )

    entities: list[AmpZoneFacade] = [
        AmpZoneFacade(
            hass=hass,
            entry=entry,
            session=session,
            zone_entity_id=zone_id,
            decoder_entity_id=decoder,
            playback_entity_id=playback,
            source_name=source,
            name_prefix=prefix,
            zone_kind=ZONE_KIND_AMP,
            digital_sound_mode=None,
            startup_volume=startup_volume(zone_id, volumes),
        )
        for zone_id in zones
    ]
    entities.extend(
        AmpZoneFacade(
            hass=hass,
            entry=entry,
            session=session,
            zone_entity_id=zone_id,
            decoder_entity_id=decoder,
            playback_entity_id=playback,
            source_name=None,
            name_prefix=prefix,
            zone_kind=ZONE_KIND_DIGITAL,
            digital_sound_mode=effective_sound_mode(zone_id, sound_mode, sound_modes),
            startup_volume=startup_volume(zone_id, volumes),
            power_off=power_off,
            off_sound_mode=off_sound_mode,
        )
        for zone_id in digital_zones
    )
    async_add_entities(entities)


class AmpZoneFacade(MediaPlayerEntity):
    """
    Zone facade for Music Assistant / HA.

    Transport goes to the playback target (MA House SyncGroup when set, else the
    WiiM decoder). Amp zones join/unjoin power + volume on the analog feed.
    Digital zones (receivers) join/unjoin the decoder SyncGroup in the background.
    """

    _attr_has_entity_name = False
    _attr_should_poll = False

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        session: AmpSession,
        zone_entity_id: str,
        decoder_entity_id: str,
        playback_entity_id: str | None,
        source_name: str | None,
        name_prefix: str,
        zone_kind: str = ZONE_KIND_AMP,
        digital_sound_mode: str | None = None,
        startup_volume: float | None = None,
        power_off: bool = False,
        off_sound_mode: str | None = None,
    ) -> None:
        self.hass = hass
        self._entry = entry
        self._session = session
        self._zone_id = zone_entity_id
        self._decoder_id = decoder_entity_id
        self._playback_id = playback_entity_id or decoder_entity_id
        self._source_name = source_name
        self._name_prefix = name_prefix
        self._zone_kind = zone_kind
        self._digital_sound_mode = digital_sound_mode
        self._startup_volume = startup_volume
        self._feed_stopped_at: float | None = None
        self._power_off = power_off
        self._off_sound_mode = off_sound_mode
        # Receiver input when it joined; a different input later means someone
        # took it (turntable, TV) and turning the room off must leave it on.
        self._joined_source: str | None = None
        # Goes up every time the zone is powered on, so a power off that waits
        # can tell that the room came back in the meantime.
        self._power_on_count = 0
        self._joined_source_known = False
        self._attr_unique_id = (
            f"{entry.entry_id}_digital_{zone_entity_id}"
            if zone_kind == ZONE_KIND_DIGITAL
            else f"{entry.entry_id}_{zone_entity_id}"
        )
        short = facade_name(hass, zone_entity_id, name_prefix)
        self._attr_name = short
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=(entry.title or "").strip() or DEVICE_NAME_FALLBACK,
            manufacturer="Music Assistant Amp Zone Player",
            model="Decoder + zone bridge",
        )
        # Digital: True once we've observed this zone in the decoder SyncGroup.
        self._digital_seen_in_sync = False
        self._digital_join_pending = False
        self._reconcile_task: asyncio.Task | None = None
        self._join_confirm_task: asyncio.Task | None = None
        self._amp_off_task: asyncio.Task | None = None
        self._receiver_off_task: asyncio.Task | None = None
        # When the zone was turned off here, its volume and mute until then, the
        # session generation, and whether the music played on without it.
        self._left: tuple[float, float | None, bool, int, bool] | None = None
        # The volume a digital room joins at: the startup volume, or the level
        # of a receiver that was already on.
        self._join_volume: float | None = None
        # True while Music Assistant hands this lead room's queue to another room.
        self._handing_over = False
        self._turned_on_at: float | None = None
        # Digital: until when the startup volume is still owed once the stream starts.
        self._startup_volume_due: float | None = None
        self._startup_volume_task: asyncio.Task | None = None
        self._input_id = decoder_entity_id

    @property
    def zone_entity_id(self) -> str:
        return self._zone_id

    @property
    def is_digital(self) -> bool:
        return self._zone_kind == ZONE_KIND_DIGITAL

    @property
    def is_active(self) -> bool:
        """This room hears the feed."""
        return self._zone_is_active()

    def zone_turned_off(self) -> bool:
        """An amp zone that was turned off outside this integration."""
        if self.is_digital or not _is_off_state(self._zone()):
            return False
        return (
            self._turned_on_at is None
            or time.monotonic() - self._turned_on_at > _TURN_ON_SETTLE_SEC
        )

    def feed_urls(self) -> list[str]:
        """What the playback target and the decoder say they are playing."""
        urls = []
        for state in (self._playback(), self._decoder()):
            url = state.attributes.get("media_content_id") if state else None
            if isinstance(url, str):
                urls.append(url)
        return urls

    def clear_digital_sync_seen(self) -> None:
        """Reset SyncGroup observation (after leave / external steal)."""
        self._digital_seen_in_sync = False
        self._digital_join_pending = False
        self._cancel_task(self._join_confirm_task)
        self._join_confirm_task = None
        self._startup_volume_due = None
        self._cancel_task(self._startup_volume_task)
        self._startup_volume_task = None

    def _schedule_startup_volume_on_play(self) -> None:
        """Set the startup volume again once a just-joined receiver plays."""
        due = self._startup_volume_due
        if due is None or self._join_volume is None:
            return
        if time.monotonic() > due:
            self._startup_volume_due = None
            return
        zone = self._zone()
        if zone is None or zone.state != MediaPlayerState.PLAYING:
            return
        self._startup_volume_due = None
        self._cancel_task(self._startup_volume_task)
        self._startup_volume_task = self.hass.async_create_task(
            self._async_reapply_startup_volume()
        )

    async def _async_reapply_startup_volume(self) -> None:
        try:
            await asyncio.sleep(_STARTUP_VOLUME_SETTLE_SEC)
        except asyncio.CancelledError:
            return
        target = self._join_volume
        if target is None:
            return
        states = [self.hass.states.get(e) for e in self._volume_ids()]
        if not any(states):
            return
        levels = [s.attributes.get(ATTR_MEDIA_VOLUME_LEVEL) for s in states if s is not None]
        # A receiver has coarse steps (1/74 on a Sony).
        if all(
            isinstance(level, (int, float)) and abs(level - target) < 0.02
            for level in levels
        ):
            return
        await self._async_apply_volume(target)

    def adopt_existing_activity(self) -> bool:
        """True when this zone is already open and should rejoin the session."""
        if self.is_digital:
            if self._digital_in_sync_group():
                self._digital_seen_in_sync = True
                self._digital_join_pending = False
                return True
            return False
        return _is_on_state(self._zone())

    def _digital_in_sync_group(self) -> bool:
        decoder = self._decoder()
        playback = self._playback()
        zone = self._zone()
        return digital_zone_in_sync_group(
            self._zone_id,
            self._decoder_id,
            self._playback_id,
            list(decoder.attributes.get("group_members") or [])
            if decoder is not None
            else None,
            list(playback.attributes.get("group_members") or [])
            if playback is not None
            else None,
            list(zone.attributes.get("group_members") or [])
            if zone is not None
            else None,
        )

    def _schedule_digital_reconcile(self) -> None:
        """If a confirmed SyncGroup member disappears, drop it from the session."""
        if not self.is_digital or not self.entity_id:
            return
        if not self._session.is_member(self.entity_id):
            return
        if not self._digital_seen_in_sync or self._digital_in_sync_group():
            return
        if self._reconcile_task is not None and not self._reconcile_task.done():
            self._reconcile_task.cancel()
        self._reconcile_task = self.hass.async_create_task(
            self._async_reconcile_digital_steal()
        )

    def _schedule_join_confirm(self) -> None:
        """Drop a digital member whose SyncGroup join never shows up."""
        self._cancel_task(self._join_confirm_task)
        self._join_confirm_task = self.hass.async_create_task(
            self._async_confirm_digital_join()
        )

    def _schedule_amp_external_off(self) -> None:
        """Drop an amp member whose matrix zone was turned off elsewhere."""
        if self.is_digital or not self.entity_id:
            return
        if not self._session.is_member(self.entity_id):
            return
        if not _is_off_state(self._zone()):
            self._cancel_task(self._amp_off_task)
            self._amp_off_task = None
            return
        if self._amp_off_task is not None and not self._amp_off_task.done():
            return
        self._amp_off_task = self.hass.async_create_task(self._async_amp_external_off())

    async def _async_reconcile_digital_steal(self) -> None:
        try:
            await asyncio.sleep(_EXTERNAL_OFF_GRACE_SEC)
        except asyncio.CancelledError:
            return
        if not self.entity_id or not self._session.is_member(self.entity_id):
            return
        if not self._digital_seen_in_sync or self._digital_in_sync_group():
            return
        _LOGGER.info(
            "Digital zone %s left the decoder SyncGroup — removing from session",
            self.entity_id,
        )
        await self._session.async_drop_member(self.entity_id)

    async def _async_confirm_digital_join(self) -> None:
        try:
            await asyncio.sleep(_DIGITAL_JOIN_CONFIRM_SEC)
        except asyncio.CancelledError:
            return
        if self._digital_in_sync_group():
            self._digital_seen_in_sync = True
            self._digital_join_pending = False
            # The receiver has settled on the stream by now; this is the input
            # it reports while playing music (Sony keeps showing the last HDMI).
            self._remember_receiver_source()
            self.async_write_ha_state()
            return
        self._digital_join_pending = False
        if self.entity_id and self._session.is_member(self.entity_id):
            _LOGGER.warning(
                "Digital zone %s never appeared in the SyncGroup — removing from session",
                self.entity_id,
            )
            await self._session.async_drop_member(self.entity_id)
        else:
            self.async_write_ha_state()

    async def _async_amp_external_off(self) -> None:
        try:
            await asyncio.sleep(_EXTERNAL_OFF_GRACE_SEC)
        except asyncio.CancelledError:
            return
        if not self.entity_id or not self._session.is_member(self.entity_id):
            return
        if not _is_off_state(self._zone()):
            return
        _LOGGER.info(
            "Amp zone %s turned off outside the session — removing",
            self.entity_id,
        )
        await self._session.async_drop_member(self.entity_id)

    def _entity_area(self, entity_id: str) -> str | None:
        """Area of an entity: its own, else its device's."""
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        if entry.area_id:
            return entry.area_id
        if entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            if device is not None:
                return device.area_id
        return None

    @callback
    def _adopt_room_area(self) -> None:
        """Default this facade's area to the room it drives (never overrides)."""
        registry = er.async_get(self.hass)
        own = registry.async_get(self.entity_id) if self.entity_id else None
        if own is None or own.area_id:
            return
        candidates = [self._zone_id, *sound_mode_entity_candidates(self._zone_id)]
        area = area_for_facade(
            self._zone_kind,
            self._zone_id,
            {entity_id: self._entity_area(entity_id) for entity_id in candidates},
        )
        if area:
            registry.async_update_entity(own.entity_id, area_id=area)

    async def async_added_to_hass(self) -> None:
        self._input_id = self._resolve_input_entity_id()
        self._adopt_room_area()
        self._session.register(self)
        self.async_on_remove(lambda: self._session.unregister(self))
        self.async_on_remove(
            self._session.async_add_listener(self._handle_session_update)
        )

        @callback
        def _on_change(event: Event) -> None:
            self._note_feed_change(event)
            self._session.async_feed_changed()
            if self.is_digital:
                if self._digital_in_sync_group():
                    self._digital_seen_in_sync = True
                    self._digital_join_pending = False
                if event.data.get("entity_id") == self._zone_id:
                    self._schedule_startup_volume_on_play()
                self._schedule_digital_reconcile()
            else:
                self._schedule_amp_external_off()
            self.async_write_ha_state()

        @callback
        def _on_registry(event: Event) -> None:
            if event.data.get("action") != "update":
                return
            new_id = event.data.get("entity_id")
            old_id = event.data.get("old_entity_id")
            if not old_id:
                changes = event.data.get("changes") or {}
                if isinstance(changes, dict):
                    old_id = changes.get("entity_id")
            if not old_id or not new_id or old_id == new_id:
                return
            if self._session.facade_for_entity(old_id) is self:
                self.hass.async_create_task(self._session.async_rekey(old_id, new_id))

        watched = [self._zone_id, self._decoder_id, self._playback_id]
        if self._input_id not in watched:
            watched.append(self._input_id)
        self.async_on_remove(
            async_track_state_change_event(self.hass, watched, _on_change)
        )

        @callback
        def _on_receiver_change(event: Event) -> None:
            # A receiver room reports the receiver's volume and mute, so its
            # state has to follow the receiver, not only the AirPlay player.
            self.async_write_ha_state()

        receivers = [e for e in self._receiver_watch_ids() if e not in watched]
        if receivers:
            self.async_on_remove(
                async_track_state_change_event(self.hass, receivers, _on_receiver_change)
            )
        self.async_on_remove(
            self.hass.bus.async_listen(EVENT_ENTITY_REGISTRY_UPDATED, _on_registry)
        )
        self.async_on_remove(self._cancel_background_tasks)

    @callback
    def _handle_session_update(self) -> None:
        self.async_write_ha_state()

    def _cancel_background_tasks(self) -> None:
        for task in (
            self._reconcile_task,
            self._join_confirm_task,
            self._amp_off_task,
            self._receiver_off_task,
            self._startup_volume_task,
        ):
            self._cancel_task(task)
        self._startup_volume_task = None
        self._reconcile_task = None
        self._join_confirm_task = None
        self._amp_off_task = None
        self._receiver_off_task = None

    @staticmethod
    def _cancel_task(task: asyncio.Task | None) -> None:
        if task is not None and not task.done():
            task.cancel()

    def _resolve_input_entity_id(self) -> str:
        """WiiM that owns Line In / Network. Falls back to the decoder."""
        registry = er.async_get(self.hass)
        decoder = registry.async_get(self._decoder_id)
        if decoder is None:
            return self._decoder_id
        if decoder.platform == "wiim":
            return self._decoder_id
        native_uid = wiim_native_unique_id(decoder.unique_id)
        if not native_uid:
            return self._decoder_id
        for entry in registry.entities.values():
            if entry.domain != MP_DOMAIN or entry.platform != "wiim":
                continue
            if entry.disabled_by is not None:
                continue
            if (entry.unique_id or "").upper() != native_uid:
                continue
            return entry.entity_id
        return self._decoder_id

    def _input_state(self) -> State | None:
        return self.hass.states.get(self._input_id)

    def _zone(self) -> State | None:
        return self.hass.states.get(self._zone_id)

    def _decoder(self) -> State | None:
        return self.hass.states.get(self._decoder_id)

    def _playback(self) -> State | None:
        return self.hass.states.get(self._playback_id)

    def _transport_id(self) -> str:
        """Entity that owns play/pause/queue (House SyncGroup or decoder)."""
        return self._playback_id

    def _decoder_already_active(self) -> bool:
        """True when the analog feed is already carrying audio."""
        decoder = self._decoder()
        if decoder is None:
            return False
        return decoder.state in (STATE_PLAYING, STATE_PAUSED)

    @callback
    def _note_feed_change(self, event: Event) -> None:
        """Remember when the feed stopped. A pause is not a stop."""
        if event.data.get("entity_id") != self._playback_id:
            return
        old, new = event.data.get("old_state"), event.data.get("new_state")
        if new is None or new.state in (STATE_PLAYING, STATE_PAUSED):
            self._feed_stopped_at = None
        elif old is not None and old.state == STATE_PLAYING:
            self._feed_stopped_at = time.monotonic()

    def feed_carries_music(self) -> bool:
        """The shared feed plays or is paused (a queue worth keeping)."""
        playback = self._playback()
        return playback is not None and playback.state in (STATE_PLAYING, STATE_PAUSED)

    def _feed_is_playing(self) -> bool:
        """True while music plays, and for the gap of a Next or seek."""
        playback = self._playback()
        if playback is not None and playback.state == STATE_PLAYING:
            return True
        return (
            self._feed_stopped_at is not None
            and time.monotonic() - self._feed_stopped_at < _RESTART_SEC
        )

    def _zone_is_active(self) -> bool:
        """Amp: matrix zone on. Digital: in SyncGroup (or briefly optimistic while joining)."""
        if self.is_digital:
            if self._digital_in_sync_group():
                return True
            # Optimistic only after a join call that has not failed yet.
            if (
                self.entity_id
                and self._session.is_member(self.entity_id)
                and self._digital_join_pending
                and not self._digital_seen_in_sync
            ):
                return True
            return False
        return _is_on_state(self._zone())

    def _can_turn_on(self, entity_id: str) -> bool:
        """True unless the player is known to have no turn_on."""
        state = self.hass.states.get(entity_id)
        if state is None:
            return True
        features = int(state.attributes.get("supported_features") or 0)
        return bool(features & MediaPlayerEntityFeature.TURN_ON)

    async def _async_call(
        self,
        service: str,
        entity_id: str,
        data: dict[str, Any] | None = None,
        *,
        critical: bool = True,
    ) -> bool:
        """Call a media_player service. Returns False on soft failure."""
        payload = {ATTR_ENTITY_ID: entity_id, **(data or {})}
        try:
            await self.hass.services.async_call(
                MP_DOMAIN, service, payload, blocking=True
            )
            return True
        except HomeAssistantError as err:
            _LOGGER.warning(
                "%s.%s on %s failed: %s",
                MP_DOMAIN,
                service,
                entity_id,
                err,
            )
            if critical:
                raise
            return False
        except Exception:
            _LOGGER.exception(
                "%s.%s on %s raised unexpectedly", MP_DOMAIN, service, entity_id
            )
            if critical:
                raise
            return False

    def _resolve_sound_mode_entity(self, mode: str | None = None) -> str | None:
        """Prefer Songpal/AVR receiver over MA AirPlay proxy for sound mode.

        None when the receiver lists its modes and the configured one is not
        among them (the call would only fail).
        """
        mode = (self._digital_sound_mode if mode is None else mode) or ""
        lists: dict[str, list[str] | None] = {}
        for entity_id in sound_mode_entity_candidates(self._zone_id):
            state = self.hass.states.get(entity_id)
            if state is None:
                lists[entity_id] = None
            else:
                modes = state.attributes.get("sound_mode_list")
                lists[entity_id] = list(modes) if modes else None
        target = resolve_sound_mode_entity(self._zone_id, mode, lists)
        if target is None:
            _LOGGER.debug(
                "Sound mode %r is not offered for %s — leaving it unchanged",
                mode,
                self._zone_id,
            )
        elif target != self._zone_id:
            _LOGGER.debug(
                "Sound mode %r for %s → %s", mode, self._zone_id, target
            )
        return target

    async def async_power_zone_on(self, *, keep_mute: bool = False) -> bool:
        """Turn amp zone on, or join digital receiver to the WiiM / decoder.

        ``keep_mute`` leaves the mute of an amp zone that is already on alone.
        Returns False when a digital receiver did not join the SyncGroup.
        """
        self._power_on_count += 1
        left, self._left = self._left, None
        if left is not None and time.monotonic() - left[0] > _HANDOVER_SEC:
            if (
                not self.is_digital
                and left[4]
                and left[3] == self._session.generation
            ):
                # Left while the music played on, and it still does (a turntable
                # took the Bar for a while): back at its volume, unmuted.
                left = (left[0], left[1], False, left[3], left[4])
            else:
                left = None
        self._cancel_task(self._receiver_off_task)
        if self.is_digital:
            if self._digital_in_sync_group():
                # Already hearing the decoder: re-joining would only restart the
                # receiver's stream and re-send its sound mode.
                if not self._joined_source_known:
                    self._remember_receiver_source()
                self._digital_seen_in_sync = True
                self._digital_join_pending = False
                return True
            self._digital_seen_in_sync = False
            self._digital_join_pending = False
            self._joined_source_known = False
            # A receiver that is already on (TV, or set by hand) keeps its volume,
            # as an amp zone that is already on does.
            self._join_volume = self._startup_volume
            receiver = self._receiver_entity_id()
            if receiver != self._zone_id:
                receiver_state = self.hass.states.get(receiver)
                level = (
                    receiver_state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)
                    if _is_on_state(receiver_state)
                    else None
                )
                if isinstance(level, (int, float)):
                    self._join_volume = float(level)
            # A Music Assistant AirPlay player has no turn_on (the stream wakes the
            # receiver), so only ask where the zone supports it.
            if self._can_turn_on(self._zone_id):
                await self._async_call(SERVICE_TURN_ON, self._zone_id, critical=False)
            if self._digital_sound_mode:
                sound_target = self._resolve_sound_mode_entity()
                if sound_target is not None:
                    await self._async_call(
                        "select_sound_mode",
                        sound_target,
                        {"sound_mode": self._digital_sound_mode},
                        critical=False,
                    )
            group = self._session.digital_zone_ids(extra=self._zone_id)
            # Join the MA/AirPlay receiver onto the decoder (WiiM) SyncGroup.
            ok = await self._async_call(
                "join",
                self._decoder_id,
                {"group_members": group},
                critical=False,
            )
            if not ok and self._playback_id != self._decoder_id:
                playback_group = [self._decoder_id, *group]
                ok = await self._async_call(
                    "join",
                    self._playback_id,
                    {"group_members": playback_group},
                    critical=False,
                )
            if not ok:
                _LOGGER.warning(
                    "Digital zone %s did not join the SyncGroup", self._zone_id
                )
                return False
            self._digital_join_pending = True
            if left is None and self._join_volume is not None:
                # The AirPlay player sets the Sony's volume once the stream starts,
                # so both get the join volume, now and again when it plays.
                await self._async_apply_volume(self._join_volume)
                self._startup_volume_due = time.monotonic() + _STARTUP_VOLUME_WINDOW_SEC
            self._schedule_join_confirm()
            return True

        # Each call below is a round trip to an amp that may handle one command
        # at a time, so only send what the zone's current state still needs.
        if self._session.power is not None and not _is_on_state(self._zone()):
            # An unpowered amp: power its outlet and wait until it answers.
            await self._session.power.async_ensure_on(self._zone_id)
        if not _is_on_state(self._zone()):
            await self._async_call(SERVICE_TURN_ON, self._zone_id, critical=True)
            self._turned_on_at = time.monotonic()
            keep_mute = left is not None and left[2]
            # Only a zone this call powered up starts at its startup volume; one
            # already on keeps whatever someone set it to.
            if left is not None and left[1] is not None:
                await self._async_call(
                    SERVICE_VOLUME_SET,
                    self._zone_id,
                    {ATTR_MEDIA_VOLUME_LEVEL: left[1]},
                    critical=False,
                )
            else:
                await self._async_apply_startup_volume()
            if keep_mute:
                await self._async_call(
                    SERVICE_VOLUME_MUTE,
                    self._zone_id,
                    {ATTR_MEDIA_VOLUME_MUTED: True},
                    critical=False,
                )
        zone = self._zone()
        if self._source_name and (
            zone is None or zone.attributes.get("source") != self._source_name
        ):
            # Wrong/missing source name must not abort join/play.
            ok = await self._async_call(
                "select_source",
                self._zone_id,
                {"source": self._source_name},
                critical=False,
            )
            if not ok:
                _LOGGER.warning(
                    "Could not select source %r on %s — check amp source_list spelling",
                    self._source_name,
                    self._zone_id,
                )
        if keep_mute:
            return True
        # Dashboard / prior sessions often leave amp zones muted — clear on join.
        zone = self._zone()
        if zone is None or zone.attributes.get(ATTR_MEDIA_VOLUME_MUTED) is not False:
            await self._async_call(
                SERVICE_VOLUME_MUTE,
                self._zone_id,
                {ATTR_MEDIA_VOLUME_MUTED: False},
                critical=False,
            )
        return True

    async def _async_apply_startup_volume(self) -> None:
        if self._startup_volume is None:
            return
        await self._async_apply_volume(self._startup_volume)

    async def _async_apply_volume(self, level: float) -> None:
        for target in self._volume_send_order():
            await self._async_call(
                SERVICE_VOLUME_SET,
                target,
                {ATTR_MEDIA_VOLUME_LEVEL: level},
                critical=False,
            )

    def _receiver_entity_id(self) -> str:
        existing = {
            entity_id
            for entity_id in (self._zone_id, *self._receiver_candidates())
            if self.hass.states.get(entity_id) is not None
        }
        return receiver_power_entity(self._zone_id, existing)

    def _area_of(self, entity_id: str) -> str | None:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return None
        if entry.area_id:
            return entry.area_id
        if entry.device_id:
            device = dr.async_get(self.hass).async_get(entry.device_id)
            return device.area_id if device else None
        return None

    def _receiver_tv_on(self, receiver: str) -> bool:
        """True when a TV in the receiver's area is on."""
        area = self._area_of(receiver)
        if area is None:
            return False
        for state in self.hass.states.async_all(MP_DOMAIN):
            if state.entity_id in (receiver, self._zone_id):
                continue
            if state.attributes.get("device_class") != "tv" or not _is_on_state(state):
                continue
            if self._area_of(state.entity_id) == area:
                return True
        return False

    def _receiver_candidates(self) -> list[str]:
        return [c for c in sound_mode_entity_candidates(self._zone_id) if c != self._zone_id]

    def _receiver_watch_ids(self) -> list[str]:
        """Receivers whose state changes this room's volume and mute."""
        return self._receiver_candidates() if self.is_digital else []

    def _receiver_source(self) -> str | None:
        state = self.hass.states.get(self._receiver_entity_id())
        return state.attributes.get("source") if state else None

    def _remember_receiver_source(self) -> None:
        self._joined_source = self._receiver_source()
        self._joined_source_known = True

    async def _async_power_off_receiver(self) -> None:
        """Turn off a receiver that was playing music, unless someone took it."""
        receiver = self._receiver_entity_id()
        power_on_count = self._power_on_count
        if not self._receiver_still_ours(receiver, power_on_count):
            return
        if self._off_sound_mode:
            target = self._resolve_sound_mode_entity(self._off_sound_mode)
            if target is not None:
                ok = await self._async_call(
                    "select_sound_mode",
                    target,
                    {"sound_mode": self._off_sound_mode},
                    critical=False,
                )
                if ok:
                    # A Sony ignores power off while it is still switching modes.
                    await asyncio.sleep(_RECEIVER_MODE_SETTLE_SEC)
        for attempt in range(_RECEIVER_OFF_ATTEMPTS):
            # Checked again after every wait: the TV or the room may have taken
            # the receiver back in the meantime.
            if not self._receiver_still_ours(receiver, power_on_count):
                return
            await self._async_call(SERVICE_TURN_OFF, receiver, critical=False)
            if await self._async_wait_off(receiver):
                return
            _LOGGER.debug(
                "%s still on after power off (attempt %s)", receiver, attempt + 1
            )
        _LOGGER.warning("%s did not turn off", receiver)

    def _receiver_still_ours(self, receiver: str, power_on_count: int) -> bool:
        """True while the receiver is on, still on the music, and not rejoined."""
        if power_on_count != self._power_on_count:
            # The room was turned back on.
            return False
        state = self.hass.states.get(receiver)
        if state is None or not _is_on_state(state):
            return False
        if self._receiver_tv_on(receiver):
            # A TV took the receiver, even on the input the music used (a Sony
            # that plays AirPlay and the TV's eARC on one input).
            _LOGGER.debug("%s: the TV in its room is on, leaving it on", receiver)
            return False
        source = state.attributes.get("source")
        if self._joined_source_known:
            if source != self._joined_source:
                _LOGGER.debug(
                    "%s is on %r (joined on %r) — leaving it on",
                    receiver,
                    source,
                    self._joined_source,
                )
                return False
        elif source is not None:
            # Unknown history (e.g. after a restart) and on a named input: it may
            # be the TV, so leave it alone.
            return False
        return True

    async def _async_wait_off(self, entity_id: str) -> bool:
        """Wait for an entity to report off; False if it is still on."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _RECEIVER_OFF_CONFIRM_SEC
        while True:
            state = self.hass.states.get(entity_id)
            if state is None or not _is_on_state(state):
                return True
            if loop.time() >= deadline:
                return False
            await asyncio.sleep(0.5)

    async def _async_power_off_receiver_later(self) -> None:
        await asyncio.sleep(_RECEIVER_OFF_DELAY_SEC)
        power_on_count = self._power_on_count
        await self._async_power_off_receiver()
        if power_on_count == self._power_on_count:
            self._forget_receiver_source()

    def _forget_receiver_source(self) -> None:
        self._joined_source_known = False
        self._joined_source = None

    async def async_power_zone_off(self, *, others_playing: bool = False) -> None:
        """Turn amp zone off, or unjoin digital receiver from the SyncGroup.

        ``others_playing`` says the session goes on without this room, so it may
        be about to come back (see _HANDOVER_SEC).
        """
        zone = self._zone()
        if _is_on_state(zone):
            self._left = (
                time.monotonic(),
                zone.attributes.get(ATTR_MEDIA_VOLUME_LEVEL),
                zone.attributes.get(ATTR_MEDIA_VOLUME_MUTED) is True,
                self._session.generation,
                others_playing,
            )
        if self.is_digital:
            # A receiver that left while the music plays on was taken (TV).
            was_playing = self._digital_in_sync_group() or (
                self._digital_seen_in_sync and not self._decoder_already_active()
            )
            self._digital_seen_in_sync = False
            self._startup_volume_due = None
            self._cancel_task(self._startup_volume_task)
            self._startup_volume_task = None
            self._cancel_task(self._receiver_off_task)
            await self._async_call("unjoin", self._zone_id, critical=False)
            if self._power_off and was_playing:
                if others_playing:
                    self._receiver_off_task = self.hass.async_create_background_task(
                        self._async_power_off_receiver_later(),
                        f"{DOMAIN} receiver off {self._zone_id}",
                    )
                    return
                power_on_count = self._power_on_count
                await self._async_power_off_receiver()
                if power_on_count != self._power_on_count:
                    # The room came back while the receiver was being turned off.
                    return
            self._forget_receiver_source()
            return
        await self._async_call(SERVICE_TURN_OFF, self._zone_id, critical=False)

    @property
    def available(self) -> bool:
        zone = self._zone()
        decoder = self._decoder()
        zone_ok = zone is not None and zone.state != STATE_UNAVAILABLE
        if (
            not zone_ok
            and not self.is_digital
            and self._session.power is not None
            and self._session.power.amp_resting()
        ):
            # The amp is powered down on purpose (or starting): the room is off,
            # and turning it on powers the amp.
            zone_ok = True
        return zone_ok and decoder is not None and decoder.state != STATE_UNAVAILABLE

    @property
    def group_members(self) -> list[str]:
        if not self.entity_id:
            return []
        return self._session.group_members_for(self.entity_id)

    @property
    def state(self) -> MediaPlayerState | None:
        if not self._zone_is_active():
            return MediaPlayerState.OFF
        playback = self._playback()
        if playback is not None and playback.state != STATE_UNAVAILABLE:
            mapped = _map_state(playback.state)
            if mapped is not None:
                return mapped
        decoder = self._decoder()
        if decoder is None:
            return MediaPlayerState.ON
        return _map_state(decoder.state) or MediaPlayerState.ON

    @property
    def supported_features(self) -> MediaPlayerEntityFeature:
        features = (
            MediaPlayerEntityFeature.TURN_ON
            | MediaPlayerEntityFeature.TURN_OFF
            | MediaPlayerEntityFeature.VOLUME_SET
            | MediaPlayerEntityFeature.VOLUME_MUTE
            | MediaPlayerEntityFeature.PLAY
            | MediaPlayerEntityFeature.PAUSE
            | MediaPlayerEntityFeature.STOP
            | MediaPlayerEntityFeature.NEXT_TRACK
            | MediaPlayerEntityFeature.PREVIOUS_TRACK
            | MediaPlayerEntityFeature.PLAY_MEDIA
            | MediaPlayerEntityFeature.GROUPING
        )
        decoder = self._decoder()
        if decoder is not None:
            raw = decoder.attributes.get("supported_features")
            if isinstance(raw, int):
                features |= MediaPlayerEntityFeature(raw) & _PASSTHROUGH_FEATURES
        if self.source_list:
            features |= MediaPlayerEntityFeature.SELECT_SOURCE
        return features

    @property
    def source_list(self) -> list[str] | None:
        """Hardware inputs on the WiiM (Line In, Network, …)."""
        state = self._input_state()
        if state is None:
            return None
        raw = state.attributes.get("source_list") or []
        if not isinstance(raw, list):
            return None
        names = [item for item in raw if isinstance(item, str) and item.strip()]
        return names or None

    @property
    def source(self) -> str | None:
        state = self._input_state()
        if state is None:
            return None
        current = state.attributes.get("source")
        return current if isinstance(current, str) and current else None

    async def async_select_source(self, source: str) -> None:
        """Switch the WiiM hardware input (shared by every room on this feed)."""
        await self._async_call(
            "select_source",
            self._input_id,
            {"source": source},
        )

    def _volume_ids(self) -> list[str]:
        """Where volume and mute go: an amp zone, or a receiver room's receiver.

        The AirPlay player of a receiver only scales its own stream; the
        receiver's volume is what the room hears.
        """
        if not self.is_digital:
            return [self._zone_id]
        receiver = self._receiver_entity_id()
        return [self._zone_id] if receiver == self._zone_id else [receiver, self._zone_id]

    def _volume_send_order(self) -> list[str]:
        """Volume targets in send order: the receiver last."""
        # The AirPlay player sets the Sony from its own whole-percent volume (11 %
        # gives 9/74, not 8), so the receiver's exact level has to come last or
        # a one-step change down is undone.
        return list(reversed(self._volume_ids()))

    def _volume_state(self) -> State | None:
        return self.hass.states.get(self._volume_ids()[0])

    @property
    def volume_level(self) -> float | None:
        state = self._volume_state()
        if state is None:
            return None
        return state.attributes.get(ATTR_MEDIA_VOLUME_LEVEL)

    @property
    def is_volume_muted(self) -> bool | None:
        state = self._volume_state()
        if state is None:
            return None
        return state.attributes.get(ATTR_MEDIA_VOLUME_MUTED)

    def _idle_receiver(self) -> bool:
        """A receiver room that is not in the music.

        Its volume and mute belong to whatever else uses the receiver (TV,
        another input), so the facade must not change them.
        """
        return self.is_digital and not (
            self.entity_id and self._session.is_member(self.entity_id)
        )

    async def async_set_volume_level(self, volume: float) -> None:
        if self._idle_receiver():
            _LOGGER.debug("%s is not playing music — ignoring volume", self.entity_id)
            return
        if self._startup_volume_due is not None:
            # A volume set while the room is still starting wins over the
            # startup volume that is re-applied once the receiver plays.
            self._join_volume = float(volume)
        main = self._volume_ids()[0]
        for target in self._volume_send_order():
            await self._async_call(
                SERVICE_VOLUME_SET,
                target,
                {ATTR_MEDIA_VOLUME_LEVEL: volume},
                critical=target == main,
            )

    async def async_mute_volume(self, mute: bool) -> None:
        if self._idle_receiver():
            _LOGGER.debug("%s is not playing music — ignoring mute", self.entity_id)
            return
        await self._async_call(
            SERVICE_VOLUME_MUTE, self._volume_ids()[0], {ATTR_MEDIA_VOLUME_MUTED: mute}
        )

    async def async_join_players(self, group_members: list[str]) -> None:
        """Add rooms to this session (this player is the leader)."""
        if not self.entity_id:
            return
        await self._session.async_join(self.entity_id, list(group_members or []))

    async def _is_cascade_leave(self) -> bool:
        """Music Assistant leaving this room only because the lead room left.

        Only while the music is the decoder's own queue (no room's queue is in the
        stream), and only for a call made by Home Assistant itself (the Supervisor
        user that Music Assistant connects with), never by a person.
        """
        if not self.entity_id or self.entity_id in self._session.leaving:
            return False
        lead = self._session.lead_room_left(self.entity_id, _CASCADE_LEAVE_SEC)
        if lead is None or not self.feed_carries_music():
            return False
        if any(f"/{lead}/" in url for url in self.feed_urls()):
            # The lead room's own queue: Music Assistant's hand-over handles it.
            return False
        context = self._context
        if context is None or context.user_id is None:
            return False
        user = await self.hass.auth.async_get_user(context.user_id)
        return user is not None and user.system_generated

    async def async_unjoin_player(self) -> None:
        """Leave the session — zone off (Composer: remove room)."""
        if not self.entity_id:
            return
        if await self._is_cascade_leave():
            _LOGGER.info(
                "Ignoring Music Assistant's leave of %s: the lead room left and the "
                "music plays on from the decoder's own queue",
                self.entity_id,
            )
            return
        leaving = self._session.leaving
        # A leave that Music Assistant sends back during a hand-over is nested.
        outermost = self.entity_id not in leaving
        leaving.add(self.entity_id)
        try:
            if self._ma_hand_over_target() is not None:
                # Let the other rooms of the same turn_off call mark themselves.
                await asyncio.sleep(_LEAVE_SETTLE_SEC)
            if await self._async_ma_hand_over():
                if (
                    not self._session.is_member(self.entity_id)
                    and not self._zone_is_active()
                ):
                    # Music Assistant already turned the room off while handing over.
                    return
            await self._session.async_unjoin(self.entity_id)
        finally:
            if outermost:
                leaving.discard(self.entity_id)

    def _ma_entity_id(self, facade_id: str | None = None) -> str | None:
        """Music Assistant's player for a facade (its unique id is the facade)."""
        facade_id = facade_id or self.entity_id
        for entry in er.async_get(self.hass).entities.values():
            if (
                entry.platform == "music_assistant"
                and entry.domain == MP_DOMAIN
                and entry.unique_id == facade_id
            ):
                return entry.entity_id
        return None

    def _ma_hand_over_target(self) -> str | None:
        """Music Assistant player to ungroup before this lead room leaves.

        Music Assistant owns the lead room's queue: the room leaving here would
        stop the music in every room. Ungrouping it in Music Assistant first makes
        Music Assistant move the queue to a remaining room and play on there.
        Only while the feed still plays this room's queue, so a leave that Music
        Assistant itself sends during its hand-over is not sent back to it.
        """
        if self._handing_over or not self.entity_id:
            return None
        session = self._session
        if not session.is_leader(self.entity_id):
            return None
        if not any(
            m != self.entity_id and m not in session.leaving for m in session.members
        ):
            # No room stays to take the queue (also when the others leave too).
            return None
        if not self.feed_carries_music():
            return None
        if not any(f"/{self.entity_id}/" in url for url in self.feed_urls()):
            return None
        ma_id = self._ma_entity_id()
        state = self.hass.states.get(ma_id) if ma_id else None
        if state is None:
            return None
        members = list(state.attributes.get("group_members") or [])
        if len(members) < 2 or members[0] != ma_id:
            return None
        return ma_id

    async def _async_ma_hand_over(self) -> bool:
        """Let Music Assistant move the queue of this lead room. True if asked."""
        ma_id = self._ma_hand_over_target()
        if ma_id is None:
            return False
        _LOGGER.info(
            "Lead room %s leaves; Music Assistant hands its queue to another room",
            self.entity_id,
        )
        self._handing_over = True
        # Rooms that are leaving too (or already left) leave Music Assistant's
        # group first, or Music Assistant would move the queue to them and turn
        # them back on.
        group = list(
            (self.hass.states.get(ma_id).attributes.get("group_members") or [])
        )
        registry = er.async_get(self.hass)
        staying = set(self._session.members) - self._session.leaving
        going = []
        for other_ma in group:
            if other_ma == ma_id:
                continue
            entry = registry.async_get(other_ma)
            if (
                entry is not None
                and entry.unique_id in self._session._facades
                and entry.unique_id not in staying
            ):
                going.append(other_ma)
        try:
            async with asyncio.timeout(_MA_HANDOVER_TIMEOUT_SEC):
                for other_ma in going:
                    await self.hass.services.async_call(
                        MP_DOMAIN, "unjoin", {ATTR_ENTITY_ID: other_ma}, blocking=True
                    )
                await self.hass.services.async_call(
                    MP_DOMAIN, "unjoin", {ATTR_ENTITY_ID: ma_id}, blocking=True
                )
        except TimeoutError:
            _LOGGER.warning(
                "Music Assistant did not hand over %s within %ss; the room leaves anyway",
                ma_id,
                _MA_HANDOVER_TIMEOUT_SEC,
            )
        except Exception:  # noqa: BLE001 - the room still leaves
            _LOGGER.exception("Music Assistant could not hand over %s", ma_id)
        finally:
            self._handing_over = False
        return True

    async def async_turn_on(self) -> None:
        """Power zone on; join existing session or start a solo session."""
        if not self.entity_id:
            return
        await self._session.async_turn_on(self.entity_id)

    async def async_turn_off(self) -> None:
        """Leave session / power zone off."""
        await self.async_unjoin_player()

    async def async_media_play(self) -> None:
        if self.entity_id:
            await self._session.async_ensure_leader(self.entity_id)
        await self._async_call(SERVICE_MEDIA_PLAY, self._transport_id())

    async def async_media_pause(self) -> None:
        await self._async_call(SERVICE_MEDIA_PAUSE, self._transport_id())

    async def async_media_stop(self) -> None:
        """Stop the shared queue (playback target).

        Leaving a room is turn_off / unjoin — not media_stop.
        """
        if self.entity_id and self._session.is_late_stop(self.entity_id):
            _LOGGER.info(
                "Ignoring stop of %s — its music moved to another room", self.entity_id
            )
            return
        target = self._transport_id()
        stopped = await self._async_call(
            SERVICE_MEDIA_STOP, target, critical=False
        )
        if not stopped:
            # Some streamers (incl. older LinkPlay) reject stop — pause is enough.
            await self._async_call(
                SERVICE_MEDIA_PAUSE, target, critical=False
            )

    async def async_stop_feed_nobody_hears(self) -> None:
        """Stop the feed when the last room has left and it still plays.

        Without this the WiiM streams on to no room until it gives up by itself.
        """
        playback = self._playback()
        if playback is None or playback.state not in (STATE_PLAYING, "buffering"):
            return
        _LOGGER.info("Last room left — stopping %s", self._playback_id)
        stopped = await self._async_call(
            SERVICE_MEDIA_STOP, self._playback_id, critical=False
        )
        if not stopped:
            await self._async_call(
                SERVICE_MEDIA_PAUSE, self._playback_id, critical=False
            )

    async def async_media_next_track(self) -> None:
        await self._async_call(SERVICE_MEDIA_NEXT_TRACK, self._transport_id())

    async def async_media_previous_track(self) -> None:
        await self._async_call(SERVICE_MEDIA_PREVIOUS_TRACK, self._transport_id())

    async def async_media_seek(self, position: float) -> None:
        await self._async_call(
            SERVICE_MEDIA_SEEK, self._transport_id(), {"seek_position": position}
        )

    async def async_play_media(
        self, media_type: MediaType | str, media_id: str, **kwargs: Any
    ) -> None:
        """Start/queue on playback target; this facade becomes session leader.

        If the WiiM is already playing (e.g. MA House SyncGroup owns the queue),
        only open this amp zone — do not yank the stream with a second play_media.
        """
        if not media_id:
            raise HomeAssistantError("play_media requires a media_content_id")

        if self.entity_id:
            # Next and seek arrive here too: they must not unmute the room.
            await self._session.async_ensure_leader(
                self.entity_id, keep_mute=self._feed_is_playing()
            )
            self._session.async_note_play(self.entity_id)

        # Soft-attach when the feed is already on this exact item (e.g. House
        # SyncGroup owns the queue and MA retargets a facade). New media always
        # goes to the playback target so Sonys stay in the group.
        current_id = self._playback_attr("media_content_id")
        if (
            self._decoder_already_active()
            and current_id
            and str(current_id) == str(media_id)
        ):
            _LOGGER.info(
                "play_media attach-only on %s (already playing %s)",
                self.entity_id,
                _short_media_id(str(media_id)),
            )
            return

        # Wake the streamer — some WiiM/LinkPlay entities ignore play_media while off.
        # Only where it has turn_on (Music Assistant's players do not).
        for streamer in dict.fromkeys((self._decoder_id, self._playback_id)):
            if self._can_turn_on(streamer):
                await self._async_call(SERVICE_TURN_ON, streamer, critical=False)

        # Music Assistant HA players always send an HTTP URL with type "music".
        # Do not forward Cast-style `extra` / enqueue — many streamers reject them.
        content_type: MediaType | str = media_type or MediaType.MUSIC
        if isinstance(media_id, str) and media_id.startswith(("http://", "https://")):
            content_type = MediaType.MUSIC

        target = self._transport_id()
        data: dict[str, Any] = {
            "media_content_type": content_type,
            "media_content_id": media_id,
        }
        _LOGGER.info(
            "play_media → %s type=%s id=%s",
            target,
            content_type,
            _short_media_id(str(media_id)),
        )
        try:
            await self._async_call("play_media", target, data, critical=True)
        except Exception as err:
            # Usually the streamer not confirming the feed in time (Music Assistant
            # AirPlay); the caller sees the error and may retry. A traceback here
            # only made a recovered retry look like a setup problem.
            _LOGGER.warning("play_media on %s failed: %s", target, err or type(err).__name__)
            raise

    def _playback_attr(self, key: str) -> Any:
        playback = self._playback()
        if playback is not None and key in playback.attributes:
            return playback.attributes.get(key)
        decoder = self._decoder()
        if decoder is None:
            return None
        return decoder.attributes.get(key)

    def _session_media_attr(self, key: str) -> Any:
        """Media metadata only when this zone is on (hearing the feed)."""
        if not self._zone_is_active():
            return None
        return self._playback_attr(key)

    @property
    def media_content_type(self) -> MediaType | str | None:
        return self._session_media_attr("media_content_type")

    @property
    def media_content_id(self) -> str | None:
        return self._session_media_attr("media_content_id")

    @property
    def media_title(self) -> str | None:
        return self._session_media_attr("media_title")

    @property
    def media_artist(self) -> str | None:
        return self._session_media_attr("media_artist")

    @property
    def media_album_name(self) -> str | None:
        return self._session_media_attr("media_album_name")

    @property
    def media_image_url(self) -> str | None:
        if not self._zone_is_active():
            return None
        playback = self._playback()
        if playback is not None:
            url = playback.attributes.get("entity_picture") or playback.attributes.get(
                "media_image_url"
            )
            if url:
                return url
        decoder = self._decoder()
        if decoder is None:
            return None
        return decoder.attributes.get("entity_picture") or decoder.attributes.get(
            "media_image_url"
        )

    @property
    def media_duration(self) -> int | None:
        return self._session_media_attr("media_duration")

    @property
    def media_position(self) -> int | None:
        return self._session_media_attr("media_position")

    @property
    def media_position_updated_at(self):
        return self._session_media_attr("media_position_updated_at")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        attrs: dict[str, Any] = {
            "zone_entity_id": self._zone_id,
            "decoder_entity_id": self._decoder_id,
            "playback_entity_id": self._playback_id,
            "input_entity_id": self._input_id,
            "zone_kind": self._zone_kind,
            "on_source": self._source_name,
            "digital_sound_mode": self._digital_sound_mode,
            "session_leader": self._session.leader_id,
            "session_members": self._session.members,
        }
        return attrs
