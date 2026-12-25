"""render_board_routing: registration for the write-guard test (issue 147 contract, issue 635 tool)."""

TOOL = "render_board_routing"
WRITES = False
NOT_WRITING_REASON = "reads the board and writes PNGs, drawn in memory, into the caller's output directory (tests/test_board_routing_view.py compares the board's bytes)"
WORDING_ALLOWED: dict[str, str] = {}
