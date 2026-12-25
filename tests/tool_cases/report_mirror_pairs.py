"""report_mirror_pairs: registration for the write-guard test (issue 147 contract, issue 629)."""

TOOL = "report_mirror_pairs"
WRITES = False
NOT_WRITING_REASON = "read-only: it loads the board once with write_layer.load and compares positions in memory; it calls no program and saves nothing"
