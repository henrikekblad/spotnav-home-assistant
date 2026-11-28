"""Ratchet on broad excepts: `except Exception` and bare `except:` per module.

A module may never gain one. When a module loses some, lower the baseline:
    python tests/test_broad_except_ratchet.py --update
"""

from __future__ import annotations

import ast
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "custom_components" / "spotnav"
BASELINE = Path(__file__).with_name("broad_except_baseline.json")


def _is_broad(handler: ast.ExceptHandler) -> bool:
    kind = handler.type
    if kind is None:
        return True
    names = kind.elts if isinstance(kind, ast.Tuple) else [kind]
    return any(isinstance(n, ast.Name) and n.id == "Exception" for n in names)


def count_broad_excepts() -> dict[str, int]:
    counts: dict[str, int] = {}
    for path in sorted(PACKAGE.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        n = sum(1 for node in ast.walk(tree) if isinstance(node, ast.ExceptHandler) and _is_broad(node))
        if n:
            counts[path.relative_to(ROOT).as_posix()] = n
    return counts


def test_broad_excepts_do_not_rise_and_baseline_is_tight() -> None:
    baseline: dict[str, int] = json.loads(BASELINE.read_text())
    counts = count_broad_excepts()
    rose, fell = [], []
    for name in sorted(set(counts) | set(baseline)):
        now, was = counts.get(name, 0), baseline.get(name, 0)
        if now > was:
            rose.append(f"{name}: {was} -> {now}")
        elif now < was:
            fell.append(f"{name}: {was} -> {now}")
    assert not rose, "Broad excepts rose (catch the specific errors instead):\n" + "\n".join(rose)
    assert not fell, (
        "Broad excepts fell; lower the baseline with "
        "'python tests/test_broad_except_ratchet.py --update':\n" + "\n".join(fell)
    )


if __name__ == "__main__":
    if "--update" in sys.argv:
        result = count_broad_excepts()
        BASELINE.write_text(json.dumps(result, indent=2) + "\n")
        print(f"Baseline written: {sum(result.values())} broad excepts in {len(result)} modules.")
