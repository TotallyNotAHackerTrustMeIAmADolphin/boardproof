"""report_copper_resistance: registration for the write-guard test (issue 147 contract, issue 561)."""

TOOL = "report_copper_resistance"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw stackup, pad, drill, segment, via and filled_polygon tokens; the "
    "zone refill runs on a scratch copy (tests/test_copper_resistance.py::test_a_real_kicad_fill_is_solved); image_dir gets PNGs only"
)
WORDING_ALLOWED: dict[str, str] = {}
