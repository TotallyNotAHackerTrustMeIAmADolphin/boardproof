"""propose_assembly_variants: registration for the write-guard test (issue 147 contract, issue 418 tool)."""

TOOL = "propose_assembly_variants"
WRITES = False
NOT_WRITING_REASON = "dry run: reads the sheets and the project file and writes nothing (the variants are written only by the confirm)"
