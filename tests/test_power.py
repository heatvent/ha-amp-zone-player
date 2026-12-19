"""Amp outlet on demand: power on before a zone, off after the zones rest."""

from __future__ import annotations

import asyncio

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.amp_zone_player import power as power_module
from custom_components.amp_zone_player.power import AmpPower

OUTLET = "switch.amp_outlet"
ZONE_A = "media_player.amp_kitchen"
ZONE_B = "media_player.amp_dining"


def _switch_services(hass: HomeAssistant, *, zone_back_after: float | None = None) -> list[str]:
    """Fake outlet: turn_on/turn_off set its state; the amp's zones return later."""
    calls: list[str] = []

    async def _on(call: ServiceCall) -> None:
        calls.append("on")
        hass.states.async_set(OUTLET, "on")
        if zone_back_after is not None:

            async def _back() -> None:
                await asyncio.sleep(zone_back_after)
                for zone in (ZONE_A, ZONE_B):
                    hass.states.async_set(zone, "off", {"amp": "answering"})

            hass.async_create_task(_back())

    async def _off(call: ServiceCall) -> None:
        calls.append("off")
        hass.states.async_set(OUTLET, "off")

    hass.services.async_register("switch", "turn_on", _on)
    hass.services.async_register("switch", "turn_off", _off)
    return calls


@pytest.fixture(autouse=True)
def _fast(monkeypatch) -> None:
    monkeypatch.setattr(power_module, "READY_MIN_SEC", 0.05)
    monkeypatch.setattr(power_module, "READY_POLL_SEC", 0.02)
    monkeypatch.setattr(power_module, "READY_TIMEOUT_SEC", 2.0)


async def test_powers_the_outlet_and_waits_for_the_amp(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "off")
    for zone in (ZONE_A, ZONE_B):
        hass.states.async_set(zone, "unavailable")
    calls = _switch_services(hass, zone_back_after=0.2)
    amp = AmpPower(hass, OUTLET, [ZONE_A, ZONE_B], 15)
    amp.async_start()
    assert await amp.async_ensure_on(ZONE_A)
    assert calls == ["on"]
    assert hass.states.get(ZONE_A).state == "off"  # answering again
    amp.async_stop()


async def test_a_stale_off_before_power_on_does_not_count(hass: HomeAssistant) -> None:
    """An unpowered amp still reads off for a while; only a fresh state is ready."""
    hass.states.async_set(OUTLET, "off")
    hass.states.async_set(ZONE_A, "off")  # stale, from before the outlet was cut
    calls = _switch_services(hass, zone_back_after=None)
    amp = AmpPower(hass, OUTLET, [ZONE_A], 15)
    assert not await amp.async_ensure_on(ZONE_A)  # never answered within the timeout
    assert calls == ["on"]
    amp.async_stop()


async def test_outlet_already_on_returns_at_once(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "on")
    hass.states.async_set(ZONE_A, "off")
    calls = _switch_services(hass)
    amp = AmpPower(hass, OUTLET, [ZONE_A], 15)
    assert await amp.async_ensure_on(ZONE_A)
    assert calls == []


async def test_turns_the_outlet_off_once_the_zones_rest(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "on")
    hass.states.async_set(ZONE_A, "on")
    hass.states.async_set(ZONE_B, "off")
    calls = _switch_services(hass)
    amp = AmpPower(hass, OUTLET, [ZONE_A, ZONE_B], 0.002)  # 0.12 s
    amp.async_start()
    await asyncio.sleep(0.3)
    assert calls == []  # a zone is on
    hass.states.async_set(ZONE_A, "off")
    await asyncio.sleep(0.4)
    await hass.async_block_till_done()
    assert calls == ["off"]
    assert hass.states.get(OUTLET).state == "off"
    amp.async_stop()


async def test_a_zone_coming_on_cancels_the_off(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "on")
    hass.states.async_set(ZONE_A, "off")
    calls = _switch_services(hass)
    amp = AmpPower(hass, OUTLET, [ZONE_A], 0.005)  # 0.3 s
    amp.async_start()
    await asyncio.sleep(0.1)
    hass.states.async_set(ZONE_A, "on")
    await asyncio.sleep(0.5)
    await hass.async_block_till_done()
    assert calls == []
    amp.async_stop()


async def test_the_facade_powers_the_amp_before_the_zone(hass: HomeAssistant) -> None:
    from .test_facade import AMP_ZONE, _facade
    from custom_components.amp_zone_player.const import ZONE_KIND_AMP

    order: list[str] = []
    hass.states.async_set(AMP_ZONE, "off")
    facade, calls = _facade(hass, ZONE_KIND_AMP, AMP_ZONE)

    class _Power:
        async def async_ensure_on(self, zone: str) -> bool:
            order.append(f"power {zone}")
            return True

    facade._session.power = _Power()
    assert await facade.async_power_zone_on()
    order.extend(c[0] for c in calls)
    assert order[:2] == [f"power {AMP_ZONE}", "turn_on"]


async def test_a_room_stays_available_while_the_amp_rests(hass: HomeAssistant) -> None:
    """Unpowered on purpose, the zone is unavailable; the room is off, not unavailable."""
    from .test_facade import AMP_ZONE, DECODER, _facade
    from custom_components.amp_zone_player.const import ZONE_KIND_AMP

    hass.states.async_set(DECODER, "idle")
    hass.states.async_set(AMP_ZONE, "unavailable")
    hass.states.async_set(OUTLET, "off")
    facade, _calls = _facade(hass, ZONE_KIND_AMP, AMP_ZONE)
    assert not facade.available  # no on-demand power: unavailable means unavailable
    facade._session.power = AmpPower(hass, OUTLET, [AMP_ZONE], 15)
    assert facade.available
    assert facade.state == "off"
    hass.states.async_set(OUTLET, "on")  # powered, yet the amp does not answer
    assert not facade.available


async def test_warm_up_powers_the_amp_and_a_zone_waits_for_it(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "off")
    for zone in (ZONE_A, ZONE_B):
        hass.states.async_set(zone, "unavailable")
    calls = _switch_services(hass, zone_back_after=0.2)
    amp = AmpPower(hass, OUTLET, [ZONE_A, ZONE_B], 60)
    amp.async_start()
    warm = hass.async_create_task(amp.async_warm_up())
    await asyncio.sleep(0.05)
    assert calls == ["on"]
    assert amp.amp_resting()  # still starting
    # A room turned on while the amp boots waits for it instead of failing.
    assert await amp.async_ensure_on(ZONE_B)
    await warm
    assert calls == ["on"]
    assert hass.states.get(ZONE_B).state == "off"
    assert amp._off_timer is not None  # idle: the 60 min count has started
    amp.async_stop()


async def test_warm_up_of_an_amp_that_is_on_restarts_its_idle_time(hass: HomeAssistant) -> None:
    hass.states.async_set(OUTLET, "on")
    for zone in (ZONE_A, ZONE_B):
        hass.states.async_set(zone, "off")
    calls = _switch_services(hass)
    amp = AmpPower(hass, OUTLET, [ZONE_A, ZONE_B], 60)
    amp.async_start()
    first = amp._off_timer
    assert first is not None
    await amp.async_warm_up()
    assert amp._off_timer is not None and amp._off_timer is not first
    assert calls == []
    amp.async_stop()
