"""propose_library_removal: registration for the write-guard test (issue 147 contract, issue 696)."""

TOOL = "propose_library_removal"
WRITES = False
NOT_WRITING_REASON = (
    "dry run: it reads the files of the project and hashes them "
    "(tests/test_library_removal.py::test_a_symbol_its_footprint_and_its_model_go_and_nothing_else compares the source before and after)"
)
