"""propose_via_grid: registration for the write-guard test (issue 147 contract, issue 683)."""

TOOL = "propose_via_grid"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only a scratch copy in a TemporaryDirectory, refilled there to plan on KiCad's own fill; the board is never "
    "written (the revision is built only by confirm_pad_stitching_vias)"
)
