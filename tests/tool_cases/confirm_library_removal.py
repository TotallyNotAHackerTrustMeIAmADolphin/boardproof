"""confirm_library_removal: registration for the write-guard test (issue 147 contract, issue 696)."""

TOOL = "confirm_library_removal"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import library_removal
        from tests.test_library_removal import project

        board = project(tmp_path)
        found = library_removal.propose_library_removal(board, ["OLD"], ["OLD"], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: library_removal.confirm_library_removal(board, found["revision_token"]))

    return make
