"""A grid meter that keeps reporting the same values while SpotNav's own loads move is taken as stale
(`site/meter_freeze.py`), and a live meter is not: a battery holding the grid still, a slow cloud meter, a coarse
meter, a reading at about zero, a charger reading that comes and goes. Then what the site makes of it
(`site_capacity`: every phase `frozen`, the measurement stale, the measurement lost for the regulator)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from custom_components.spotnav.site.meter_freeze import MIN_REPORTS, MIN_S, STEP_W, MeterFreezeWatch, MeterLook
from custom_components.spotnav.site.regulator import measurement_lost
from custom_components.spotnav.site.site_capacity import (
    PHASES,
    DerivedPhaseInput,
    DerivedPhaseMeasurement,
    PhaseValue,
    SiteCalculationConfig,
    calculate_site_capacity,
)
from custom_components.spotnav.site.measurement_problem import measurement_problem

T0 = datetime(2026, 12, 3, 20, 0, tzinfo=timezone.utc)
CHANGED = T0 - timedelta(seconds=5)
CAR = ("car", ("L1", "L2", "L3"))


class Meter:
    """A meter that reports every `interval_s` from `T0`, its values last changed at `changed_at`."""

    def __init__(self, interval_s: float = 5.0) -> None:
        self.interval_s = interval_s
        self.changed_at = CHANGED

    def reports(self, now: datetime) -> list[datetime]:
        count = int((now - T0).total_seconds() // self.interval_s)
        return [T0 + timedelta(seconds=self.interval_s * index) for index in range(max(0, count - 8), count + 1)]

    def look(self, now: datetime, own_w: float | None, *, shape: object = (CAR,), judgeable: bool = True) -> MeterLook:
        return MeterLook(self.changed_at, self.reports(now), own_w, shape, judgeable)


def _run(watch: MeterFreezeWatch, meter: Meter, own: dict[float, float | None], until_s: float, step_s: float = 5.0,
         **look: object) -> list[float]:
    """Looks every `step_s` up to `until_s`, own power from `own` (the latest key at or before each second); the
    seconds at which the meter was frozen."""
    frozen_at: list[float] = []
    second = 0.0
    while second <= until_s:
        now = T0 + timedelta(seconds=second)
        own_w = own[max(key for key in own if key <= second)]
        if watch.observe(now, meter.look(now, own_w, **look)):  # type: ignore[arg-type]
            frozen_at.append(second)
        second += step_s
    return frozen_at


def test_a_meter_that_repeats_itself_while_a_car_starts_is_frozen() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    frozen = _run(watch, meter, {0: 0.0, 10: 11_000.0}, 120)
    assert frozen and frozen[0] >= 10 + MIN_S
    assert watch.episodes == 1


def test_it_clears_once_the_meter_changes_and_not_before() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    _run(watch, meter, {0: 0.0, 10: 11_000.0}, 60)
    assert watch.frozen
    # The chargers held at their minimum move SpotNav's own power back: no word of the meter.
    now = T0 + timedelta(seconds=90)
    assert watch.observe(now, meter.look(now, 0.0)) is True
    meter.changed_at = now
    assert watch.observe(now, meter.look(now, 0.0)) is False
    assert watch.last_duration_s is not None and watch.snapshot()["frozen"] is False


def test_a_live_meter_that_changes_is_never_frozen() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    second = 0.0
    while second <= 300:
        now = T0 + timedelta(seconds=second)
        meter.changed_at = now  # every report a new value
        assert not watch.observe(now, meter.look(now, 0.0 if second < 10 else 11_000.0))
        second += 5


def test_a_battery_holding_the_grid_still_is_no_frozen_meter() -> None:
    """The car takes 11 kW, the battery gives 11 kW less to its charge: the grid's reading does not move, and
    SpotNav's own power (car plus battery) does not either."""
    watch, meter = MeterFreezeWatch(), Meter()
    car = {0: 0.0, 10: 11_000.0}
    battery = {0: 12_000.0, 10: 1_000.0}
    own = {second: car[second] + battery[second] for second in car}
    assert _run(watch, meter, own, 600, shape=(CAR, "battery")) == []


def test_a_battery_that_cannot_be_read_gives_no_judgement() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    assert _run(watch, meter, {0: None}, 600) == []


