"""Who manages the battery as the executor reads it: whether the person's own strategy was taken over, and why a
management state stops a start."""

from __future__ import annotations

from ..commands import BrandControl
from ..facts import BatteryFacts, Management


def taken_over(facts: BatteryFacts, control: BrandControl) -> bool:
    """Whether the battery runs only its own optimiser in a mode SpotNav may take it over from
    (`BrandControl.takeover`: Sigenergy's AI mode), with every other mode setting free."""
    management = facts.management
    if management.state != "self_managed" or not control.takeover:
        return False
    seen = False
    for rule in control.adapter.modes:
        if rule.label not in management.settings:
            continue
        state = management.settings[rule.label]
        if state in rule.free:
            continue
        if state is not None and state in control.takeover.get(rule.label, frozenset()):
            seen = True
            continue
        return False
    return seen


def management_problem(
    facts: BatteryFacts, control: BrandControl, active: bool, *, takeover: bool = False, own_release: bool = False
) -> str | None:
    """Why the battery is not SpotNav's to run now; `unknown` when a setting cannot be read. `takeover`: the person
    acknowledged that SpotNav may take the plant over from its own optimiser (`taken_over`), and for a plant whose
    own strategy cannot be read (`BrandControl.strategy_unread`) that SpotNav overrides whatever strategy runs:
    without it such a plant is never SpotNav's to run (`strategy_unread`). `own_release`: SpotNav itself let go of the
    plant's control and has not taken it back (the hardware test's silence, `Expiry.silence`), see `unread_own`."""
    if control.strategy_unread and not takeover:
        return "strategy_unread"
    management = facts.management
    if management.state == "free":
        return None
    if takeover and taken_over(facts, control):
        return None
    if management.state == "externally_controlled" or management.reason.startswith("planner:") or not active:
        # Another system drives it (`outside_control.py`): SpotNav only watches, whatever the modes read.
        return f"{management.state}:{management.reason}"
    for rule in control.adapter.modes:
        if rule.label not in management.settings:
            continue
        state = management.settings[rule.label]
        if unread_own(management, control, rule.label, state, own_release=own_release):
            continue
        if state is None or state.strip().lower() in ("unavailable", "unknown", ""):
            return "unknown"
        if state in rule.free or own_state(management, control, rule.label, state, own_release=own_release):
            continue
        return f"self_managed:{rule.label}:{state}"
    return None if management.settings else f"{management.state}:{management.reason}"


def unread_own(
    management: Management, control: BrandControl, label: str, state: str | None, *, own_release: bool = False
) -> bool:
    """Whether a mode rule's reading that is otherwise no reading or someone else's is SpotNav's own state
    (`BrandControl.unread_own`: EcoFlow's mode 7 read `unknown` or `following_setpoint`): while the battery's
    integration says it holds the plant's control (`facts.Management.control_held`), either; in SpotNav's own silence
    (`own_release`: SpotNav itself let go and has not taken it back, never a switch someone else turned off) a missing
    reading (`unknown`) for the whole of the silence, whatever the integration says then (the plant may follow the
    last command past the integration's own `handing_back` window, SpotNav writes nothing in it, and the silence grace
    and timeouts bound it), but a named state (`following_setpoint`) only while the integration reads `handing_back`
    (`facts.Management.control_releasing`): past it, the inverter following a setpoint is someone else driving the
    battery (the app forcing a charge), handed back at once. Only for a caller that already knows SpotNav acts on the
    plant: a start never reads it (`management_problem` with `active` off)."""
    if state is None or state not in control.unread_own.get(label, frozenset()):
        return False
    if management.control_held:
        return True
    missing = state.strip().lower() in ("unknown", "unavailable", "")
    return own_release and (missing or management.control_releasing)


def own_state(
    management: Management, control: BrandControl, label: str, state: str | None, *, own_release: bool = False
) -> bool:
    """Whether a mode rule's reading is one SpotNav's own commands leave it in (`BrandControl.own_states`, and
    `unread_own` while the integration holds the control). The one test of every reader that treats SpotNav's own
    state as no one else's while SpotNav acts (`management_problem`, the AI-mode reminder, the hardware test's
    leftover wait), so they cannot drift."""
    if state is None:
        return False
    return state in control.own_states.get(label, frozenset()) or unread_own(
        management, control, label, state, own_release=own_release
    )


def unread_own_labels(
    management: Management, control: BrandControl, *, own_release: bool = False
) -> tuple[str, ...]:
    """The mode rules whose reading counts as SpotNav's own now by the integration's word (`unread_own`), for the
    diagnostics."""
    settings = management.settings
    return tuple(
        rule.label for rule in control.adapter.modes
        if rule.label in settings
        and unread_own(management, control, rule.label, settings[rule.label], own_release=own_release)
    )
