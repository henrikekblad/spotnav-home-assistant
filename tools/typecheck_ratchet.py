"""Pyright ratchet: fail when a file's error count rises above tools/pyright_baseline.json.

Usage:
    python tools/typecheck_ratchet.py            check (CI)
    python tools/typecheck_ratchet.py --update   rewrite the baseline from the current run
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE = ROOT / "tools" / "pyright_baseline.json"


def current_counts() -> Counter[str]:
    # Pyright looks for imports in the `python` on the PATH, not in the one that runs it: without this, a run outside
    # an activated virtual environment finds no Home Assistant and counts other errors than CI does.
    if importlib.util.find_spec("homeassistant") is None:
        sys.exit("Home Assistant is not installed for this Python: run this with the one that has requirements_test.txt.")
    proc = subprocess.run(
        [sys.executable, "-m", "pyright", "--pythonpath", sys.executable, "--outputjson"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    try:
        report = json.loads(proc.stdout)
    except json.JSONDecodeError:
        sys.exit(f"pyright gave no JSON output:\n{proc.stdout}\n{proc.stderr}")
    counts: Counter[str] = Counter()
    for diag in report.get("generalDiagnostics", []):
        if diag.get("severity") == "error":
            counts[str(Path(diag["file"]).resolve().relative_to(ROOT))] += 1
    return counts


def main() -> int:
    counts = current_counts()
    if "--update" in sys.argv:
        BASELINE.write_text(json.dumps(dict(sorted(counts.items())), indent=2) + "\n")
        print(f"Baseline written: {sum(counts.values())} errors in {len(counts)} files.")
        return 0
    baseline: dict[str, int] = json.loads(BASELINE.read_text())
    worse, better = [], []
    for name in sorted(set(counts) | set(baseline)):
        now, was = counts.get(name, 0), baseline.get(name, 0)
        if now > was:
            worse.append(f"  {name}: {was} -> {now}")
        elif now < was:
            better.append(f"  {name}: {was} -> {now}")
    if worse:
        print("Pyright errors rose (fix them, or run 'python -m pyright' to see them):")
        print("\n".join(worse))
        return 1
    if better:
        print("Pyright errors fell. Lower the baseline: python tools/typecheck_ratchet.py --update")
        print("\n".join(better))
        return 1
    print(f"Pyright ratchet OK: {sum(counts.values())} errors in {len(counts)} files.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
