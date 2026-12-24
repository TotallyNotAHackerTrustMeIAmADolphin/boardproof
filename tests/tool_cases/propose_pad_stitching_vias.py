"""propose_pad_stitching_vias: registration for the write-guard test (issue 147 contract, issue 488)."""

TOOL = "propose_pad_stitching_vias"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: writes only a scratch copy in a TemporaryDirectory, refilled there to measure on KiCad's own fill; the board is never "
    "written (the revision is built only by confirm_pad_stitching_vias)"
)
