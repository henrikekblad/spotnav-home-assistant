"""The charging controller stays a package of parts (`execution/controller/`): no module of it grows past `MAX_LINES`.

The controller was one file of 7 700 lines before it was split by responsibility; a part that grows past the bound is
split again (a mixin of its own, beside the others), never let grow back into one file. Its pure decisions
(`decide/`) are held to the same bound."""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "custom_components" / "spotnav" / "execution" / "controller"
MAX_LINES = 1500


def test_the_controller_is_a_package() -> None:
    assert (PACKAGE / "__init__.py").is_file()
    assert not PACKAGE.with_suffix(".py").exists()


@pytest.mark.parametrize(
    "path", sorted(PACKAGE.rglob("*.py")), ids=lambda path: str(path.relative_to(PACKAGE))
)
def test_no_module_of_the_controller_is_over_the_bound(path: Path) -> None:
    lines = path.read_text(encoding="utf-8").count("\n")
    assert lines <= MAX_LINES, f"{path.name}: {lines} lines, over {MAX_LINES}: split it by responsibility"
