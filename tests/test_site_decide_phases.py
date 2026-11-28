"""The site's phases as pure decisions (`site/site_capacity_controller/decide/phases.py`): the dead-phase hold, the
single-phase conflict, a charger on several phases and the phases a charger is reckoned on."""

from __future__ import annotations

import math

import pytest

from custom_components.spotnav.site.site_capacity import PhaseValue
from custom_components.spotnav.site.site_capacity_controller.decide import phases as d

_V = 50.0  # DEAD_PHASE_BELOW_V's role in these tables


@pytest.mark.parametrize(
    ("state", "unit", "kind", "age", "value"),
    [
        ("0", "V", "voltage", 1.0, 0.0),  # 0 V is the evidence looked for
        ("231.4", " v ", "voltage", 1.0, 231.4),
        ("231", "kV", "voltage", 1.0, None),  # another unit is no reading
        ("unavailable", "V", "voltage", 1.0, None),
        ("nan", "V", "voltage", 1.0, None),
        ("inf", "V", "voltage", 1.0, None),
        ("231", "V", "voltage", 121.0, None),  # stale
        ("12", "W", "power", 1.0, 12.0),
        ("0.2", "A", "current", 1.0, 0.2),
        ("unknown", "W", "power", 1.0, None),
    ],
)
def test_one_supply_reading(state, unit, kind, age, value) -> None:
    assert d.supply_reading(state, unit, kind, age_s=age, max_age_s=120.0) == value


@pytest.mark.parametrize(
    ("l1", "others", "idle", "evidence"),
    [
        (230.0, {"L2": 0.0, "L3": 0.0}, {}, "dead"),
        (230.0, {"L2": 0.0, "L3": 231.0}, {}, "live"),
        (None, {"L2": 231.0, "L3": None}, {}, "live"),  # one live voltage is enough, whatever L1 reads
        (230.0, {"L2": -231.0, "L3": 0.0}, {}, "live"),  # a magnitude
        (None, {"L2": 0.0, "L3": 0.0}, {}, None),  # L1 unread: no evidence
        (10.0, {"L2": 0.0, "L3": 0.0}, {}, None),  # L1 without supply either
        (230.0, {"L2": 0.0, "L3": None}, {}, None),  # L3 unread
        (230.0, {"L2": 0.0, "L3": 0.0}, {"L2": [(3.0, 5.0)], "L3": [(-4.9, 5.0)]}, "dead"),
        # A phase that carries load has supply, whatever its voltage reads (final review, finding 1).
        (230.0, {"L2": 0.0, "L3": 0.0}, {"L2": [(3.0, 5.0), (0.5, 0.2)]}, "live"),  # a current drawn
        (230.0, {"L2": 0.0, "L3": 0.0}, {"L2": [(2800.0, 50.0), (12.0, 0.5)]}, "live"),
        (None, {"L2": 0.0, "L3": None}, {"L3": [(-60.0, 50.0)]}, "live"),  # whatever L1 reads
        (230.0, {"L2": 0.0, "L3": 0.0}, {"L2": [(None, 50.0), (0.4, 0.5)]}, None),  # unread power, idle current
        (230.0, {"L2": 0.0, "L3": 0.0}, {"L3": [(None, 5.0)]}, None),  # a power unread
    ],
)
def test_what_the_readings_say_of_l2_and_l3(l1, others, idle, evidence) -> None:
    assert d.other_phases_evidence(l1_v=l1, others_v=others, idle_readings=idle, dead_below_v=_V) == evidence


def _step(hold: d.DeadPhaseHold, evidence, now: float, *, several: bool = False) -> d.DeadPhaseStep:
    return d.dead_phase_step(hold, evidence=evidence, several_phases=several, now=now, hold_s=240.0)


def test_the_dead_phase_hold_needs_the_evidence_to_last() -> None:
    step = _step(d.DeadPhaseHold(), "dead", 0.0)
    assert (step.on_l1, step.hold.since, step.change) == (False, 0.0, None)
    step = _step(step.hold, "dead", 239.0)
    assert not step.on_l1
    # A break starts it again.
    broken = _step(step.hold, None, 239.5)
    assert broken.hold.since is None and not broken.on_l1
    step = _step(broken.hold, "dead", 240.0)
    assert step.hold.since == 240.0 and not step.on_l1
    step = _step(step.hold, "dead", 480.0)
    assert step.on_l1 and step.change == "held" and step.hold.held
    # Held: no evidence (L1's voltage missing for a pass) keeps the site on L1 and the hold as it was; only a live
    # phase ends it (refactor finding, step 3).
    gap = _step(step.hold, None, 500.0)
    assert gap.on_l1 and gap.hold == step.hold and gap.change is None
    again = _step(gap.hold, "dead", 501.0)
    assert again.on_l1 and again.change is None


