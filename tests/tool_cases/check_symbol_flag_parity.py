"""check_symbol_flag_parity: registration for the write-guard test (issue 147 contract, issue 290 tool)."""

TOOL = "check_symbol_flag_parity"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the sheets, the board and library footprints with write_layer.load and compares flags with attributes; it saves nothing "
    "(tests/test_symbol_flag_parity.py::test_nothing_is_changed)"
)
