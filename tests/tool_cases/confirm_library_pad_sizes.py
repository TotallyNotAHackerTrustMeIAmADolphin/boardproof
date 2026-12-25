"""confirm_library_pad_sizes: registration for the write-guard test (issue 147 contract, issue 696)."""

TOOL = "confirm_library_pad_sizes"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import library_pad_sizes
        from tests.test_thermal_via_pad import project

        board = project(tmp_path)
        found = library_pad_sizes.propose_library_pad_sizes(board, [{"footprint": "EP", "pad": "1", "size_mm": 1.2}], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: library_pad_sizes.confirm_library_pad_sizes(board, found["revision_token"]))

    return make
