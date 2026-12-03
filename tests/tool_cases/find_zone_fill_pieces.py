"""find_zone_fill_pieces: registration for the write-guard test (issue 147 contract, issue 310)."""

TOOL = "find_zone_fill_pieces"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load and reads raw zone, filled_polygon, via and pad tokens; it saves nothing "
    "(tests/test_zone_fill_pieces.py::test_the_board_is_not_changed)"
)
WORDING_ALLOWED: dict[str, str] = {}
