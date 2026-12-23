"""check_vias_in_pads: registration for the write-guard test (issue 147 contract, issue 467 tool)."""

TOOL = "check_vias_in_pads"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and lets kicad-cli plot into a TemporaryDirectory; it saves "
    "nothing (tests/test_pad_vias.py::test_the_check_never_writes)"
)
