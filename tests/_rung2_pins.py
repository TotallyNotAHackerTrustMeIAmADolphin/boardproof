"""The rung-2 pins and the one demo difference the tests know (issue 562).

The pins hold for KiCad's ``demos/pic_programmer`` of the tags 10.0.0 to 10.0.7. The tags 10.0.8 and
10.0.9 differ in ``pic_programmer.kicad_pro`` alone: two empty ``ipc2581`` keys were added, and
``net_colors`` and ``netclass_assignments`` are ``{}`` instead of ``null``. An install of those releases
stages to the pinned board but to another project sha, and a rung-2 run on it is unofficial.
"""

from __future__ import annotations

import warnings
from pathlib import Path

from boardproof import autonomy_run, rung_runner

# Protocol 5 (build ticket 67): the release demo staged through the write layer. Measured the
# same with kicad_tools 0.23.0 and 0.24.0 (the ticket's Answer).
RUNG2_BOARD_PIN = "30fa9aecaece938cc535c72ffbe23158bae145fa49484e4fe0bf8d43438ee3aa"
RUNG2_PROJECT_PIN = "4a0326e79d763ee8be59bf5c012d4e3838599609101788c50ddd3f31db9a12d6"
# Content shas, CRLF read as LF: the changed file, and what that demo stages to. NOT a pin.
DEMO_10_0_8_PRO_SHA = "6030132b7fdb0cf9c00967e173359fb2aeb735b9b6e6ea392fcea84e14c787a3"
DEMO_10_0_8_PROJECT_SHA = "18f0791366349714ba1730d1fa6a2dd3bc2a3b26e15970e4c4192b70be3457e7"
RUNG2_PROJECT_MISMATCH = ("source project (rules, project settings, libraries) does not match the pinned "
                          "rung fixture for rung 2")


def assert_rung2_staging(source: Path, staged: dict) -> None:
    """``source``, staged by ``evals/rung2/stage_input.py`` as ``staged``, gives the rung-2 pins and
    rung 2 accepts it. The one exception is the demo of KiCad 10.0.8 and 10.0.9, recognised by the
    content of its ``.kicad_pro`` and never by a version number: it must give the pinned board and
    exactly its own recorded project sha, and rung 2 must refuse it as the pinned fixture. Any other
    content is held to the pins and fails. The shas are computed again from the staged board."""
    pcb = Path(staged["board"])
    pins = (autonomy_run.board_sha(pcb), autonomy_run.project_sha(pcb))
    reported = (staged["board_sha256"], staged["project_sha256"])
    assert reported == pins, f"stage() reported {reported}, the staged board gives {pins}"
    pro_sha = rung_runner.content_sha256(Path(source) / "pic_programmer.kicad_pro")
    changed_demo = pro_sha == DEMO_10_0_8_PRO_SHA
    expected = (RUNG2_BOARD_PIN, DEMO_10_0_8_PROJECT_SHA if changed_demo else RUNG2_PROJECT_PIN)
    assert pins == expected, (
        f"staged (board, project) {pins}, expected {expected}; source pic_programmer.kicad_pro {pro_sha}; "
        "the pins are for the demo of KiCad 10.0.0 to 10.0.7")
    reasons = autonomy_run._rung_reasons(2, *pins, rung_runner.load_protocol())
    assert reasons == ([RUNG2_PROJECT_MISMATCH] if changed_demo else []), reasons
    if changed_demo:
        warnings.warn("the rung-2 project pin was not reproduced here: this pic_programmer.kicad_pro is the one "
                      "of KiCad 10.0.8 and 10.0.9, the pin is for the demo of 10.0.0 to 10.0.7 (issue 562); staged "
                      f"project sha {pins[1]}, pinned {RUNG2_PROJECT_PIN}",
                      stacklevel=2)
