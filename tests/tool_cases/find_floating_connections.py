"""find_floating_connections: registration for the write-guard test (issue 147 contract, issue 460 item 10)."""

TOOL = "find_floating_connections"
WRITES = False
NOT_WRITING_REASON = (
    "read-only: kicad-cli exports the netlist into a temporary directory and write_layer.load parses it; "
    "nothing in the project is saved (tests/test_floating_connections.py)"
)
WORDING_ALLOWED: dict[str, str] = {}
