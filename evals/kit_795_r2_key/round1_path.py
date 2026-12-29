"""Puts round 1's key folder on sys.path: imported before `score`."""

import sys
from pathlib import Path

FOLDER = Path(__file__).resolve().parent.parent / "kit_795_key"
sys.path.insert(0, str(FOLDER))
