"""Constants for Music Assistant Amp Zone Player."""

DOMAIN = "amp_zone_player"
PLATFORMS = ["media_player"]

CONF_DECODER = "decoder"
CONF_ZONES = "zones"
# MA / AirPlay / Cast players (e.g. Sony AVRs) that join the decoder digitally.
CONF_DIGITAL_ZONES = "digital_zones"
# Optional sound mode applied when a digital zone joins (exact AVR/MA string).
CONF_DIGITAL_SOUND_MODE = "digital_sound_mode"
# Optional per-receiver override: {digital zone entity_id: sound mode}.
CONF_DIGITAL_SOUND_MODES = "digital_sound_modes"
# Optional per-zone startup volume: {zone entity_id: percent 1-100}, set when
# the facade powers a zone on (amp) or joins it (receiver).
CONF_STARTUP_VOLUMES = "startup_volumes"
# Turn a receiver off when its room is turned off (not when TV takes it), and
# the sound mode to leave it in for the next TV session.
CONF_DIGITAL_POWER_OFF = "digital_power_off"
CONF_DIGITAL_OFF_SOUND_MODE = "digital_off_sound_mode"
CONF_SOURCE = "source"
CONF_NAME_PREFIX = "name_prefix"
# Optional MA SyncGroup (or other player) that owns the queue when Sonys join.
CONF_PLAYBACK = "playback"
# Optional switch that powers the amp (a smart plug / power-strip channel): turned
# on when an amp zone is needed, off once every amp zone has been off this long.
CONF_AMP_POWER = "amp_power"
CONF_AMP_POWER_OFF_DELAY = "amp_power_off_delay"  # minutes
DEFAULT_AMP_POWER_OFF_DELAY = 15

DEFAULT_NAME_PREFIX = ""

ZONE_KIND_AMP = "amp"
ZONE_KIND_DIGITAL = "digital"
