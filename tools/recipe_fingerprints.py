"""Each battery recipe's fingerprint: what SpotNav writes to a brand's plant, hashed, beside the recipe's revision
(`BrandControl.recipe_rev`), in `tests/fixtures/battery/recipe_fingerprints.json`.

A recipe's revision is part of the report key from 2 (`control/report.py`'s `_with_revision`, the export shell's
key), so a raised revision makes every plant of the brand check the recipe again, as after a firmware update. The
fingerprint makes that a test instead of a memory: `tests/test_recipe_fingerprints.py` fails when a brand's writes
changed while its revision did not.

A brand's fingerprint is made of parts, each hashed on its own:

* `recipe`: the brand's `BrandControl` (`commands.CONTROLS`, `commands.EXPORT_CONTROLS`) with every field that
  says what is written, how and in which order (roles, entities' matches, services, orders, states, hold variants,
  the phase spec, expiry renewals and silences, write caps, ...), serialised canonically. A state is the writes its
  function returns at a fixed set of rates (and house loads, phase powers); any other function by its name. Fields
  that only document or gate a recipe are left out (`SKIPPED`): notes, `field_tested`, `hardware_test_first`, the
  revision itself, the test's length, an expiry's evidence and the firmware it was measured on.
* what the brand writes outside its `BrandControl` (`commands.RECIPE_EXTRAS`: a Deye's time-of-use table, by its
  maps, budget and pacing), each its own part.
* each golden scenario that writes to the brand's plant: the writes alone, in order, never the logs, times, events
  or digests (so a write moved to a later look changes no part; a revision raised for that is named by `--since`
  as raised with the same writes): the executor's ops (`golden/<rig>.json`: role, method, entity, value, restore, device), the control
  shell's service calls (`control_trace.json`, which is Sigenergy's, and `control_trace_brands.json`), and the
  expiry golden's wanted states and service calls (`expiry_golden.json`).

Left out of every brand's fingerprint: the scenarios whose disturbance is a call that failed or was given up on
(`FAILED_CALL_SCENARIOS`: the golden rigs' `write_raises`, `write_raises_on_hand_back` and `write_times_out`, and the
control shell's `failing_calls`, Sigenergy's and each brand's). They record how the executor reacts to a failed call
(what it retries, when it gives up), not what the recipe writes, and a re-check on a plant never makes a call fail:
a change there is the executor's, tested as such, and no reason for every plant of the brand to check its recipe
again. Every other disturbance stays in: a write the integration drops without an error (`write_drops`), a read-back
that never shows, a device's refusal, a restart (`restart*`, and the shell's `stored_start` and `removed_site`,
which only use a failing call to leave a snapshot in the store), someone else's value, the fuse, the day's cap. The
expiry golden has no scenario of the kind. A stored file from before, which still names such parts, is read
without them (`_kept`).

The battery recipe of a brand is keyed by its name (`sigenergy`), its export-limit control by `export:<brand>`.

Usage:
    python tools/recipe_fingerprints.py                 check the file (as the test does)
    python tools/recipe_fingerprints.py --update        refresh it; refused for a brand whose writes changed while its
                                                        revision did not (raise `recipe_rev` first)
    python tools/recipe_fingerprints.py --rehash        rewrite every hash whatever changed: only when this tool's own
                                                        canonical form changed, never for a recipe
    python tools/recipe_fingerprints.py --since PATH    the brands whose writes differ from a checkout at PATH (a
                                                        read-only `git worktree add PATH <tag>`), with what changed
    python tools/recipe_fingerprints.py --root PATH --dump    the parts of the checkout at PATH as JSON (used by --since)
"""

from __future__ import annotations

import argparse
import dataclasses
import enum
import hashlib
import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
FILE_PATH = Path("tests") / "fixtures" / "battery" / "recipe_fingerprints.json"
UPDATE = "python tools/recipe_fingerprints.py --update"