def test_a_slow_cloud_meter_is_judged_on_its_own_reports() -> None:
    """A meter that reports once a minute: 30 s after the car started it has said nothing new; it takes three of
    its own reports."""
    watch, meter = MeterFreezeWatch(), Meter(interval_s=60.0)
    frozen = _run(watch, meter, {0: 0.0, 10: 11_000.0}, 400)
    assert frozen and frozen[0] >= 10 + MIN_REPORTS * 60.0 - 60.0
    assert not any(second < 10 + 2 * 60.0 for second in frozen)


def test_a_meter_that_stopped_reporting_is_left_to_the_age_rule() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    silent = [T0 - timedelta(seconds=10)]
    for second in range(0, 600, 5):
        now = T0 + timedelta(seconds=second)
        look = MeterLook(CHANGED, silent, 0.0 if second < 10 else 11_000.0, (CAR,), True)
        assert not watch.observe(now, look)


def test_a_move_under_the_step_is_no_evidence() -> None:
    """A coarse meter (whole amperes) need not show a move of a few hundred watts."""
    watch, meter = MeterFreezeWatch(), Meter()
    assert _run(watch, meter, {0: 0.0, 10: STEP_W - 100.0}, 600) == []


def test_a_short_move_is_no_evidence() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    assert _run(watch, meter, {0: 0.0, 10: 11_000.0, 25: 0.0}, 600) == []


def test_a_reading_at_about_zero_is_not_judged_without_the_voltage() -> None:
    """A battery SpotNav is not told of, holding the grid at nothing, looks the same as a frozen meter."""
    watch, meter = MeterFreezeWatch(), Meter()
    assert _run(watch, meter, {0: 0.0, 10: 11_000.0}, 600, judgeable=False) == []


def test_a_charger_reading_that_comes_and_goes_starts_the_balance_again() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    second, frozen = 0.0, []
    while second <= 600:
        now = T0 + timedelta(seconds=second)
        # Each look one phase more or less: the balance is never over the same readings for long.
        shape = (("car", ("L1", "L2", "L3")),) if int(second / 5) % 2 else (("car", ("L1",)),)
        own = 0.0 if second < 10 else (11_000.0 if len(shape[0][1]) == 3 else 3_700.0)
        if watch.observe(now, meter.look(now, own, shape=shape)):
            frozen.append(second)
        second += 5
    assert frozen == []


def test_an_entity_with_no_state_is_missing_not_frozen() -> None:
    watch, meter = MeterFreezeWatch(), Meter()
    _run(watch, meter, {0: 0.0, 10: 11_000.0}, 60)
    assert watch.frozen
    now = T0 + timedelta(seconds=65)
    assert watch.observe(now, MeterLook(None, meter.reports(now), 11_000.0, (CAR,), True)) is False


