"""check_net_voltage_limits: registration for the write-guard test (issue 147 contract, issue 625 tool)."""

TOOL = "check_net_voltage_limits"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: kicad-cli exports the netlist of a copy in a temporary directory (spice_compare.project_netlist); "
    "nothing in the project is saved (tests/test_net_voltage_limits.py compares its bytes)"
)
WORDING_ALLOWED: dict[str, str] = {}
