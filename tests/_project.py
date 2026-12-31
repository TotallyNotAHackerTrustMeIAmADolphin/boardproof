"""A project file beside a synthetic board. Without one a tool cannot read the board's clearances and says so (issue 894)."""

from __future__ import annotations

import shutil
from pathlib import Path

_PROJECT = Path(__file__).parent / "fixtures" / "simple_led.kicad_pro"


def give_project(pcb: str | Path) -> None:
    shutil.copy(_PROJECT, Path(pcb).with_suffix(".kicad_pro"))
