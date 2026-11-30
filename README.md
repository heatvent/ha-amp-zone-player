# Music Assistant Amp Zone Player

[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub release](https://img.shields.io/github/v/release/heatvent/ha-amp-zone-player)](https://github.com/heatvent/ha-amp-zone-player/releases)
[![HA](https://img.shields.io/badge/Home%20Assistant-2025.12%2B-blue.svg)](https://www.home-assistant.io/)

**GitHub:** [github.com/heatvent/ha-amp-zone-player](https://github.com/heatvent/ha-amp-zone-player)

Use **[Music Assistant](https://www.music-assistant.io/)** with a matrix amp the way Control4 Composer works: play from one room, add other rooms to the session, and control volume per room — without pretending each zone can decode audio.

A streamer (WiiM, etc.) stays the only device that feeds the amp. Amp zones only turn on/off, select an input, and change volume on that shared analog feed.

Optional **digital receiver** zones (Sony AVRs, etc.) appear in the **same** Music Assistant group list as amp rooms. Joining them syncs those players to the WiiM in the background — one Composer-style session for ceilings and receivers.

This integration does **not** speak amplifier UDP. It bridges existing Home Assistant `media_player` entities so Music Assistant (and dashboards / automations) can drive them through the **Home Assistant Media Players** provider.

| Role | What you configure | Used for |
|---|---|---|
| **Amp zone** | Matrix zone `media_player` (e.g. [Control4 Audio](https://github.com/heatvent/ha-c4-audio) speaker zones) | On / off, volume, mute, optional source |
| **Digital zone** | MA / AirPlay / Cast player (e.g. Theater STR, Living Room STR) | Same group UI; join/unjoin syncs to the WiiM |
| **Decoder** | Streamer `media_player` — prefer the **Music Assistant** WiiM (`wiim_pro_ma_decoder`) | Analog feed + SyncGroup leader for receivers |
| **Playback (optional)** | MA SyncGroup / other queue player | Play / pause / stop / next when you want a dedicated queue owner |

Recommended entity ids (rename in HA if needed): native WiiM integration → `media_player.wiim_pro`; MA WiiM used as decoder → `media_player.wiim_pro_ma_decoder`. Facades use short room names (`bar_speakers`, `theater_speakers`).

---

## How it works

```text
  Music Assistant · dashboards · automations · voice
                      │
                      ▼
        ┌─────────────────────────────────────┐
        │  Facade players (this integration)  │
        │  Leader + joined amp + digital rooms│
        │  Volume / join / unjoin per room    │
        └───────────────┬─────────────────────┘
           ┌────────────┼────────────┐
           ▼            ▼            ▼
      Amp zones    Digital zones   Playback target
      on / off     join WiiM       (SyncGroup if set,
      volume       SyncGroup        else decoder/WiiM)
      select_source    │                 │
           │           │                 ▼
           │           └──────────► Decoder (WiiM)
           └──────────────────────► analog → amp input
```

**Two backends, one group list:**

1. **Amp session (this integration)** — HA `join` / `unjoin` among facade players. Amp facades power matrix zones; **digital** facades join/unjoin the WiiM SyncGroup behind the scenes.
2. **Optional SyncGroup playback target** — If set, facade Play/pause drives that queue player; otherwise play goes to the decoder.

```text
You play on Bar Speakers (facade)
        │
        ├─► Amp session: Bar is leader; zone on; source selected
        ├─► Group members → Kitchen (amp on) + Theater Speakers facade
        │         └─► digital: join Theater STR to WiiM SyncGroup
        └─► Queue: playback target or decoder (MA WiiM)
                    ├─ WiiM (analog → amp → Bar / Kitchen / …)
                    └─ Sonys (digital sync with WiiM)
```

---

## Composer-style amp sessions

| You do this | What happens |
|---|---|
| Play on **Bar Speakers** | Bar becomes session **leader**; that zone turns on; queue goes to the playback target |
| **Group / members** → add Kitchen + Patio | Those **amp** zones turn on and join the session (`group_members` merges — does not replace) |
| **Group / members** → add Theater Speakers facade | Receiver joins the WiiM SyncGroup; volume on that facade controls the Sony |
| Volume on Kitchen | Kitchen amp zone volume only |
| Remove / power off Patio or Theater facade | That room leaves; queue keeps playing if other rooms remain |
| TV / Control4 steals a Sony from the SyncGroup | That digital facade is dropped from the Amp session automatically (membership matches reality) |
| Control4 turns an amp zone off | That facade leaves the session after a short delay |
| **Source** on a facade | Switches the WiiM input (Line In, Network, and the rest of its source list). Every room on this feed hears that input |
| **Stop** on a facade | Stops (or pauses) the **playback** target (whole queue) |

**Do not** put amp facades in a Music Assistant SyncGroup with each other. Use HA **group / members** (join) on the facades. Digital receiver facades belong in that same list — not as raw Sonys mixed into an amp-only SyncGroup.

---

## Features

- Composer-style sessions via HA `media_player.join` / `unjoin` and `group_members`
- Shared queue on decoder or optional SyncGroup playback target
- **Digital receiver zones** — MA/AirPlay/Cast players in the same group list; join syncs them to the WiiM
- **SyncGroup steal reconcile** — if a digital receiver leaves the WiiM SyncGroup (TV/Control4, etc.), its facade leaves the Amp session
- **Amp zone turned off elsewhere** — the facade leaves the session, so Music Assistant membership matches the matrix
- **WiiM input** — facade source list follows the native WiiM (Line In, Network, …) when the decoder is the Music Assistant player
- After a restart, zones that are already on (and receivers still in the SyncGroup) come back as session members
- Optional `select_source` when an amp zone turns on (exact name from the zone `source_list`)
- Optional sound mode when a digital zone joins — applied to a Songpal/AVR `*_receiver` sibling when the MA AirPlay/Cast player has no `sound_mode_list`
- Optional: turn a receiver off (after setting a movie sound mode) when its room is turned off for music; a receiver taken over by TV or another input stays on, including while a TV in the receiver's area is on
- Optional startup volume per zone (amp zones and receivers), set only when the zone is turned on for music. A receiver that is already on (for TV) keeps its volume, and a room that comes back to music that played on without it gets the volume it left at
- Per-zone volume (a receiver room's volume is the receiver's); leaving a room does not stop the queue for others. Turning off the lead room, here or in Music Assistant, keeps the other rooms playing: Music Assistant moves the queue to one of them
- Short facade names (`Bar Speakers`, `Theater Speakers`) from amp / receiver labels
- Zone picker: Control4 Audio **speaker** zones, plus matrix zones from Monoprice, Russound, Yamaha, Onkyo, Denon, etc.
- Services to turn all zones on/off for an entry
- Diagnostics download + repair if the configured source is missing from every zone `source_list`
- UI config (no YAML)

---

## Requirements

| Need | Example |
|---|---|
| Home Assistant | **2025.12** or newer |
| Music Assistant | With **Home Assistant Media Players** provider (typical use) |
| Decoder | WiiM Pro (or Cast / DLNA / LinkPlay / similar) that can `play_media` a URL |
| Amp zones | [Control4 Audio](https://github.com/heatvent/ha-c4-audio) speaker zones, or other supported matrix zone players |

Amp UDP / chassis control stays in [ha-c4-audio](https://github.com/heatvent/ha-c4-audio) (or your amp integration).

---

## Install (HACS)

1. **HACS → Integrations → ⋮ → Custom repositories**
2. Repository: `https://github.com/heatvent/ha-amp-zone-player`
3. Category: **Integration**
4. Download **Music Assistant Amp Zone Player**
5. **Restart** Home Assistant
6. **Settings → Devices & Services → Add Integration → Music Assistant Amp Zone Player**

HACS tracks **GitHub Releases** only (`hide_default_branch`). After a release, use **⋮ → Update information** if the update is slow to appear.

Custom-integration icons may show as “icon not available” in the HACS list until HACS picks up local brand assets; the icon still appears under **Settings → Devices & services** on HA 2026.3+.

### Manual

Copy `custom_components/amp_zone_player` into `config/custom_components/`, restart, then add the integration.

---

## Setup

1. **Decoder** — Prefer the **Music Assistant** WiiM player (`media_player.wiim_pro_ma_decoder`). Needed for digital join. Analog out still feeds the amp. Keep the native WiiM entity as `media_player.wiim_pro` (do not use it as Decoder when you have digital zones).
2. **Amp zones** — matrix room players (Control4 Audio names must include “Speakers”; bare Amp/Switch players are hidden)
3. **Digital receivers (optional)** — MA players for Sonys / other syncable endpoints (e.g. `Theater STR`, `Living Room STR`)
4. **Digital sound mode (optional)** — exact `sound_mode` string (e.g. `Multi Stereo`). Applied to `media_player.<room>_receiver` when the digital MA player is `media_player.<room>_str`
5. **Queue / SyncGroup player (optional)** — leave empty unless you want a dedicated SyncGroup as the queue owner
6. **Amp input / source** — plain-text name from the amp zone source list (e.g. `WiiM Pro`), or **None**
7. **Name prefix** — usually blank
8. **Hub name** — optional (blank → `Amp zones`); does not prefix player names

In **Configure**, after the main page come **Sound mode per receiver** (when you have digital zones) and **Startup volume per zone**. Leave a zone's volume blank to keep the volume it has.

Facades start as `Bar Speakers` / `Theater Speakers` (`media_player.bar_speakers`, `media_player.theater_speakers` when those ids are free). Renames you make in the Home Assistant UI are kept across restarts. Hide raw C4 zones, native WiiM, and raw Sonys in the HA UI if you only want facades; do **not** disable the decoder or digital backends — facades still need them.

Reconfigure anytime: integration → **Configure** (updates decoder/zones; after renaming the decoder entity, Configure again so the entry points at the new id).

---

## Music Assistant

### Amp rooms only

1. Player providers → **Home Assistant Media Players** → select the **facades only** (e.g. all `*_speakers` from this integration)  
2. Do not expose raw WiiM, raw C4 amp zones, or raw Sonys here  
3. Select a facade → play → use **group / members** to add other facades  
4. Do **not** put amp facades in a SyncGroup with each other  
5. If audio cuts out mid-stream, try the facade’s **HTTP Profile** in MA player settings  

### WiiM + Sony (or other) digital zones

Amp ceilings and digitally synced receivers can share **one** MA group list.

1. Amp Zone Player → **Configure**
2. Keep amp zones as today
3. **Digital receivers** = Theater STR / Living Room STR (MA players for the Sonys)
4. **Decoder** = Music Assistant WiiM (`media_player.wiim_pro_ma_decoder`) so join/sync works
5. Optional sound mode (only if the player exposes `select_sound_mode`)
6. Expose the new facades to MA (same as amp facades) — e.g. `Theater Speakers`, `Living Room Speakers`

**Day-to-day in MA:** Select **Bar Speakers** → Group members → check **Theater Speakers** (facade). Background: Amp Zone Player joins that Sony to the WiiM. Amp rooms still only power the matrix.

Hide raw Sonys / SyncGroups / native WiiM in MA if you only want facades.

### WiiM + Sony SyncGroups (optional)

Use only if you still want a dedicated SyncGroup play target. With digital zones above, SyncGroups are optional.

1. In MA: **Settings → Players → Add group player** → **native Sync Group** (not Universal)  
2. Create one or more groups that all include the **WiiM**, for example:  
   - WiiM + Theater Sony  
   - WiiM + Living Room Sony  
   - WiiM + both Sonys  
3. Play **one** of those groups at a time (shared WiiM)  
4. On each Sony: **Stereo / Direct** (or Pure Direct); tune **Static playback delay** if a room echoes  
5. Hide the raw WiiM and Sonys in the MA UI if you only want the SyncGroups + facades visible (**Hide**, do not disable)  
6. Expose the SyncGroup(s) you care about to Home Assistant  
7. Optional: Amp Zone Player → **Configure** → **Queue / SyncGroup player** = your default group (e.g. `media_player.house`)  

**Day-to-day**

| Goal | Do this |
|---|---|
| Amp rooms only | Play a facade; join other facades. Leave SyncGroups / Sonys off. |
| Sonys + optional amp | Play a facade or SyncGroup. Join amp facades + digital receiver facades in the same group list. |
| New track from a facade with playback set | Play on the facade — queue goes to the SyncGroup; Sonys stay in sync. |

Do **not** press Play on a facade *and* on the SyncGroup for the same listen if that would double-drive the WiiM. With **Queue / SyncGroup player** set, facade Play is enough.

HA join example (amp zones only):

```yaml
action: media_player.join
target:
  entity_id: media_player.bar_speakers
data:
  group_members:
    - media_player.kitchen_speakers
    - media_player.patio_speakers
```

---

## Behavior

| Action | Result |
|---|---|
| **Play / play_media** | Facade becomes leader; zone on; queue on **playback** target (SyncGroup if set, else decoder). If that exact item is already playing, the zone only attaches (no second `play_media`). |
| **Join** | Member zones on; listed in `group_members` (merge) |
| **Unjoin / Off** | That zone off; leaves session; queue keeps playing if others remain |
| **Stop** | Stops (or pauses) the **playback** target |
| **Volume / Mute** | That zone only. A muted room stays muted on Next, seek, or new media while music is playing; Play after a pause or stop unmutes it |
| **Source** | WiiM hardware input (shared). Line In plays the analog input through the rooms that are on |
| **Pause / Next / Seek** | Playback target (shared) |

### Amp power on demand (optional)

If the amp is plugged into a switchable outlet (a smart plug or a power-strip channel in Home Assistant), set **Amp power switch** in the integration's options. Then:

- **Music needs an amp zone and the amp is unpowered:** the outlet is turned on, and the zone waits until the amp's integration reports it again before turning on. A Control4 amp takes about 45 seconds, so the first start after the amp was off is that much slower.
- **Every amp zone has been off for the delay** (**Turn the amp power off after…**, 15 minutes by default): the outlet is turned off.
- Receivers (digital zones) are not affected.

An unpowered amp's zones may keep reading "off" for a while before they turn unavailable, so only a fresh zone state after the outlet came on counts as ready. Don't switch the outlet from other automations; leave it to this. Anything else that drives the amp directly (for example a Control4 controller) cannot reach it while it is unpowered.

---

## Services

| Service | Effect |
|---|---|
| `amp_zone_player.turn_all_zones_on` | Power on every facade for a config entry (selects configured source when set) |
| `amp_zone_player.turn_all_zones_off` | Power off every facade; does not stop the decoder / SyncGroup queue |

Both take `config_entry_id` (pick the Amp Zone Player hub in the UI).

---

## Diagnostics & repairs

- **Download diagnostics** on the integration entry: decoder, playback target, zones, source lists, session membership  
- If the configured amp source is missing from every zone `source_list`, a **Repair** offers to clear it  

---

## Limits

- One analog feed — all joined **amp** rooms hear the same decoder stream  
- **Digital** facades sync via MA/AirPlay grouping to the WiiM; they are not amp matrix zones  
- Prefer the Music Assistant WiiM entity as **Decoder** when using digital zones  
- This integration only proxies HA entities; the amp / MA players must already work  
- Amp source spelling must match the zone `source_list` exactly when set  
- Sony surround modes often are not exposed in HA — use C4 or Songpal if you need Multi Stereo on join  

---

## Troubleshooting

| Symptom | Check |
|---|---|
| No music | Decoder / SyncGroup can play a URL in HA; logs show `play_media → …`; amp source spelling |
| Third room replaces second | Need **0.2.2+** (join merges members) |
| Digital receiver does not sync | Decoder should be the **MA** WiiM (`wiim_pro_ma_decoder`); raw Sony join works by hand in MA first |
| Receiver not in MA group list | Add it under **Digital receivers** and expose the new facade to HA Media Players |
| Wrong theater in group list | Ignore Control4 Amp “Theater” zones — use the digital **Theater Speakers** facade |
| Digital facade stays in group after TV takes Sony | Need **1.2.1+** (SyncGroup steal reconcile) |
| Facades unavailable after renaming decoder | Amp Zone Player → **Configure** → pick the new decoder entity id |
| Zones on, still silence | WiiM playing? Correct amp input? Zone volume > 0? |
| Mid-stream dropouts | MA player **HTTP Profile** on the facade |
| Echo vs Sonys | SyncGroup members only; Stereo/Direct on AVR; Static playback delay |
| HACS shows “icon not available” | Known HACS gap for local brands; check Devices & services for the icon |

---

## Support

- Repository: [github.com/heatvent/ha-amp-zone-player](https://github.com/heatvent/ha-amp-zone-player)
- Issues: [github.com/heatvent/ha-amp-zone-player/issues](https://github.com/heatvent/ha-amp-zone-player/issues)
- Amp / switch UDP: [ha-c4-audio](https://github.com/heatvent/ha-c4-audio)

## Credits

Written by heatvent, developed with [Cursor](https://cursor.com) and [Claude Code](https://claude.com/claude-code). Built on [Music Assistant](https://www.music-assistant.io/) and its Home Assistant integration.

## License

[MIT](LICENSE). Unofficial: not made or supported by Music Assistant or Control4. Product names are trademarks of their owners and are used only to identify the devices it works with.

---

## Developers — releasing

HACS uses `manifest.json` `"version"` + a matching GitHub Release tag (`v1.1.1` ↔ `"1.1.1"`).

```powershell
.\tools\release.ps1 1.1.2 -Notes "Short summary for the release"
```
