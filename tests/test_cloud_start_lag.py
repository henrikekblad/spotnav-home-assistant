"""A start whose charger reports it late: the debug bundle of 2026-12-19 10:30.

A cloud charger (Charge Amps) polled every 30 s behind a 20 A main fuse with no safety margin, the site derived from
the inverter's meter, the house at about 3.9 A per phase. 10:30:00 the plan's window started the car at 16 A. The site
meter showed the car within seconds (19.24/18.99/19.21 A at 10:30:51), while the charger's next poll, 10:30:30, said
"Charging" with its current still 0, and only the one after, 10:31:00, showed 15.65 A. The start was no longer "on
its way" after 30 s (`START_ACK_TIMEOUT_S`) and the charger was not yet seen charging on the recompute of that poll, so
the start's credit ended; the charging seen a moment later began a new one from a site reading that already carried
the car, which credited nothing. The car's 15.6 A was house load, less than the minimum was left, and the charge was
paused at 10:31:00, just as its own reading came.

Driven through `SiteCapacityController` with the real regulator and charger controller (the HALO harness of
`test_lb_start_credit.py`), its own reading reported every 30 s, and the clocks moved by hand.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant

from .test_lb_start_credit import _halo, _Halo, _PAUSE, _site_a

_HOUSE = (3.93, 3.62, 3.98)
_WITH_CAR = (19.24, 18.99, 19.21)
_POLL_S = 30.0


class _Site:
    """What the site meter reads now, reported again on every step as a meter polled every few seconds is."""

    amps: tuple[float, float, float] = _HOUSE
    #: Every reading differs a little from the last, as a real meter's does.
    flicker: float = 0.0


async def _step(halo: _Halo, freezer, seconds: float, site: _Site) -> None:
    freezer.tick(timedelta(seconds=seconds))
    halo.advance(seconds)
    site.flicker = 0.02 if site.flicker == 0.0 else 0.0
    _site_a(halo.hass, halo.site, *(amps + site.flicker for amps in site.amps))
    for phase in ("l1", "l2", "l3"):
        halo.hass.states.async_set(
            f"sensor.{halo.site}_reactive_{phase}", str(int(site.flicker * 50)), {"unit_of_measurement": "var"}
        )
        halo.hass.states.async_set(
            f"sensor.{halo.site}_voltage_{phase}", str(230.0 + site.flicker / 2), {"unit_of_measurement": "V"}
        )
    await halo.hass.async_block_till_done()
    await halo.tick()


async def _polled(
    hass: HomeAssistant, monkeypatch, freezer, entry_id: str, site: _Site, poll_s: float = _POLL_S
) -> _Halo:
    """The site before the start, the charger's own reading reported every `poll_s` for a few minutes."""
    halo = await _halo(hass, monkeypatch, entry_id, l1=_HOUSE[0], l2=_HOUSE[1], l3=_HOUSE[2])
    for _ in range(int(180.0 / poll_s)):
        _idle_reading(halo)
        await hass.async_block_till_done()
        await _step(halo, freezer, poll_s, site)
    return halo


def _idle_reading(halo: _Halo) -> None:
    """The charger's own current while no charge runs: its cloud says nothing, every poll."""
    for phase in ("l1", "l2", "l3"):
        halo.hass.states.async_set(f"sensor.{halo.prefix}_{phase}", STATE_UNAVAILABLE, {"unit_of_measurement": "A"})


def _paused(halo: _Halo, since: int) -> bool:
    return any(
        entry["reason"] == _PAUSE or entry.get("detail") == "pause" for entry in halo.log()[since:]
    ) or bool(halo.turn_off)


async def test_1030_a_cloud_charger_reporting_its_start_late_is_not_paused(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "cloud1030", site)
    since = len(halo.log())
    await halo.start()
    await halo.tick()
    # The car takes its current within seconds; the site shows it, the charger says nothing yet.
    await _step(halo, freezer, 12.0, site)
    site.amps = _WITH_CAR
    await _step(halo, freezer, 12.0, site)
    # 10:30:30: the poll. Its reading comes first (still 0), past the start's acknowledgement time...
    freezer.tick(timedelta(seconds=6.02))
    halo.advance(6.02)
    halo.reads(0.0)
    await hass.async_block_till_done()
    await halo.tick()
    # ...and its status "Charging" a moment later.
    freezer.tick(timedelta(seconds=0.02))
    halo.switch("on")
    await hass.async_block_till_done()
    await halo.tick()
    for _ in range(3):
        await _step(halo, freezer, 10.0, site)
    # 10:31:00: the next poll shows the car's current.
    halo.reads(15.65)
    await hass.async_block_till_done()
    await halo.tick()
    assert not _paused(halo, since), "the car the site shows is the charger's own until its reports catch up"
    for _ in range(3):
        await _step(halo, freezer, 10.0, site)
    assert not _paused(halo, since)


