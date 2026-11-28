"""The site controller's host Protocol (`site/site_capacity_controller/host.py`): what `tools/site_host_protocol.py`
writes from the package as it stands, every mixin derives from it for the type checker alone, and at run time the
class is made of its mixins only."""

from __future__ import annotations

import ast
import importlib.util
import sys
from pathlib import Path
from typing import Protocol

from custom_components.spotnav.site.site_capacity_controller import SiteCapacityController
from custom_components.spotnav.site.site_capacity_controller.host import SiteHost

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "site_host_protocol.py"


def _tool():
    spec = importlib.util.spec_from_file_location("site_host_protocol", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_protocol_is_what_the_tool_writes() -> None:
    tool = _tool()
    assert tool.HOST.read_text(encoding="utf-8") == tool.protocol_source(), (
        "host.py is out of date: python tools/site_host_protocol.py"
    )


def test_every_mixin_derives_from_the_host_for_the_type_checker_only() -> None:
    tool = _tool()
    for path in sorted(tool.PKG.glob("*.py")):
        if path.stem in (*tool.NOT_MIXINS, "core"):
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"))
        classes = [node for node in tree.body if isinstance(node, ast.ClassDef)]
        assert [ast.unparse(base) for cls in classes for base in cls.bases] == ["_Host"], path.name
        assert "from .host import SiteHost as _Host" in path.read_text(encoding="utf-8"), path.name


def test_at_run_time_the_controller_is_its_mixins_only() -> None:
    assert SiteHost not in SiteCapacityController.__mro__
    assert Protocol not in SiteCapacityController.__mro__
    for base in SiteCapacityController.__bases__:
        assert base.__bases__ == (object,), base


def test_every_method_of_the_protocol_is_the_controllers() -> None:
    declared = {name for name, value in vars(SiteHost).items() if callable(value) or isinstance(value, property)}
    missing = sorted(name for name in declared if not name.startswith("__") and not hasattr(SiteCapacityController, name))
    assert not missing, missing
