"""propose_label_stubs: registration for the write-guard test (issue 147 contract, issue 523 tool)."""

TOOL = "propose_label_stubs"
WRITES = False
WORDING_ALLOWED = {"sheet_tree_incomplete, write_not_verified": "the names of two error codes on a refusal, not a claim"}
NOT_WRITING_REASON = "dry run: reads the project, runs kicad-cli on scratch copies and writes nothing (the stubs are written only by the confirm)"
