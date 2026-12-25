"""propose_add_or_merge_zones: registration for the write-guard test (issue 147 contract, issue 634)."""

TOOL = "propose_add_or_merge_zones"
WRITES = False
NOT_WRITING_REASON = "dry run: plans the zones from the raw board and writes nothing (the revision is built only by confirm_zone_outline_edits)"
