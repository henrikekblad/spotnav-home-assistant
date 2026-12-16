"""The main fuse exceeded for a while with load balancing off: one notice on the card's status, self-clearing.

Several sites ran with load balancing off and their grid import above the configured main fuse for long periods,
with nothing said. `site/fuse_exceeded.py` watches the site's meter: two minutes or more above the fuse is one
notice naming the phase, its peak and the fuse; a spike is nothing. It clears when load balancing is turned on, when
the fuse setting changes, or after a week without a new stretch above it, and never comes more than once a day.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.api import dashboard as dashboard_api
from custom_components.spotnav.const import CONF_ACTIVE_CONTROL_ENABLED, CONF_MAIN_FUSE_A
from custom_components.spotnav.planning.status_compose import (
    compose_status,
    FuseExceededFacts,
    LoadBalancingFacts,
)
from custom_components.spotnav.site.fuse_exceeded import (
    CLEAR_AFTER,
    FuseExceededWatch,
    NEW_NOTICE_GAP,
    SUSTAIN,
)

from .test_charger_closed_loop import _world
from .test_status_compose import base
from .world import controller_of, set_derived_site_entities, set_site_current_a

T0 = datetime(2026, 12, 8, 0, 0, tzinfo=timezone.utc)
FUSE = 16.0


def _run(watch: FuseExceededWatch, start: datetime, seconds: int, amps: float, *, fuse: float = FUSE,
         lb_on: bool = False, step_s: int = 10) -> datetime:
    """Readings every `step_s` for `seconds`, L1 at `amps`, L2 and L3 well below; the instant after the last."""
    now = start
    for _ in range(0, seconds + 1, step_s):
        watch.observe(now, {"L1": amps, "L2": 5.0, "L3": None}, fuse, lb_on)
        now += timedelta(seconds=step_s)
    return now


def test_two_minutes_above_the_fuse_is_one_notice_with_the_phase_its_peak_and_the_fuse() -> None:
    watch = FuseExceededWatch()
    now = _run(watch, T0, 60, 20.0)
    assert watch.notice is None, "not yet two minutes"
    watch.observe(now, {"L1": 25.4, "L2": 5.0, "L3": 5.0}, FUSE, False)
    _run(watch, now + timedelta(seconds=10), 70, 22.0)
    notice = watch.snapshot()
    assert notice is not None and notice["phase"] == "L1" and notice["peak_a"] == 25.4 and notice["fuse_a"] == FUSE


def test_a_spike_or_a_break_below_the_fuse_is_no_notice() -> None:
    watch = FuseExceededWatch()
    now = T0
    for _ in range(20):  # 100 s above, then a reading at the fuse, again and again: never two minutes in a row
        now = _run(watch, now, 100, 30.0)
        watch.observe(now, {"L1": FUSE, "L2": 5.0, "L3": 5.0}, FUSE, False)
        now += timedelta(seconds=10)
    assert watch.notice is None
    # A stretch without a usable reading breaks it too.
    now = _run(watch, now, 100, 30.0)
    watch.observe(now, None, FUSE, False)
    _run(watch, now + timedelta(seconds=10), 100, 30.0)
    assert watch.notice is None


def test_nothing_is_watched_while_load_balancing_is_on() -> None:
    watch = FuseExceededWatch()
    _run(watch, T0, 600, 30.0, lb_on=True)
    assert watch.notice is None


def test_load_balancing_turned_on_clears_it() -> None:
    watch = FuseExceededWatch()
    now = _run(watch, T0, 180, 25.0)
    assert watch.notice is not None
    assert watch.observe(now, {"L1": 25.0}, FUSE, True) is True
    assert watch.notice is None and watch.snapshot() is None


def test_a_changed_fuse_setting_clears_it() -> None:
    watch = FuseExceededWatch()
    now = _run(watch, T0, 180, 18.0)
    assert watch.notice is not None
    assert watch.observe(now, {"L1": 18.0}, 25.0, False) is True
    assert watch.notice is None


def test_a_week_without_a_new_stretch_clears_it_and_a_new_stretch_keeps_it() -> None:
    watch = FuseExceededWatch()
    now = _run(watch, T0, 180, 20.0)
    # Six days later a new stretch: the notice stands on, from then.
    later = _run(watch, now + timedelta(days=6), 180, 21.0)
    watch.observe(later + CLEAR_AFTER - timedelta(minutes=10), {"L1": 10.0}, FUSE, False)
    assert watch.notice is not None and watch.notice.peak_a == 21.0
    watch.observe(later + CLEAR_AFTER, {"L1": 10.0}, FUSE, False)
    assert watch.notice is None


def test_never_more_than_one_notice_a_day() -> None:
    watch = FuseExceededWatch()
    now = _run(watch, T0, 180, 20.0)
    began = watch.notice.first_at
    # Cleared by turning load balancing on, then off again, and the fuse exceeded again within the day: no new notice.
    watch.observe(now, {"L1": 20.0}, FUSE, True)
    now = _run(watch, now + timedelta(hours=2), 600, 20.0)
    assert watch.notice is None
    # A day after the last one began, it may come again.
    _run(watch, began + NEW_NOTICE_GAP, int(SUSTAIN.total_seconds()) + 10, 20.0)
    assert watch.notice is not None


def test_kept_across_a_restart_and_malformed_storage_is_no_notice() -> None:
    watch = FuseExceededWatch()
    _run(watch, T0, 180, 25.4)
    again = FuseExceededWatch()
    again.load(watch.as_dict())
    assert again.snapshot() == watch.snapshot() and again.last_began == watch.last_began
    broken = FuseExceededWatch()
    broken.load({"notice": {"phase": "L1", "peak_a": "x", "fuse_a": 16, "first_at": "?"}, "last_began": 3})
    assert broken.notice is None and broken.last_began is None
    broken.load([1, 2])
    assert broken.notice is None


def test_the_status_says_it_only_while_load_balancing_is_off() -> None:
    fuse = FuseExceededFacts(phase="L1", peak_a=25.4, fuse_a=16.0)

    def lines(enabled: bool) -> list[dict]:
        facts = base(
            load_balancing=LoadBalancingFacts(state="observing", active_control_enabled=enabled),
            fuse_exceeded=fuse,
        )
        return [line for line in compose_status(facts)["lines"] if line["code"] == "fuse_exceeded_lb_off"]

    assert lines(False) == [{"code": "fuse_exceeded_lb_off", "params": {"phase": "L1", "peak_a": 25.4, "fuse_a": 16.0}}]
    assert lines(True) == []


def _fuse_lines(hass: HomeAssistant, entry) -> list[dict]:
    status = compose_status(dashboard_api.status_facts(dashboard_api.capture_dashboard(hass, entry)))
    return [line for line in status["lines"] if line["code"] == "fuse_exceeded_lb_off"]


async def test_a_site_with_load_balancing_off_shows_it_on_its_charger_and_turning_load_balancing_on_clears_it(
    hass: HomeAssistant,
) -> None:
    with freeze_time(datetime(2026, 12, 8, 1, 0, 0)) as frozen:
        _charger, entry, _controller, site, prefix = await _world(hass, "fx")
        hass.config_entries.async_update_entry(site, data={**site.data, CONF_ACTIVE_CONTROL_ENABLED: False})
        set_site_current_a(hass, prefix, 10.0)
        assert await hass.config_entries.async_setup(site.entry_id)
        await hass.async_block_till_done()
        site_controller = controller_of(hass, site.entry_id)
        fuse = float(site.data[CONF_MAIN_FUSE_A])
        # A spike: a minute above the fuse, then back.
        for step in range(6):
            set_derived_site_entities(hass, prefix, (fuse + 5 - (step % 2) * 0.1) * 230.0)
            frozen.tick(10)
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
        set_site_current_a(hass, prefix, 10.0)
        await hass.async_block_till_done()
        assert _fuse_lines(hass, entry) == []
        # Sustained: three minutes above it.
        for step in range(18):
            # The meter reports every 10 s.
            set_derived_site_entities(hass, prefix, (fuse + 5 - (step % 2) * 0.1) * 230.0)
            frozen.tick(10)
            async_fire_time_changed(hass, dt_util.utcnow())
            await hass.async_block_till_done()
        lines = _fuse_lines(hass, entry)
        assert len(lines) == 1 and lines[0]["params"]["fuse_a"] == fuse and lines[0]["params"]["peak_a"] >= fuse + 4.9
        # Kept across a reload (its store), not told again.
        set_site_current_a(hass, prefix, 10.0)
        assert await hass.config_entries.async_reload(site.entry_id)
        await hass.async_block_till_done()
        site_controller = controller_of(hass, site.entry_id)
        assert _fuse_lines(hass, entry) == lines
        # Load balancing turned on in place: gone at the next recompute.
        await site_controller.async_enable_active_control()
        frozen.tick(30)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert _fuse_lines(hass, entry) == []
        assert site_controller.fuse_exceeded.notice is None
        await hass.config_entries.async_unload(site.entry_id)
        await hass.async_block_till_done()
