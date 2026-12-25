"""propose_library_pad_sizes: registration for the write-guard test (issue 147 contract, issue 696)."""

TOOL = "propose_library_pad_sizes"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: it reads the library footprints and boards and lets kicad-cli re-save a scratch copy to see what KiCad reads "
    "(tests/test_library_pad_sizes.py::test_what_is_refused_changes_nothing)"
)
