"""check_symbol_pins_vs_pads: registration for the write-guard test (issue 147 contract, issue 460 item 13)."""

TOOL = "check_symbol_pins_vs_pads"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it walks the sheets with sheet_tree.walk and loads the board with write_layer.load, reading raw pin and pad tokens; "
    "it saves nothing (tests/test_pin_pad_check.py::test_the_simple_led_project_is_clean_and_not_written)"
)
WORDING_ALLOWED: dict[str, str] = {}