async def _started_to_the_poll(hass: HomeAssistant, freezer, halo: _Halo, site: _Site) -> int:
    """The start, the car on the site within seconds, and the poll 30.02 s after it: the charger's reading 0, its
    status not yet "Charging". The decision log's length before the start."""
    since = len(halo.log())
    await halo.start()
    await halo.tick()
    await _step(halo, freezer, 12.0, site)
    site.amps = _WITH_CAR
    await _step(halo, freezer, 12.0, site)
    freezer.tick(timedelta(seconds=6.02))
    halo.advance(6.02)
    halo.reads(0.0)
    await hass.async_block_till_done()
    await halo.tick()
    return since


async def test_a_real_overload_while_the_charger_lags_still_lowers_at_once(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "cloudover", site)
    await _started_to_the_poll(hass, freezer, halo, site)
    assert halo.controller.start_credit_snapshot(), "the start's credit stands past its acknowledgement time"
    halo.configure.clear()
    # A load of 3.3 A more on L1: over the fuse with the car's 16 A credited (20 - (22.5 - 16) = 13.5 A left).
    site.amps = (22.5, 18.99, 19.21)
    await _step(halo, freezer, 2.0, site)
    assert halo.written() == ["1.13,2.10"], "lowered at once, no dwell, as with any credited start"
    assert halo.turn_off == []


async def test_the_credit_ends_once_the_charger_reports_no_charge_past_its_lag(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    """The start goes out but the charger never says it charges: a load the site shows meanwhile is not the car's
    for longer than the charger's reports can lag (its 30 s acknowledgement and one 30 s poll)."""
    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "cloudnever", site)
    await _started_to_the_poll(hass, freezer, halo, site)
    for _ in range(2):
        await _step(halo, freezer, 14.0, site)
    assert halo.controller.start_credit_snapshot(), "58 s: still within its lag"
    await _step(halo, freezer, 4.0, site)
    assert halo.controller.start_credit_snapshot() == {}, "62 s: no charge reported, the rise is the house's"


async def test_a_start_whose_command_has_not_gone_out_yet_keeps_its_credit(
    hass: HomeAssistant, monkeypatch, freezer
) -> None:
    """07:00 of the same morning: the reservation and its credit are taken before the current is written, and the
    start command went out 1.3 s later. A recompute in between, with no start pending yet, ended the credit, and the
    one begun when the charger said "Charging" started from a reading that carried the car."""
    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "cloud0700", site)
    halo.controller.reserve_start(halo.charger.entry_id, 15.0)
    assert not halo.cc.start_pending
    await _step(halo, freezer, 1.0, site)
    assert halo.controller.start_credit_snapshot(), "the start on its way keeps its credit before it is sent"


async def test_a_charger_reporting_often_keeps_todays_bound(hass: HomeAssistant, monkeypatch, freezer) -> None:
    """Reported every 5 s: a start it does not answer stops being credited soon after its acknowledgement time, as
    before (30 s and one of its reports); one it answers is credited until its own reading shows the car."""
    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "localnever", site, poll_s=5.0)
    await halo.start()
    await halo.tick()
    site.amps = _WITH_CAR
    for _ in range(6):
        halo.reads(0.0)
        await _step(halo, freezer, 5.0, site)
    assert halo.controller.start_credit_snapshot(), "30 s: the start is still pending"
    for _ in range(2):
        halo.reads(0.0)
        await _step(halo, freezer, 5.0, site)
    assert halo.controller.start_credit_snapshot() == {}, "40 s: not answered, the credit ended"

    site = _Site()
    halo = await _polled(hass, monkeypatch, freezer, "localquick", site, poll_s=5.0)
    since = len(halo.log())
    await halo.start()
    await halo.tick()
    halo.switch("on")
    site.amps = _WITH_CAR
    halo.reads(0.0)
    await _step(halo, freezer, 5.0, site)
    assert halo.controller.start_credit_snapshot()
    halo.reads(15.65)
    await _step(halo, freezer, 5.0, site)
    assert halo.controller.start_credit_snapshot() == {}, "its own reading shows the car: it counts from now on"
    assert not _paused(halo, since)
