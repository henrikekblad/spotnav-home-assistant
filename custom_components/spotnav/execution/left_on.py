"""Leave the charger on after a charge to the car's own limit that the car ended by itself.

Pure: no Home Assistant imports. A plan that charges to the car's own limit (`ChargingController.charges_to_vehicle_limit`)
is ended by the car: it stops drawing once it is full. Stopping the charger then gains nothing, and costs the car its
grid supply for what it draws on its own afterwards: cabin preconditioning before the departure (drawn from the car's
battery instead), and the cell balancing some cars do at 98-99 % (which a stop cuts off, and which some cars take
badly). So where the plan would end with the car drawing nothing by itself, the charger is left on instead:

* the plan's last window ends with the car not drawing, for `top_off.IDLE_S` in a row (also from before the window's
  end): a shorter pause is no full car, and the top-off watches it instead, ending as full only after that long;
* a top-off (`top_off.py`) ends because the car stopped drawing for `top_off.IDLE_S`;
* the car ends the plan's charge inside a window with its level read full.

Not when the plan's target is below the car's limit (a lower target, an ordinary manual amount: it would charge past
the target in expensive hours), not when nothing can tell whether the car draws (`top_off.car_drawing` is `None`: a
blind charger), not when the car still draws at a top-off's deadline, and not when load balancing holds the charge
back or something else owns the charger (a pause, the sun). Those end as they always did.

The charge left on is the core's `left_on` owner (`core/ownership.py`, `LeaveOn`): it ends at the unplug, a person's
Stop, the charger seen off, or the next plan's window, which takes it over as the plan's. The unplug, and a gap in the
connection a car may have left in, stop the charger once (`ownership.REASON_LEFT_ON`), as the plan's end would have, so
the next car is not charged at any price. Load balancing still caps and pauses it. It is memory only: a restart forgets
it, and the charge is then nobody's, as one the charger began by itself. Nothing is written to the charger: the "on" is
the stop not sent.

The controller owns the facts and the plan's end; this module owns only the rule, so it can be read, and tested, on
its own.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class LeaveOnFacts:
    """What the rule reads of the charge now: the plan charges to the car's own limit, its charge control is on, the
    car draws current (`None`: nothing can tell, `top_off.car_drawing`), the car is connected (`None`: nothing says),
    load balancing holds the charge back, something else owns the charger (a pause, the sun), and the car has drawn
    nothing for long enough where the end asks for it (`idle_long_enough`: the last window's end, `top_off.IDLE_S` in
    a row; a top-off's end counted it already, and the car's end in a window read its level full)."""

    to_vehicle_limit: bool
    control_on: bool
    drawing: bool | None
    connected: bool | None
    balancing_paused: bool
    hold_blocked: bool
    idle_long_enough: bool = True


def leave_on(facts: LeaveOnFacts) -> bool:
    """Whether the plan's end leaves the charger on rather than stopping it: a plan to the car's own limit, its charge
    still on, the car known to draw nothing (for long enough, where the end asks), not known gone, load balancing not
    holding it back and nothing else owning the charger. Whose charge it is (the plan's, not a person's or the sun's) the core decides (`LeaveOn`)."""
    return (
        facts.to_vehicle_limit
        and facts.control_on
        and facts.drawing is False
        and facts.idle_long_enough
        and facts.connected is not False
        and not facts.balancing_paused
        and not facts.hold_blocked
    )
