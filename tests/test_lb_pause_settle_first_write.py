"""A balancing pause whose stop is still settling is not undone by a current written to the stopped charger.

The field trace of 2026-12-21 (an Alfen on a 25 A fuse, a home battery SpotNav does not control grid-charging at the
hour): an import overload lowered the car 16 -> 8 A, the next pass paused it below the minimum, and in the same second
a pass that saw room again (the charger already at 8 A, still reporting the charge it had not stopped yet) forgot the
pause and wrote 8 A as a first write. The damper then held 8 A for a charger that was stopped: the resume, which
gives back only a charge held below the minimum, never came, while the core waited for that resume. The car stood
from 03:00 until a restart at 07:41, past its 07:00 target.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from .test_lb_start_credit import _halo, _site_a

_PAUSE = "paused_safe_current_below_charger_minimum"


@pytest.mark.parametrize("unusable", [False, True], ids=["reads_zero", "reading_unusable"])
async def test_a_pass_with_room_while_the_pause_settles_does_not_strand_the_charge(
    hass: HomeAssistant, monkeypatch, unusable: bool
) -> None:
    halo = await _halo(hass, monkeypatch, f"settle_first_write_{int(unusable)}")
    await halo.start()
    halo.switch("on")
    halo.reads(13.0)
    _site_a(hass, halo.site, 14.63, 13.92, 19.36)
    await hass.async_block_till_done()
    await halo.tick()

    # The battery grid-charges at the hour: L1 far over the fuse, the car is paused.
    _site_a(hass, halo.site, 30.0, 13.92, 19.36)
    await halo.tick()
    assert len(halo.turn_off) == 1
    assert any(entry["reason"] == _PAUSE for entry in halo.log())

    # A moment later, the stop not answered yet: the charger still reports the charge, now at a lower current, and the
    # site shows room for it again.
    since = len(halo.log())
    halo.advance(1.0)
    halo.reads(7.3)
    _site_a(hass, halo.site, 9.0, 7.3, 7.9)
    await hass.async_block_till_done()
    await halo.tick()
    assert not [entry for entry in halo.log()[since:] if entry["outcome"] == "wrote"], (
        "nothing is written to a charger whose pause is still settling"
    )

    # The charger answers the stop; the battery has finished: room for all the car asks for again (a charger whose own
    # reading cannot be used is resumed only with room for its whole request).
    halo.switch("off")
    if unusable:
        for phase in ("l1", "l2", "l3"):
            hass.states.async_set(f"sensor.{halo.prefix}_{phase}", "unavailable")
    else:
        halo.reads(0.0)
    _site_a(hass, halo.site, 1.6, 0.85, 1.5)
    await hass.async_block_till_done()
    assert halo.cc.paused_by_balancing
    starts = len(halo.turn_on)
    for _ in range(4):
        halo.advance(31.0)
        await halo.tick()
    assert len(halo.turn_on) > starts, [
        (entry["outcome"], entry["reason"], entry.get("detail")) for entry in halo.log()
    ]
    assert any(entry["outcome"] == "resumed" for entry in halo.log())
