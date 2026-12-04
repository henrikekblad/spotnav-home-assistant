"""Guards on the site controller's package (`site/site_capacity_controller/`): no module of it grows past
`MAX_LINES` (the one module it was had grown to 7 900), every module is a part the package names, and none imports
the API or the flows (`tests/test_layering.py` checks the whole domain; this keeps the package in it by name)."""

from __future__ import annotations


from tests.test_layering import PACKAGE, UPPER_LAYERS, _imported_modules

CONTROLLER = PACKAGE / "site" / "site_capacity_controller"
#: The most lines one module of the package may have.
MAX_LINES = 1500


def test_the_controller_is_a_package_of_parts() -> None:
    assert (CONTROLLER / "__init__.py").is_file()
    assert not (PACKAGE / "site" / "site_capacity_controller.py").exists()
    assert len(list(CONTROLLER.glob("*.py"))) > 10


def test_no_module_of_the_controller_is_over_the_size_limit() -> None:
    sizes = {path.name: len(path.read_text(encoding="utf-8").splitlines()) for path in CONTROLLER.glob("*.py")}
    over = {name: lines for name, lines in sizes.items() if lines > MAX_LINES}
    assert not over, f"over {MAX_LINES} lines: {over}"


def test_the_controller_never_imports_the_api_or_the_flows() -> None:
    offenders = [
        f"{path.name}:{line} imports {module}"
        for path in sorted(CONTROLLER.glob("*.py"))
        for line, module in _imported_modules(path.read_text(encoding="utf-8"), ("site", "site_capacity_controller"))
        if module.split(".")[0] in UPPER_LAYERS
    ]
    assert not offenders, "\n".join(offenders)


def test_the_check_resolves_the_packages_relative_imports() -> None:
    """From inside the package, `...api` is the integration's API and `..regulator` the site's regulator."""
    source = "from ...api import house\nfrom ..regulator import x\nfrom .core import y\n"
    assert [module for _, module in _imported_modules(source, ("site", "site_capacity_controller"))] == [
        "api",
        "site.regulator",
        "site.site_capacity_controller.core",
    ]
