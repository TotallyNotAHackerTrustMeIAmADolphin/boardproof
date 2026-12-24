"""confirm_library_footprint_update: registration for the write-guard test (issue 147 contract, issue 292)."""

TOOL = "confirm_library_footprint_update"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import footprint_library_update as flu
        from tests.test_footprint_library_update import project

        board, libdir = project(tmp_path)
        found = flu.propose_library_footprint_update(board, "R1", output_dir=tmp_path / "out", footprint_dirs=[libdir])
        assert found["status"] == "proposed", found
        clean = {"violations": [], "unconnected_items": []}
        return h.Scenario(board, lambda: flu.confirm_library_footprint_update(board, found["revision_token"], drc=lambda p, **k: clean))

    return make
