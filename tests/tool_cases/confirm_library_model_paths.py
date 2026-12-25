"""confirm_library_model_paths: registration for the write-guard test (issue 147 contract, issue 719)."""

TOOL = "confirm_library_model_paths"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import library_model_paths
        from tests.test_thermal_via_pad import project

        board = project(tmp_path)
        (board.parent / "lib" / "a.wrl").write_text("#VRML V2.0 utf8\n", encoding="utf-8")
        found = library_model_paths.propose_library_model_paths(board, [{"footprint": "EP", "path": "lib/a.wrl"}], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: library_model_paths.confirm_library_model_paths(board, found["revision_token"]))

    return make
