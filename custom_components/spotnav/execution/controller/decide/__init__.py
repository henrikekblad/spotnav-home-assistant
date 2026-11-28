"""The charging controller's decisions as pure functions: the functional core its mixins (`execution/controller/`) are
the shell of.

Each module here takes what a decision reads (readings, settings, the plan, the controller's state) as plain values or
small frozen dataclasses, and answers what to do (or the state that follows); the mixin of the same name reads those
values, calls it and carries the answer out (the writes, the stops, the timers, the logs, the saves). Nothing here
reads Home Assistant, a clock or the controller itself, so each decision is tested on its own, table by table
(`tests/test_charger_decide_*.py`). No Home Assistant import anywhere in this package, nor in what it imports
(`tests/test_charger_decide_pure.py`).
"""
