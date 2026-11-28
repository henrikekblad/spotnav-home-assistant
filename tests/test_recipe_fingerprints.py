"""Each battery recipe's revision (`BrandControl.recipe_rev`) is held to what it writes: a brand whose recipe or
golden write traces changed while its revision did not fails here, so a changed recipe is checked again on every
plant (the revision is in the report key, as a firmware update is). The fingerprints are those of
`tools/recipe_fingerprints.py`, kept in `fixtures/battery/recipe_fingerprints.json`."""

from __future__ import annotations

import copy
import importlib.util
import sys
from dataclasses import replace
from pathlib import Path

from custom_components.spotnav.battery import commands

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "recipe_fingerprints.py"


def _tool():
    spec = importlib.util.spec_from_file_location("recipe_fingerprints", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


tool = _tool()
CURRENT = tool.entries(tool.compute(ROOT))
STORED = tool.load(ROOT)


def test_every_recipe_s_writes_match_its_revision() -> None:
    found = tool.problems(STORED, CURRENT)
    assert not found, "\n".join(found)


def test_every_recipe_is_fingerprinted_with_golden_writes() -> None:
    keys = {c.brand for c in commands.CONTROLS} | {f"export:{c.brand}" for c in commands.EXPORT_CONTROLS}
    assert set(CURRENT) == keys
    for key, row in CURRENT.items():
        golden = [part for part in row["parts"] if part.startswith("golden/")]
        assert golden, f"{key} has no golden trace of its writes"


def test_every_action_of_a_recipe_has_a_golden_start() -> None:
    """Each action a brand writes (hold, grid charge, covering the house, sale, the export curtail) is started in its
    golden rig, and its hand-back with it."""
    for control in (*commands.CONTROLS, *commands.EXPORT_CONTROLS):
        key = control.brand if control.kind == "battery" else f"export:{control.brand}"
        parts = CURRENT[key]["parts"]
        for action in control.states:
            assert any(
                part.startswith("golden/") and part.split("/")[-1].startswith(f"start_{action}") for part in parts
            ), f"{key}: no golden start of {action}"


def _changed(parts: dict[str, str], part: str) -> dict[str, str]:
    return {**parts, part: "0" * 16}


def test_a_changed_write_without_a_new_revision_fails_and_update_refuses_it() -> None:
    current = copy.deepcopy(CURRENT)
    current["sigenergy"]["parts"] = _changed(current["sigenergy"]["parts"], "golden/sigenergy/start_hold")
    found = tool.problems(STORED, current)
    assert found == [
        "brand sigenergy's writes changed (golden/sigenergy/start_hold): raise recipe_rev and refresh with"
        f" `{tool.UPDATE}`"
    ]
    assert tool.refused(STORED, current) == ["sigenergy: golden/sigenergy/start_hold"]
    current["sigenergy"]["recipe_rev"] += 1
    assert tool.refused(STORED, current) == []
    assert "without refreshing" in tool.problems(STORED, current)[0]


def test_a_revision_raised_without_refreshing_fails() -> None:
    current = copy.deepcopy(CURRENT)
    current["deye"]["recipe_rev"] += 1
    assert tool.problems(STORED, current) == [
        f"deye's recipe_rev changed (1 -> 2) without refreshing: run `{tool.UPDATE}`"
    ]


def test_new_golden_coverage_needs_a_refresh_but_no_new_revision() -> None:
    current = copy.deepcopy(CURRENT)
    current["tesla"]["parts"]["golden/tesla/new_scenario"] = "1" * 16
    found = tool.problems(STORED, current)
    assert len(found) == 1 and "no new revision needed" in found[0]
    assert tool.refused(STORED, current) == []


def test_the_recipe_part_sees_what_a_role_writes_and_not_its_note() -> None:
    base = tool._canon(commands.SIGENERGY_CONTROL)
    noted = replace(commands.SIGENERGY_CONTROL, note="another note", field_tested=True)
    assert tool._canon(noted) == base
    role = commands.SIGENERGY_CONTROL.roles[1]
    moved = replace(commands.SIGENERGY_CONTROL, enter_order=tuple(reversed(commands.SIGENERGY_CONTROL.enter_order)))
    assert tool._canon(moved) != base
    stepped = replace(
        commands.SIGENERGY_CONTROL,
        roles=tuple(replace(r, step=0.5) if r is role else r for r in commands.SIGENERGY_CONTROL.roles),
    )
    assert tool._canon(stepped) != base
    states = dict(commands.SIGENERGY_CONTROL.states)
    states["hold"] = lambda rate, wd: ()
    assert tool._canon(replace(commands.SIGENERGY_CONTROL, states=states)) != base
