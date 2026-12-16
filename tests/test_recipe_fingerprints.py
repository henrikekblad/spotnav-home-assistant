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
    rev = current["deye"]["recipe_rev"]
    current["deye"]["recipe_rev"] += 1
    assert tool.problems(STORED, current) == [
        f"deye's recipe_rev changed ({rev} -> {rev + 1}) without refreshing: run `{tool.UPDATE}`"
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


# --- scenarios of failed calls are left out -----------------------------------------------------------------------------

LEFT_OUT = ("write_raises", "write_raises_on_hand_back", "write_times_out", "failing_calls")


def _with_failed_calls(rows: dict) -> dict:
    """The rows as a file from before the scenarios of failed calls were left out: each brand with such parts."""
    old = copy.deepcopy(rows)
    for key, row in old.items():
        rig = key.replace("export:", "export_")
        for name in LEFT_OUT[:3]:
            row["parts"][f"golden/{rig}/{name}"] = "a" * 16
    old["sigenergy"]["parts"]["control_trace/failing_calls"] = "b" * 16
    old["solis"]["parts"]["control_trace_brands/solis/failing_calls"] = "c" * 16
    return old


def test_scenarios_of_failed_calls_are_in_no_fingerprint_and_every_other_kind_is() -> None:
    names = {part.rsplit("/", 1)[-1] for row in CURRENT.values() for part in row["parts"] if "/" in part}
    assert not names & set(LEFT_OUT)
    # Dropped writes, restarts, someone else's value, the fuse and the day's cap stay.
    assert {"write_drops", "restart", "restart_not_taken", "foreign", "fuse_charge", "day_cap", "stored_start"} <= names
    assert tool.left_out("golden/solax/write_raises_on_hand_back") and tool.left_out("control_trace/failing_calls")
    assert not tool.left_out("golden/solax/write_drops") and not tool.left_out("recipe")
    assert all("recipe" in row["parts"] for row in CURRENT.values())


def test_a_file_from_before_they_were_left_out_needs_a_refresh_and_no_new_revision() -> None:
    old = _with_failed_calls(STORED)
    for row in old.values():
        row["fingerprint"] = tool._hash(row["parts"])  # as that file had it: over the parts it named
    assert tool.refused(old, CURRENT) == []
    found = tool.problems(old, CURRENT)
    assert len(found) == len(CURRENT) and all("fingerprint is stale" in line for line in found)
    # A write that changed in a scenario that is kept is still refused, also against such a file.
    current = copy.deepcopy(CURRENT)
    current["solax"]["parts"] = _changed(current["solax"]["parts"], "golden/solax/write_drops")
    assert tool.refused(old, current) == ["solax: golden/solax/write_drops"]


def _computed() -> dict:
    return {key: {"recipe_rev": row["recipe_rev"], "parts": dict(row["parts"]), "data": {"recipe": {}}}
            for key, row in CURRENT.items()}


def test_since_reports_nothing_for_a_checkout_that_differs_only_in_scenarios_of_failed_calls() -> None:
    old = _with_failed_calls(_computed())
    assert tool.differences(old, _computed()) == []
    # Nor where such a scenario's writes changed between the two.
    new = _computed()
    new["solax"]["parts"]["golden/solax/write_raises"] = "d" * 16
    assert tool.differences(old, new) == []


def test_since_still_reports_a_changed_write_in_a_kept_scenario_and_a_changed_recipe_field() -> None:
    old, new = _with_failed_calls(_computed()), _computed()
    new["solax"]["parts"] = _changed(new["solax"]["parts"], "golden/solax/fuse_charge")
    rev = commands.SOLAX_CONTROL.recipe_rev
    assert tool.differences(old, new) == [f"solax (recipe_rev {rev} -> {rev}):", "  golden/solax/fuse_charge changed"]
    new = _computed()
    new["deye"]["parts"] = _changed(new["deye"]["parts"], "recipe")
    new["deye"]["data"] = {"recipe": {"enter_order": ["b", "a"]}}
    old["deye"]["data"] = {"recipe": {"enter_order": ["a", "b"]}}
    rev = commands.DEYE_CONTROL.recipe_rev
    assert tool.differences(old, new) == [f"deye (recipe_rev {rev} -> {rev}):", "  recipe changed: enter_order"]


def test_a_changed_recipe_field_without_a_new_revision_fails() -> None:
    moved = replace(commands.SOLAX_CONTROL, restore_order=tuple(reversed(commands.SOLAX_CONTROL.restore_order)))
    current = copy.deepcopy(CURRENT)
    current["solax"]["parts"]["recipe"] = tool._hash(tool._canon(moved))
    assert current["solax"]["parts"]["recipe"] != CURRENT["solax"]["parts"]["recipe"]
    assert tool.refused(STORED, current) == ["solax: recipe"]


def test_since_names_a_brand_whose_revision_was_raised_though_its_writes_are_the_same_in_order() -> None:
    old, new = _computed(), _computed()
    new["kostal"]["recipe_rev"] += 1
    assert tool.differences(old, new) == [
        f"kostal (recipe_rev {old['kostal']['recipe_rev']} -> {new['kostal']['recipe_rev']}):",
        "  recipe_rev raised; the same writes in the same order",
    ]