def test_reports_count_per_entity_not_as_one_union() -> None:
    """Three slow entities (a minute each), staggered: their instants together reach `MIN_REPORTS` long before any
    one of them reported that often after the move. The count is per entity, the most any one has."""
    watch = MeterFreezeWatch()
    offsets = {"sensor.l1": 0.0, "sensor.l2": 20.0, "sensor.l3": 40.0}

    def reports(now: datetime) -> dict[str, list[datetime]]:
        out: dict[str, list[datetime]] = {}
        for entity_id, offset in offsets.items():
            seconds = (now - T0).total_seconds() - offset
            out[entity_id] = [T0 + timedelta(seconds=offset + 60.0 * index) for index in range(int(seconds // 60) + 1)]
        return out

    frozen: list[float] = []
    for second in range(0, 400, 5):
        now = T0 + timedelta(seconds=second)
        look = MeterLook(CHANGED, reports(now), 0.0 if second < 10 else 11_000.0, (CAR,), True)
        if watch.observe(now, look):
            frozen.append(second)
    # The first entity to report three times after the move at 10 s is l2 (20, 80, 140 s); all three together had
    # by 60 s.
    assert frozen and frozen[0] >= 140


def _echo_run(meter_w: dict[float, float], changes: list[float], own: dict[float, float], until_s: float) -> list[float]:
    """Looks every 5 s from -120 s; the meter's value from `meter_w` and its last change the latest of `changes` at
    or before each second; own power from `own`."""
    watch = MeterFreezeWatch()
    frozen: list[float] = []
    second = -120.0
    while second <= until_s:
        now = T0 + timedelta(seconds=second)
        changed = T0 + timedelta(seconds=max(key for key in changes if key <= second))
        reports = [T0 + timedelta(seconds=second - 5.0 * index) for index in range(9)]
        look = MeterLook(
            changed, reports, own[max(key for key in own if key <= second)], (CAR,), True,
            meter_w=meter_w[max(key for key in meter_w if key <= second)],
        )
        if watch.observe(now, look):
            frozen.append(second)
        second += 5.0
    return frozen


def test_a_late_charger_reading_after_the_meter_moved_alike_is_no_frozen_meter() -> None:
    """A cloud or OCPP charger's reading that comes a minute after the meter already showed the car: the meter moved
    by about as much, the same way, shortly before SpotNav's own power did. An echo, not a frozen meter."""
    assert _echo_run({-200: 1_000.0, 0: 11_800.0}, [-200, 0], {-200: 0.0, 70: 11_000.0}, 600) == []


def test_a_frozen_meter_is_still_found_beside_the_echo_rule() -> None:
    # The meter never moves.
    frozen = _echo_run({-200: 1_000.0}, [-200], {-200: 0.0, 70: 11_000.0}, 300)
    assert frozen and frozen[0] >= 70 + MIN_S
    # It moved the other way shortly before: no echo of SpotNav's move.
    frozen = _echo_run({-200: 12_000.0, 0: 1_000.0}, [-200, 0], {-200: 0.0, 70: 11_000.0}, 300)
    assert frozen
    # It moved alike, but long before (more than the echo window): no echo.
    frozen = _echo_run({-200: 1_000.0, -100: 11_800.0}, [-200, -100], {-200: 0.0, 70: 11_000.0}, 400)
    assert frozen


def test_a_battery_only_site_is_judged_on_the_battery_s_move() -> None:
    """No charger: SpotNav's own power is the battery's charge, which its commands move; a frozen meter then is
    still found (the battery's grid charge is capped by the meter)."""
    watch, meter = MeterFreezeWatch(), Meter()
    frozen = _run(watch, meter, {0: 0.0, 10: 5_000.0}, 120, shape=("battery",))
    assert frozen and frozen[0] >= 10 + MIN_S


# -- what the site makes of it


def _derived() -> DerivedPhaseMeasurement:
    def phase() -> DerivedPhaseInput:
        return DerivedPhaseInput(
            active_power_w=PhaseValue(2300.0, 20.0, report_age_s=2.0),
            reactive_power_var=PhaseValue(0.0, 20.0, report_age_s=2.0),
            voltage_v=PhaseValue(230.0, 20.0, report_age_s=2.0),
        )

    return DerivedPhaseMeasurement(l1=phase(), l2=phase(), l3=phase())


def _result(frozen: bool):
    return calculate_site_capacity(
        SiteCalculationConfig(
            main_fuse_a=20.0,
            safety_margin_a=0.0,
            measurement_mode="derived_phase_current",  # type: ignore[arg-type]
            max_age_s=120.0,
            derived=_derived(),
            meter_frozen=frozen,
        ),
        [],
    )


def test_a_frozen_meter_is_a_stale_measurement_whatever_its_age() -> None:
    live, frozen = _result(False), _result(True)
    assert live.state == "observing"
    assert frozen.state == "stale_measurements"
    assert set(frozen.phase_liveness.values()) == {"frozen"}
    assert all(value is None for value in frozen.phase_headroom_a.values())
    lost = measurement_lost(site_result=frozen, phases=PHASES, max_age_s=120.0)
    assert lost is not None and lost.kind == "phase_stale"
    problem = measurement_problem(frozen, {"L1": "sensor.l1", "L2": "sensor.l2", "L3": "sensor.l3"})
    assert problem is not None and [item.cause for item in problem.phases] == ["stale"] * 3


# -- the site controller (`test_lb_start_credit._halo`: a HALO on OCPP behind a 20 A fuse, a derived site meter)


async def _frozen_meter_run(hass, monkeypatch, freezer, entry_id: str, battery: str | None = None):
    from .test_lb_start_credit import _halo, _site_a

    halo = await _halo(hass, monkeypatch, entry_id, l1=1.0, l2=1.0, l3=1.0, battery_entity=battery)
    if battery is not None:
        hass.states.async_set(battery, "0", {"unit_of_measurement": "W"})
    await halo.start(16)
    halo.switch("on")
    halo.reads(16.0)
    freezer.tick(1.0)
    _site_a(hass, halo.site, 17.0, 17.0, 17.0)
    await hass.async_block_till_done()
    await halo.tick()
    halo.configure.clear()
    # The car takes 10 A less on every phase (6.9 kW).
    halo.reads(6.0)
    if battery is not None:
        # The battery takes it up in its charge: the grid truly stays where it was.
        hass.states.async_set(battery, "6900", {"unit_of_measurement": "W"})
    for _ in range(12):
        freezer.tick(10.0)
        halo.advance(10.0)
        # The meter reports again, its values the same.
        _site_a(hass, halo.site, 17.0, 17.0, 17.0)
        for phase in ("l1", "l2", "l3"):
            hass.states.async_set(f"sensor.{halo.site}_reactive_{phase}", "0", {"unit_of_measurement": "var"})
            hass.states.async_set(f"sensor.{halo.site}_voltage_{phase}", "230.0", {"unit_of_measurement": "V"})
        await hass.async_block_till_done()
        await halo.tick()
    return halo


async def test_a_frozen_meter_holds_the_charger_at_its_minimum_until_it_changes(hass, monkeypatch, freezer) -> None:
    from .test_lb_start_credit import _site_a

    halo = await _frozen_meter_run(hass, monkeypatch, freezer, "frozen_meter")
    controller = halo.controller
    assert controller.meter_freeze_snapshot()["frozen"] is True
    assert controller.result.state == "stale_measurements"
    assert set(controller.result.phase_liveness.values()) == {"frozen"}
    assert halo.written() and halo.written()[-1].split(",")[0].endswith(".6"), "held at its minimum"
    assert halo.turn_off == []
    assert controller.measurement_problem is not None
    # The meter's values move again: used again.
    _site_a(hass, halo.site, 7.0, 7.0, 7.0)
    await hass.async_block_till_done()
    await halo.tick()
    assert controller.meter_freeze_snapshot()["frozen"] is False
    assert controller.result.state == "observing"
    snapshot = controller.meter_freeze_snapshot()
    assert snapshot["episodes"] == 1
    # Each episode is kept with what field data needs to judge it: the entities and their values and cadence,
    # how far SpotNav's own power moved, and how long it lasted.
    (episode,) = snapshot["recent"]
    assert episode["own_moved_w"] == -6900 and episode["reports_after_move"] >= 3
    assert episode["duration_s"] is not None and episode["ended_at"] is not None
    power = f"sensor.{halo.site}_power_l1"
    assert episode["entities"][power]["state"] == str(17.0 * 230.0)
    assert "interval_s" in episode["entities"][power] and episode["mode"] == "derived_phase_current"
    # And the chargers' own readings, when each last changed and how often it reports: a late cloud or OCPP reading
    # is told from a frozen meter by them.
    readings = episode["charger_readings"]
    assert readings and all(
        {"charger", "state", "last_updated", "interval_s"} <= set(row) for row in readings.values()
    )


async def test_a_battery_holding_the_grid_is_no_frozen_meter_on_the_site(hass, monkeypatch, freezer) -> None:
    halo = await _frozen_meter_run(hass, monkeypatch, freezer, "held_meter", battery="sensor.held_meter_battery_power")
    assert halo.controller.meter_freeze_snapshot()["episodes"] == 0
    assert halo.controller.result.state == "observing"


async def test_a_late_ocpp_charger_reading_is_no_frozen_meter_on_the_site(hass, monkeypatch, freezer) -> None:
    """The meter shows the car taking 10 A less at once; the OCPP charger's own reading says so only a minute later,
    and the meter then holds still (the house steady). A late echo, never an episode."""
    from .test_lb_start_credit import _halo, _site_a

    halo = await _halo(hass, monkeypatch, "late_echo", l1=1.0, l2=1.0, l3=1.0)
    await halo.start(16)
    halo.switch("on")
    halo.reads(16.0)
    freezer.tick(1.0)
    _site_a(hass, halo.site, 17.0, 17.0, 17.0)
    await hass.async_block_till_done()
    await halo.tick()

    def meter_reports() -> None:
        for phase in ("l1", "l2", "l3"):
            hass.states.async_set(f"sensor.{halo.site}_reactive_{phase}", "0", {"unit_of_measurement": "var"})
            hass.states.async_set(f"sensor.{halo.site}_voltage_{phase}", "230.0", {"unit_of_measurement": "V"})

    for second in range(0, 240, 10):
        freezer.tick(10.0)
        halo.advance(10.0)
        # The meter at once; the charger's reading a minute later.
        _site_a(hass, halo.site, 7.0, 7.0, 7.0)
        if second >= 60:
            halo.reads(6.0)
        meter_reports()
        await hass.async_block_till_done()
        await halo.tick()
    snapshot = halo.controller.meter_freeze_snapshot()
    assert snapshot["episodes"] == 0 and snapshot["echoes"] >= 1
    assert halo.controller.result.state == "observing"