#: Fields that document or gate a recipe and write nothing: `(class name, field)`.
SKIPPED: frozenset[tuple[str, str]] = frozenset({
    ("BrandControl", "note"),
    ("BrandControl", "field_tested"),
    ("BrandControl", "hardware_test_first"),
    ("BrandControl", "recipe_rev"),
    ("BrandControl", "test_total_s"),
    ("BrandControl", "deadman_must_pass"),
    ("BrandControl", "import_limit_trust"),
    ("BrandControl", "hacs_repo"),
    # Which states mark another system's command before anything is written: it only ever refuses a start.
    ("BrandControl", "foreign_states"),
    # Which hardware-test step opens the sale: it gates the sale, the recipe's writes are its states.
    ("BrandControl", "sale_step"),
    # How the takeover's acknowledgement is asked and whether a reminder is owed: it writes nothing.
    ("BrandControl", "takeover_keeps_mode"),
    # The rating a hardware test judges a reading by, from a role's range: it writes nothing.
    ("BrandControl", "rating_roles"),
    ("BrandControl", "rating_unbounded"),
    ("Expiry", "note"),
    ("Expiry", "evidence"),
    ("Expiry", "measured_on"),
    ("Expiry", "measured_phases"),
    ("Expiry", "integration"),
    ("HoldVariant", "note"),
    ("RecipeVariant", "note"),
    ("AutonomousImport", "why"),
    ("ImportLimitPhases", "field_tested"),
})

#: Fields added after most recipes were fingerprinted that change nothing at their default (`(class name, field)`):
#: left out of the canonical form while they hold it, so adding one leaves every other recipe's hash as it was, and
#: in it as soon as a recipe sets one.
OMITTED_AT_DEFAULT: frozenset[tuple[str, str]] = frozenset({
    ("BrandControl", "battery_volts"),
    ("BrandControl", "action_needs"),
    ("Role", "at_most_found"),
    ("Role", "mirror"),
    ("BrandControl", "fixed_rate_read"),
    ("Expiry", "fallback_confirm"),
    ("BrandControl", "charge_power_bound_signed"),
    ("BrandControl", "stop_leads"),
    ("Role", "sent_by"),
    ("BrandControl", "unread_own"),
    # A service role's call built by its recipe, and the recipe variants by integration release (EcoFlow's timed
    # command): in a recipe's form as soon as it has one.
    ("Role", "call"),
    ("BrandControl", "recipe"),
    ("BrandControl", "recipe_variants"),
    # An expiry's backstop when Home Assistant stops, and a lapse read as a command not obeyed.
    ("Expiry", "backstop"),
    ("Expiry", "lapse_not_obeyed"),
    ("Expiry", "lapse_event"),
    ("Expiry", "lapse_at"),
})

#: The scenarios left out of the fingerprint, by the start of their name (the last part of a part's key): those
#: whose disturbance is a failed or timed-out call (see the module).
FAILED_CALL_SCENARIOS: tuple[str, ...] = ("write_raises", "write_times_out", "failing_calls")


def left_out(part: str) -> bool:
    """Whether a part is a scenario of failed calls (`FAILED_CALL_SCENARIOS`); never the recipe itself."""
    return "/" in part and part.rsplit("/", 1)[-1].startswith(FAILED_CALL_SCENARIOS)


def _kept(parts: Mapping[str, str]) -> dict[str, str]:
    """A stored row's parts without those now left out (a file written before they were)."""
    return {part: value for part, value in parts.items() if not left_out(part)}


#: The inputs a recipe's functions are read at.
RATES_KW = (0.0, 0.5, 1.0, 2.5, 5.0, 10.0)
WATCHDOG_S = 1800
HOUSE_KW = (-3.0, 0.0, 1.5, 6.0)
PHASES_KW = ((1.0, 1.0, 1.0), (2.0, 0.0, 0.0), (-1.0, 0.5, 0.0))


def _call(fn: Callable[..., Any], *args: Any) -> Any:
    try:
        return _canon(fn(*args))
    except Exception as err:  # noqa: BLE001 - a state that refuses an input is part of the recipe too
        return f"raises {type(err).__name__}"


