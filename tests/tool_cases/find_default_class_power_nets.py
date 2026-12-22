"""find_default_class_power_nets: registration for the write-guard test (issue 147 contract, issue 539)."""

TOOL = "find_default_class_power_nets"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: it loads the board with write_layer.load, the project with board_rules._read_project and the rules file "
    "as bytes; it saves nothing (tests/test_default_class_nets.py::test_the_list_is_capped_with_full_counts_and_nothing_is_written)"
)
