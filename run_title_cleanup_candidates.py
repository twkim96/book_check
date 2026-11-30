#!/usr/bin/env python3
"""Compatibility entry point for the read-only 1.2.7 title audit."""

from pathlib import Path
import importlib
import runpy
import sys


BACKEND = Path(__file__).resolve().parent / "backend"
sys.path.insert(0, str(BACKEND))
IMPLEMENTATION = BACKEND / "title_cleanup_candidates.py"

if __name__ == "__main__":
    runpy.run_path(str(IMPLEMENTATION), run_name="__main__")
else:
    # Alias the one top-level backend module instead of loading a second copy:
    # its process-local locks and registries must stay single.
    sys.modules[__name__] = importlib.import_module(IMPLEMENTATION.stem)
