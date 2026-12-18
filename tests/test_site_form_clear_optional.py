"""An optional site sensor stored before can be cleared in the site's meter step: it is shown as a suggestion, not
as a default the form would fill a cleared field with again. Required ones keep their stored default."""

from __future__ import annotations

from custom_components.spotnav.flows.site_form import site_details_schema
from custom_components.spotnav.const import MEASUREMENT_MODE_DERIVED, MEASUREMENT_MODE_DIRECT


def _suggested(schema, key: str):
    marker = next(m for m in schema.schema if str(m) == key)
    return (marker.description or {}).get("suggested_value")


def test_a_cleared_optional_derived_sensor_is_not_filled_in_again() -> None:
    stored = {
        phase: {"power": f"sensor.p_{phase.lower()}", "voltage": f"sensor.u_{phase.lower()}", "power_export": f"sensor.e_{phase.lower()}",
                "reactive_power": f"sensor.q_{phase.lower()}", "current": f"sensor.i_{phase.lower()}"}
        for phase in ("L1", "L2", "L3")
    }
    schema = site_details_schema(None, MEASUREMENT_MODE_DERIVED, derived_defaults=stored)
    # The person cleared every optional field and left L1's power and voltage: only those come back.
    out = schema({})
    assert out["derived_L1_power"] == "sensor.p_l1" and out["derived_L1_voltage"] == "sensor.u_l1"
    for key in ("derived_L2_power", "derived_L3_voltage", "derived_L1_power_export", "derived_L2_reactive_power",
                "derived_L3_current"):
        assert key not in out, key
    # Still shown filled in: an untouched field is submitted with its suggestion.
    assert _suggested(schema, "derived_L2_reactive_power") == "sensor.q_l2"
    assert _suggested(schema, "derived_L3_power") == "sensor.p_l3"


def test_a_cleared_direct_l2_and_l3_are_not_filled_in_again() -> None:
    schema = site_details_schema(
        None, MEASUREMENT_MODE_DIRECT, direct_defaults={"L1": "sensor.i1", "L2": "sensor.i2", "L3": "sensor.i3"}
    )
    out = schema({})
    assert out["direct_L1"] == "sensor.i1" and "direct_L2" not in out and "direct_L3" not in out
    assert _suggested(schema, "direct_L2") == "sensor.i2"
