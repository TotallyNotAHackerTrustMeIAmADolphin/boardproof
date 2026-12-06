"""propose_stitching_vias: registration for the write-guard test (issue 147 contract, issue 296)."""

TOOL = "propose_stitching_vias"
WRITES = False
NOT_WRITING_REASON = "dry run: runs find_cut_off_zone_areas and writes nothing (the revision is built only by the confirm)"
