"""OCPP charge point models whose current is set another way than the add flow's probe would pick.

The add flow asks the charge point whether it carries `AssignedCurrent` (`flows/flow.py` `_current_default`). Some
models answer yes, accept every `ChangeConfiguration` of it and go on drawing what they drew: for those the
connector's own session current limit number is the default instead, where the connector has one. The person can
still pick `AssignedCurrent` under "Change these choices".

The vendor and the model are what the charge point told in its BootNotification, as the OCPP integration keeps them:
on the charge point's device (`manufacturer`, `model`), else in its `Vendor` and `Model` sensors. Read only.
"""

from __future__ import annotations

from typing import Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from ..device_facts import device_above, device_fact
from .ocpp_identity import OcppConnectorTarget

#: `(vendor, model prefix)`, both compared case-folded with spaces, dashes and underscores left out: models that
#: accept `AssignedCurrent` but do not follow it, so the session current limit number is their default.
SESSION_NUMBER_MODELS: Final[tuple[tuple[str, str], ...]] = (
    # Charge Amps Luna (firmware 2.0.1): every lower AssignedCurrent accepted, 16 A drawn on for minutes; the
    # session current limit number is followed within half a minute. The HALO follows AssignedCurrent.
    ("chargeamps", "luna"),
)


def _folded(text: object) -> str:
    if not isinstance(text, str):
        return ""
    return "".join(char for char in text.casefold() if char not in " -_")


def prefers_session_number(vendor: object, model: object) -> bool:
    """Whether a charge point of this vendor and model sets its current through the session number by default."""
    folded_vendor, folded_model = _folded(vendor), _folded(model)
    return any(
        folded_vendor == wanted_vendor and folded_model.startswith(wanted_model)
        for wanted_vendor, wanted_model in SESSION_NUMBER_MODELS
    )


def charge_point_make(
    hass: HomeAssistant, charge_control: str, target: OcppConnectorTarget
) -> tuple[str | None, str | None]:
    """The charge point's `(vendor, model)` as the OCPP integration has them; either `None` when not known.

    The charge-control entity's device first (a connector's device and then the charge point's it hangs from), then
    the charge point's `Vendor` and `Model` sensors by their default names."""
    vendor: str | None = None
    model: str | None = None
    entry = er.async_get(hass).async_get(charge_control)
    devices = dr.async_get(hass)
    device_id = None if entry is None else entry.device_id
    for _ in range(3):  # the connector's device, the charge point's it hangs from, at most one more
        device = None if device_id is None else devices.async_get(device_id)
        if device is None or (vendor is not None and model is not None):
            break
        vendor = vendor or device_fact(devices, device, "manufacturer") or None
        model = model or device_fact(devices, device, "model") or None
        device_id = device_above(device)
    for key, known in (("vendor", vendor), ("model", model)):
        if known is not None:
            continue
        state = hass.states.get(f"sensor.{target.devid}_{key}")
        value = None if state is None or state.state in ("unknown", "unavailable", "") else state.state
        if key == "vendor":
            vendor = value
        else:
            model = value
    return vendor, model
