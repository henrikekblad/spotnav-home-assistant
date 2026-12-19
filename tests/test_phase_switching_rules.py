"""Phase switching's pure rules: what the charging controller keeps per plug-in (`execution/phase_switching.py`), and
the settle read by the car-ended watch, the phase learning, the Automatic phase tracking and the solar controller's
start verification."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from custom_components.spotnav.execution.phase_switching import (
    CONFIRM_S,
    PAUSE_AFTER_SWITCH_S,
    PAUSE_S,
    PAUSE_START_RETRY_S,
    PAUSE_STOP_WAIT_S,
    PhaseSwitchState,
    SETTLE_S,
)
from custom_components.spotnav.execution.plan_car_ended import PLAN_CAR_IDLE_S, PlanChargeWatch
from custom_components.spotnav.planning.phases import MIN_SAMPLES, PhaseObserver
from custom_components.spotnav.site.auto_phase import AUTO_PHASE_SETTLE_S, AutoPhaseTracker
from custom_components.spotnav.site.solar_surplus import SolarConfig, SolarController, SolarObservation

T0 = datetime(2026, 10, 28, 12, 0, tzinfo=timezone.utc)
THREE = ("L1", "L2", "L3")


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


# ------------------------------------------------------------------------------------------------ the state


def test_a_switch_settles_for_settle_s_and_counts_against_the_budget() -> None:
    state = PhaseSwitchState()
    state.sent(1, T0, counted=True)
    assert state.settling(_at(SETTLE_S - 1)) and not state.settling(_at(SETTLE_S))
    assert (state.switches, state.last_switch_at) == (1, T0)
    assert state.switched_phases is None, "one phase counts once the read-back shows it"


def test_a_chargers_own_pause_counts_only_in_the_window_after_a_switch_of_ours() -> None:
    """go-e waits out its minimum charge pause (`mcpd`, up to 120 s on some units) after a switch, beyond the
    settle: that pause is the switch's own for `PAUSE_AFTER_SWITCH_S`, never a pause of a charge SpotNav did not
    switch."""
    state = PhaseSwitchState()
    assert not state.pause_is_switch(T0)
    state.sent(1, T0, counted=True)
    assert PAUSE_AFTER_SWITCH_S >= SETTLE_S + 120.0
    assert state.pause_is_switch(_at(SETTLE_S + 30.0)) and state.pause_is_switch(_at(PAUSE_AFTER_SWITCH_S - 1))
    assert not state.pause_is_switch(_at(PAUSE_AFTER_SWITCH_S))


def test_setting_three_back_is_not_counted_and_is_three_at_once() -> None:
    state = PhaseSwitchState(switched_phases=1, switches=2)
    state.sent(3, T0, counted=False)
    assert state.switches == 2
    assert state.switched_phases is None


def test_the_read_back_confirms_or_the_switch_is_given_up() -> None:
    state = PhaseSwitchState()
    state.sent(1, T0, counted=True)
    assert state.confirm(3, _at(CONFIRM_S - 1)) is None
    assert state.confirm(1, _at(CONFIRM_S - 1)) == "confirmed"
    assert state.switched_phases == 1 and state.confirming is None

    state = PhaseSwitchState()
    state.sent(1, T0, counted=True)
    assert state.confirm(None, _at(CONFIRM_S)) == "given_up"
    assert state.given_up and state.given_up_count == 1
    assert state.switched_phases is None, "unknown is three"

    state = PhaseSwitchState(switched_phases=1)
    state.sent(3, T0, counted=True)
    assert state.confirm(1, _at(CONFIRM_S)) == "given_up"
    assert state.switched_phases == 1, "on whatever phases the read-back shows"


def test_the_read_back_wins_over_what_is_kept_but_not_over_a_switch_on_its_way() -> None:
    state = PhaseSwitchState(switched_phases=1)
    assert state.reconcile(None) is False and state.switched_phases == 1
    assert state.reconcile(3) is True and state.switched_phases is None
    state.sent(1, T0, counted=True)
    assert state.reconcile(3) is False


def test_a_new_plug_in_refills_the_budget_and_keeps_what_the_charger_is_set_to() -> None:
    state = PhaseSwitchState(switched_phases=1, switches=3, last_switch_at=T0, given_up=True)
    state.new_plug_in()
    assert (state.switches, state.last_switch_at, state.given_up) == (0, None, False)
    assert state.switched_phases == 1


def test_the_stored_record_round_trips_and_is_absent_while_there_is_nothing_to_keep() -> None:
    assert PhaseSwitchState().to_store() is None
    state = PhaseSwitchState(switched_phases=1, switches=2, last_switch_at=T0, given_up=True)
    back = PhaseSwitchState.from_store(state.to_store())
    assert (back.switched_phases, back.switches, back.last_switch_at, back.given_up) == (1, 2, T0, True)
    # Storage is untrusted.
    junk = PhaseSwitchState.from_store({"switched_phases": "1", "switches": True, "last_switch_at": "x", "given_up": 1})
    assert (junk.switched_phases, junk.switches, junk.last_switch_at, junk.given_up) == (None, 0, None, False)
    assert PhaseSwitchState.from_store([1]).switched_phases is None


# ------------------------------------------------------------------------------------------------ the pause around a switch


def test_a_pause_is_one_switch_of_the_budget_and_settles_through_its_steps() -> None:
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    assert state.pause_running and state.pause_step == "stopping"
    assert (state.switches, state.last_switch_at) == (1, T0)
    assert state.settling(T0) and state.settling(_at(PAUSE_STOP_WAIT_S))
    # The switch goes out with the charge stopped: not counted again, and the start again is `PAUSE_S` later.
    state.sent(1, _at(5), counted=False)
    state.pause_after_switch(_at(5))
    assert state.switches == 1
    assert state.pause_step == "pausing" and state.pause_until == _at(5 + PAUSE_S)
    assert state.settling(_at(5 + PAUSE_S - 1))
    assert state.settle_left_s(_at(5 + SETTLE_S)) >= PAUSE_S - SETTLE_S
    # Started again: settles from then, as a switch does.
    resumed_at = _at(5 + PAUSE_S)
    state.end_pause(resumed_at, resumed=True)
    assert not state.pause_running
    assert state.settling(resumed_at + timedelta(seconds=SETTLE_S - 1))
    assert not state.settling(resumed_at + timedelta(seconds=SETTLE_S))


def test_a_pause_nothing_ends_settles_no_longer_than_its_step_and_the_settle() -> None:
    state = PhaseSwitchState()
    state.begin_pause(3, T0)
    assert state.switched_phases is None, "up to three is reckoned on three at once"
    assert state.settling(_at(PAUSE_STOP_WAIT_S + SETTLE_S - 1))
    assert not state.settling(_at(PAUSE_STOP_WAIT_S + SETTLE_S))


def test_a_cancelled_pause_does_not_settle_from_its_end() -> None:
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    state.end_pause(_at(2), resumed=False)
    assert not state.pause_running and not state.settling(_at(2))
    assert state.switches == 1, "the stop went out: one switch of the budget all the same"


def test_a_pause_is_stored_and_a_restart_starts_the_charge_again_at_its_end() -> None:
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    state.sent(1, _at(3), counted=False)
    state.pause_after_switch(_at(3))
    record = state.to_store()
    assert record is not None and record["pause"] == {
        "step": "pausing",
        "phases": 1,
        "until": _at(3 + PAUSE_S).isoformat(),
    }
    restored = PhaseSwitchState.from_store(record)
    assert restored.pause_step == "pausing" and restored.pause_phases == 1
    assert restored.restored_pause(_at(30)) == 3 + PAUSE_S - 30
    # Past its end: at once.
    assert PhaseSwitchState.from_store(record).restored_pause(_at(3 + PAUSE_S + 100)) == 0.0
    # A stored end further ahead than a whole pause (a clock that stepped): no later than a pause from now.
    far = dict(record, pause={**record["pause"], "until": _at(10_000).isoformat()})
    assert PhaseSwitchState.from_store(far).restored_pause(_at(30)) == PAUSE_S
    # Stopped, not switched yet: the charge is started again at once, the switch is not sent.
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    stopping = PhaseSwitchState.from_store(state.to_store())
    assert stopping.restored_pause(_at(5)) == 0.0
    assert stopping.pause_step == "pausing"
    assert PhaseSwitchState().restored_pause(T0) is None


def test_a_start_again_that_did_not_take_is_tried_again_without_a_settle_and_is_stored() -> None:
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    state.pause_after_switch(_at(5))
    state.starting(_at(5 + PAUSE_S), first=True)
    assert state.start_owed and not state.pause_running
    # The first start settles as a switch does; the tries after it do not.
    assert state.settling(_at(5 + PAUSE_S + SETTLE_S - 1))
    later = _at(5 + PAUSE_S + SETTLE_S + 100)
    state.starting(later, first=False)
    assert not state.settling(later)
    assert state.pause_until == later + timedelta(seconds=PAUSE_START_RETRY_S)
    restored = PhaseSwitchState.from_store(state.to_store())
    assert restored.pause_step == "starting"
    assert restored.restored_pause(later) == 0.0, "tried again at once after a restart"


def test_a_stored_pause_of_the_wrong_kind_reads_as_none() -> None:
    record = {"switches": 1, "pause": {"step": "dancing", "phases": 2, "until": "never"}}
    state = PhaseSwitchState.from_store(record)
    assert state.pause_step is None and state.pause_phases is None and state.pause_until is None
    state = PhaseSwitchState.from_store({"switches": 1, "pause": {"step": "pausing", "phases": 2}})
    assert state.pause_step == "pausing" and state.pause_phases is None and state.pause_until is None


def test_the_pause_is_in_the_diagnostics() -> None:
    state = PhaseSwitchState()
    state.begin_pause(1, T0)
    facts = state.facts(_at(1), allowed=True)
    assert facts["pause_step"] == "stopping"
    assert facts["pause_phases"] == 1
    assert facts["pause_until"] == _at(PAUSE_STOP_WAIT_S).isoformat()
    assert facts["settling"] is True


def test_a_deferred_switch_gives_its_count_back_to_the_sun() -> None:
    solar = SolarController(SolarConfig())
    solar.seed_phase_switches(0.0, 2, 10.0)
    solar.switch_deferred()
    assert solar._phase_switches == 1  # noqa: SLF001
    assert solar._last_switch_at == -10.0, "the spacing stands"  # noqa: SLF001
    solar.switch_deferred()
    solar.switch_deferred()
    assert solar._phase_switches == 0  # noqa: SLF001


# ---------------------------------------------------------------------------------------- the settle's readers


def test_the_plan_watch_does_not_take_a_settling_switch_for_the_car_ending_the_charge() -> None:
    watch = PlanChargeWatch()
    facts = {
        "plan_charge": True,
        "control_on": True,
        "connector_status": "SuspendedEV",
        "held": False,
        "balancing_paused": False,
        "start_pending": False,
    }
    assert not watch.observe(now=T0, drawing=True, **facts)  # type: ignore[arg-type]
    for second in range(0, int(PLAN_CAR_IDLE_S) + 60, 30):
        assert not watch.observe(now=_at(second), drawing=False, phase_switch_settling=True, **facts)  # type: ignore[arg-type]
    # Settled, the clock starts from there.
    assert not watch.observe(now=_at(400), drawing=False, **facts)  # type: ignore[arg-type]
    assert watch.observe(now=_at(400 + PLAN_CAR_IDLE_S), drawing=False, **facts)  # type: ignore[arg-type]


def test_a_switched_charge_is_dropped_from_the_phase_learning() -> None:
    observer = PhaseObserver()
    for _ in range(MIN_SAMPLES + 2):
        assert observer.sample(True, (13.0, 0.0, 0.0), switched=True) is None
    assert observer.sample(False, None) is None, "nothing learned from a forced one-phase charge"
    for _ in range(MIN_SAMPLES + 2):
        observer.sample(True, (13.0, 0.0, 0.0))
    assert observer.sample(False, None) == 1, "the same charge not switched is a one-phase one"


def test_no_new_automatic_phase_while_a_switch_settles() -> None:
    tracker = AutoPhaseTracker()
    tracker.observe("L1", 0.0)
    assert tracker.observe("L1", AUTO_PHASE_SETTLE_S) == "L1"
    assert tracker.observe("L2", AUTO_PHASE_SETTLE_S + 1, settling=True) == "L1"
    assert tracker.observe(None, AUTO_PHASE_SETTLE_S + 2, settling=True) == "L1"
    assert tracker.observe("L2", 100.0, settling=True) == "L1"
    # Settled: the new phase must hold on its own.
    assert tracker.observe("L2", 101.0) is None
    assert tracker.observe("L2", 101.0 + AUTO_PHASE_SETTLE_S) == "L2"


def _credited(now: float, battery_w: float, car_a: float, *, settling: bool = False) -> SolarObservation:
    return SolarObservation(
        now=now,
        signed_grid_w={p: 0.0 for p in THREE},
        voltage_v={p: 230.0 for p in THREE},
        car_delivered_a={p: car_a for p in THREE},
        battery_w=battery_w,
        car_phases=THREE,
        battery_configured=True,
        phase_switch_settling=settling,
    )


def test_a_credited_start_is_not_judged_while_a_switch_settles() -> None:
    """A battery-credited start whose car shows nothing while a phase switch settles is not a false credit."""
    six_a_w = 6 * 3 * 230.0
    solar = SolarController(SolarConfig(verify_s=120.0, min_off_s=0.0))
    solar.observe(_credited(0.0, 8000.0, 0.0))
    assert solar.observe(_credited(120.0, 8000.0, 0.0)).action == "start"
    settling = [solar.observe(_credited(t, -six_a_w, 6.0, settling=True)) for t in (150.0, 170.0, 200.0)]
    assert all(v.action != "stop" for v in settling)
    # Not settling, the same reading is the false credit it is.
    verdict = solar.observe(replace(_credited(210.0, -six_a_w, 6.0), phase_switch_settling=False))
    assert (verdict.action, verdict.reason) == ("stop", "battery_credit_false")


def test_the_controller_counts_the_chargers_minimum_pause_as_a_settle_only_after_its_own_switch() -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from custom_components.spotnav.execution.controller.phases import Phases  # noqa: PLC0415

    switch = SimpleNamespace(switching=lambda: False, pausing=lambda: True)
    host = SimpleNamespace(adapter=SimpleNamespace(phase_switch=switch), _phases=PhaseSwitchState())
    # A pause with no switch of ours (a price pause, say): the car or the charger, judged as ever.
    assert Phases._charger_switching_phases(host) is False  # type: ignore[arg-type]
    # The pause 150 s after the switch (go-e's `mcpd` of 120 s after the 90 s settle): still the switch's.
    host._phases.sent(1, dt_util.utcnow() - timedelta(seconds=SETTLE_S + 60.0), counted=True)
    assert Phases._charger_switching_phases(host) is True  # type: ignore[arg-type]
    host._phases.sent_at = dt_util.utcnow() - timedelta(seconds=PAUSE_AFTER_SWITCH_S + 1.0)
    assert Phases._charger_switching_phases(host) is False  # type: ignore[arg-type]
    # The switch status itself counts whenever it shows.
    switch.switching = lambda: True
    assert Phases._charger_switching_phases(host) is True  # type: ignore[arg-type]
