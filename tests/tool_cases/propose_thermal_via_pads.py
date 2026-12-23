"""propose_thermal_via_pads: registration for the write-guard test (issue 147 contract, issue 467)."""

TOOL = "propose_thermal_via_pads"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: it reads the library footprints and lets kicad-cli re-save a scratch copy to see what KiCad reads "
    "(tests/test_thermal_via_pad.py::test_the_proposal_and_every_refusal_write_nothing)"
)