@pytest.mark.parametrize(("evidence", "several"), [("live", False), (None, True), ("dead", True)])
def test_a_live_phase_ends_the_hold_for_good(evidence, several) -> None:
    held = d.DeadPhaseHold(since=0.0, held=True)
    step = _step(held, evidence, 10.0, several=several)
    assert step == d.DeadPhaseStep(d.DeadPhaseHold(None, False, True), False, "released")
    # Never again, whatever L2 and L3 read.
    later = _step(step.hold, "dead", 10_000.0)
    assert not later.on_l1 and later.change is None and later.hold.seen_live


def test_a_held_site_leaves_the_hold_when_l2_carries_load_at_zero_volts() -> None:
    # Final review, finding 1: L2's voltage reads 0 V (a template default) while its power and current show the
    # stove; the hold must end, not keep the site on L1 as for a missing reading.
    held = d.DeadPhaseHold(since=0.0, held=True)
    evidence = d.other_phases_evidence(
        l1_v=230.0,
        others_v={"L2": 0.0, "L3": 0.0},
        idle_readings={"L2": [(2800.0, 50.0), (12.0, 0.5)], "L3": [(0.0, 50.0), (0.0, 0.5)]},
        dead_below_v=_V,
    )
    step = _step(held, evidence, 600.0)
    assert not step.on_l1 and step.change == "released"


def test_the_conflicts_settings() -> None:
    standing = d.PhaseConflict("key", 5.0, "car")
    assert d.conflict_settings(standing, config_id="key", single_phase=True) is standing
    assert d.conflict_settings(standing, config_id="other", single_phase=True) == d.PhaseConflict("other", None, None)
    assert d.conflict_settings(standing, config_id="key", single_phase=False) == d.PhaseConflict("key", None, None)


def test_the_conflict_stands_once_a_charger_has_read_on_several_phases_for_the_hold() -> None:
    start = d.PhaseConflict("key")
    step = d.conflict_judged(start, drawing="car", now=100.0, hold_s=60.0)
    assert (step.stands, step.conflict.since) == (False, 100.0)
    step = d.conflict_judged(step.conflict, drawing="car", now=159.9, hold_s=60.0)
    assert not step.stands
    step = d.conflict_judged(step.conflict, drawing="car", now=160.0, hold_s=60.0)
    assert step.stands and step.began and step.conflict.charger == "car"
    # A break before the hold starts it again.
    broken = d.conflict_judged(d.PhaseConflict("key", 100.0), drawing=None, now=150.0, hold_s=60.0)
    assert broken.conflict.since is None and not broken.stands


@pytest.mark.parametrize(
    ("values", "several"),
    [
        ([PhaseValue(10.0, age_s=1.0), PhaseValue(10.0, age_s=1.0), PhaseValue(0.0, age_s=1.0)], True),
        ([PhaseValue(16.0, age_s=1.0), PhaseValue(0.4, age_s=1.0), PhaseValue(0.2, age_s=1.0)], False),
        ([PhaseValue(10.0, age_s=500.0), PhaseValue(10.0, age_s=1.0)], False),  # one stale
        ([PhaseValue(10.0, age_s=500.0, report_age_s=1.0), PhaseValue(10.0, age_s=1.0)], True),  # reported anew
        ([PhaseValue(10.0), PhaseValue(10.0, age_s=1.0)], False),  # no age at all
        ([PhaseValue(-10.0, age_s=1.0), PhaseValue(10.0, age_s=1.0)], True),  # a magnitude
        ([None, PhaseValue(None, problem="unavailable"), PhaseValue(10.0, age_s=1.0)], False),
    ],
)
def test_a_charger_reading_on_several_phases(values, several) -> None:
    assert d.draws_on_several_phases(values, max_age_s=120.0, live_a=1.0) is several


@pytest.mark.parametrize(
    ("site", "phases", "phase", "switched", "reckoned"),
    [
        (("L1",), 3, None, None, (1, "L1")),  # a single-phase site
        (("L1",), 1, "L3", None, (1, "L1")),
        (("L1", "L2", "L3"), 3, None, 1, (1, None)),  # the sun forced it to one phase
        (("L1", "L2", "L3"), 3, None, 3, (3, None)),
        (("L1", "L2", "L3"), 1, "L2", 1, (1, "L2")),
        (("L1", "L2", "L3"), 1, None, None, (1, None)),
    ],
)
def test_the_phases_a_charger_is_reckoned_on(site, phases, phase, switched, reckoned) -> None:
    assert d.reckoned_phases(site, phases=phases, phase=phase, switched_phases=switched) == reckoned


def test_nan_is_never_evidence() -> None:
    assert d.supply_reading(str(math.nan), "W", "power", age_s=1.0, max_age_s=120.0) is None