def _function(fn: Callable[..., Any], field: str | None) -> Any:
    """A recipe's function as the writes it returns (`states`, a hold variant's `build`, `house_states`, a phase
    spec's `follow`), any other by its name (a reading's `compose`, `normalize`, `output_phases`)."""
    if field in ("states", "build"):
        return {f"{rate}": _call(fn, rate, WATCHDOG_S) for rate in RATES_KW}
    if field == "house_states":
        return {f"{rate}@{house}": _call(fn, rate, house) for rate in RATES_KW for house in HOUSE_KW}
    if field == "follow":
        return {repr(phases): _call(fn, phases) for phases in PHASES_KW}
    return f"function {getattr(fn, '__module__', '?')}.{getattr(fn, '__qualname__', repr(fn))}"


def _canon(value: Any, field: str | None = None) -> Any:
    """`value` as plain JSON whose dump is the same on every run and every Python."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, enum.Enum):
        return _canon(value.value)
    if isinstance(value, re.Pattern):
        return {"re": value.pattern, "flags": value.flags}
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        name = type(value).__name__
        if name == "Adapter":  # the reading side: detection and facts, never written
            return {"adapter": value.brand}  # type: ignore[attr-defined]
        out: dict[str, Any] = {"<type>": name}
        for item in dataclasses.fields(value):
            if not item.compare or (name, item.name) in SKIPPED:
                continue
            current = getattr(value, item.name)
            if (name, item.name) in OMITTED_AT_DEFAULT and current == _default(item):
                continue
            out[item.name] = _canon(current, item.name)
        return out
    if isinstance(value, Mapping):
        return {str(key): _canon(item, field) for key, item in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (tuple, list)):
        return [_canon(item, field) for item in value]
    if isinstance(value, (set, frozenset)):
        return sorted((_canon(item, field) for item in value), key=lambda item: json.dumps(item, sort_keys=True))
    if callable(value):
        return _function(value, field)
    raise TypeError(f"no canonical form for {type(value).__name__} in {field}")


def _default(item: dataclasses.Field[Any]) -> Any:
    """A dataclass field's default value (its factory's for a mutable one)."""
    if item.default is not dataclasses.MISSING:
        return item.default
    if item.default_factory is not dataclasses.MISSING:
        return item.default_factory()
    return dataclasses.MISSING


def _hash(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _rig_brand(rig: str) -> str:
    """The brand key of a golden rig: `export_<brand>` is the export control, `<brand>_phased` the brand's phased
    control, `<brand>__<recipe>` one of the brand's recipe variants (`BrandControl.recipe_variants`)."""
    if rig.startswith("export_"):
        return f"export:{rig.removeprefix('export_')}"
    return rig.split("__", 1)[0].removesuffix("_phased")


def _golden_writes(fixtures: Path) -> dict[str, dict[str, Any]]:
    """Per brand key, per part, the writes to the plant the golden fixtures pin (see the module)."""
    out: dict[str, dict[str, Any]] = {}

    def put(brand: str, part: str, writes: Any) -> None:
        if not left_out(part):
            out.setdefault(brand, {})[part] = writes

    for path in sorted((fixtures / "golden").glob("*.json")):
        rig = path.stem
        for scenario, trace in json.loads(path.read_text(encoding="utf-8")).items():
            ops = [op for look in trace.get("looks", []) for op in look.get("ops", [])]
            put(_rig_brand(rig), f"golden/{rig}/{scenario}", ops)
    shell = fixtures / "control_trace.json"
    if shell.exists():  # the control shell's trace, recorded for Sigenergy (`test_battery_control_golden`)
        for scenario, rows in json.loads(shell.read_text(encoding="utf-8")).items():
            put("sigenergy", f"control_trace/{scenario}", [row[1:] for row in rows if row[0] == "call"])
    brands = fixtures / "control_trace_brands.json"
    if brands.exists():
        for key, rows in json.loads(brands.read_text(encoding="utf-8")).items():
            put(key.split("/", 1)[0], f"control_trace_brands/{key}", [row[1:] for row in rows if row[0] == "call"])
    expiry = fixtures / "expiry_golden.json"
    if expiry.exists():
        for key, row in json.loads(expiry.read_text(encoding="utf-8")).items():
            brand, _, rest = key.partition("/")
            brand_key = f"export:{brand}" if rest == "export" else brand
            put(brand_key, f"expiry/{key}", {"wanted": row.get("wanted"), "services": row.get("services")})
    return out


