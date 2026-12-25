"""propose_library_model_paths: registration for the write-guard test (issue 147 contract, issue 719)."""

TOOL = "propose_library_model_paths"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: it reads the library footprints, boards and model files and lets kicad-cli re-save a scratch copy to see what KiCad reads "
    "(tests/test_library_model_paths.py::test_what_is_refused_changes_nothing)"
)
