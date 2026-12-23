"""propose_connector_pin_labels: registration for the write-guard test (issue 147 contract, issue 521)."""

TOOL = "propose_connector_pin_labels"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the board and the schematic and writes nothing (the revision is built only by the confirm)"