def compute(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    """Per brand key: its recipe revision, and its parts with their canonical data (`data`) and hashes."""
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from custom_components.spotnav.battery import commands  # noqa: PLC0415 - from the checkout at `root`

    writes = _golden_writes(root / "tests" / "fixtures" / "battery")
    out: dict[str, dict[str, Any]] = {}
    controls = [(c.brand, c) for c in commands.CONTROLS]
    controls += [(f"export:{c.brand}", c) for c in commands.EXPORT_CONTROLS]
    for key, control in controls:
        extras = getattr(commands, "RECIPE_EXTRAS", {}).get(key, {})
        data = {
            "recipe": _canon(control), **{part: _canon(value) for part, value in extras.items()},
            **writes.get(key, {}),
        }
        out[key] = {
            "recipe_rev": control.recipe_rev,
            "data": data,
            "parts": {part: _hash(value) for part, value in sorted(data.items())},
        }
    return out


def entries(computed: Mapping[str, Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """The file's rows: per brand key its revision, its fingerprint (the hash of its parts' hashes) and the parts."""
    return {
        key: {"recipe_rev": row["recipe_rev"], "fingerprint": _hash(row["parts"]), "parts": dict(row["parts"])}
        for key, row in sorted(computed.items())
    }


def load(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    path = root / FILE_PATH
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def _part_changes(old: Mapping[str, str], new: Mapping[str, str]) -> tuple[list[str], list[str], list[str]]:
    """The parts changed, removed and added from `old` to `new`."""
    changed = sorted(part for part in old.keys() & new.keys() if old[part] != new[part])
    return changed, sorted(old.keys() - new.keys()), sorted(new.keys() - old.keys())


def problems(stored: Mapping[str, Mapping[str, Any]], current: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """What is wrong with the stored file against the recipes and goldens now; empty when it is in step."""
    out: list[str] = []
    for key in sorted(stored.keys() - current.keys()):
        out.append(f"{key} has no recipe any more: refresh with `{UPDATE}`")
    for key, row in sorted(current.items()):
        old = stored.get(key)
        if old is None:
            out.append(f"{key} is a new recipe: refresh with `{UPDATE}`")
            continue
        rev, old_rev = row["recipe_rev"], old["recipe_rev"]
        changed, removed, added = _part_changes(_kept(old["parts"]), row["parts"])
        if rev < old_rev:
            out.append(f"{key}'s recipe_rev went down ({old_rev} -> {rev}): a revision only rises")
        elif rev > old_rev:
            out.append(f"{key}'s recipe_rev changed ({old_rev} -> {rev}) without refreshing: run `{UPDATE}`")
        elif changed or removed:
            what = ", ".join(changed + [f"{part} (gone)" for part in removed])
            out.append(
                f"brand {key}'s writes changed ({what}): raise recipe_rev and refresh with `{UPDATE}`"
            )
        elif added:
            out.append(f"{key} has new golden coverage ({', '.join(added)}): refresh with `{UPDATE}`"
                       " (no new revision needed)")
        elif old.get("fingerprint") != row["fingerprint"]:
            out.append(f"{key}'s fingerprint is stale: refresh with `{UPDATE}`")
    return out


def refused(stored: Mapping[str, Mapping[str, Any]], current: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """The brands `--update` refuses: writes changed or gone at the stored revision."""
    out = []
    for key, row in sorted(current.items()):
        old = stored.get(key)
        if old is not None and row["recipe_rev"] == old["recipe_rev"]:
            changed, removed, _added = _part_changes(_kept(old["parts"]), row["parts"])
            if changed or removed:
                out.append(f"{key}: {', '.join(changed + removed)}")
    return out


def write(root: Path, rows: Mapping[str, Any]) -> None:
    (root / FILE_PATH).write_text(json.dumps(rows, indent=1, sort_keys=True) + "\n", encoding="utf-8")


def _field_diff(old: Any, new: Any, path: str = "") -> list[str]:
    """Where two canonical recipes differ, as dotted paths (at most a few levels deep)."""
    if isinstance(old, dict) and isinstance(new, dict) and path.count(".") < 4:
        out: list[str] = []
        for key in sorted(old.keys() | new.keys(), key=str):
            sub = f"{path}.{key}" if path else str(key)
            if key not in old:
                out.append(f"{sub} (added)")
            elif key not in new:
                out.append(f"{sub} (removed)")
            elif old[key] != new[key]:
                out.extend(_field_diff(old[key], new[key], sub))
        return out
    return [] if old == new else [path or "(whole)"]


def since(other_root: Path) -> list[str]:
    """Per brand key whose parts differ between the checkout at `other_root` and this one, what differs."""
    dumped = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "--root", str(other_root), "--dump"],
        check=True, capture_output=True, text=True, cwd=other_root,
    ).stdout
    return differences(json.loads(dumped), compute(ROOT))


def differences(old_all: Mapping[str, Any], new_all: Mapping[str, Any]) -> list[str]:
    """What differs between two computed sets of parts (`compute`), per brand key. Parts left out of the fingerprint
    (`left_out`) are not compared, on either side: a dump that still has them differs in nothing for that."""
    lines: list[str] = []
    for key in sorted(old_all.keys() | new_all.keys()):
        old, new = old_all.get(key), new_all.get(key)
        if old is None or new is None:
            lines.append(f"{key}: {'new' if old is None else 'gone'}")
            continue
        changed, removed, added = _part_changes(_kept(old["parts"]), _kept(new["parts"]))
        if not (changed or removed or added):
            if old["recipe_rev"] != new["recipe_rev"]:
                # A part is the writes in order, never the look each is made in: a revision raised for when a write
                # goes out (a raise held back a look) shows in no part.
                lines.append(f"{key} (recipe_rev {old['recipe_rev']} -> {new['recipe_rev']}):")
                lines.append("  recipe_rev raised; the same writes in the same order")
            continue
        lines.append(f"{key} (recipe_rev {old['recipe_rev']} -> {new['recipe_rev']}):")
        for part in changed:
            if part == "recipe":
                fields = _field_diff(old["data"]["recipe"], new["data"]["recipe"])
                lines.append(f"  recipe changed: {', '.join(fields)}")
            else:
                lines.append(f"  {part} changed")
        lines += [f"  {part} gone" for part in removed]
        lines += [f"  {part} added (new coverage)" for part in added]
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--update", action="store_true")
    parser.add_argument("--rehash", action="store_true")
    parser.add_argument("--since", type=Path)
    parser.add_argument("--root", type=Path, default=ROOT)
    parser.add_argument("--dump", action="store_true")
    args = parser.parse_args(argv)
    root = args.root.resolve()
    if args.dump:
        print(json.dumps(compute(root), sort_keys=True))
        return 0
    if args.since is not None:
        lines = since(args.since.resolve())
        print("\n".join(lines) if lines else "no brand's writes differ")
        return 0
    current = entries(compute(root))
    stored = load(root)
    if args.rehash:
        write(root, current)
        return 0
    if args.update:
        refusals = refused(stored, current)
        if refusals:
            print("refused: these brands' writes changed at the same recipe_rev; raise it first:")
            print("\n".join(f"  {line}" for line in refusals))
            return 1
        write(root, current)
        return 0
    found = problems(stored, current)
    print("\n".join(found) if found else "recipe fingerprints in step")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
