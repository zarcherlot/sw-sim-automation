"""Expose the same point comparison to the evaluator and the benchmark skill."""
from pathlib import Path
import sys


_scripts = Path(__file__).resolve().parents[1] / "skills/solidworks-sim-benchmark/scripts"
sys.path.insert(0, str(_scripts))
try:
    from point_reference import *  # Preserve the original evaluation imports.
finally:
    sys.path.pop(0)
