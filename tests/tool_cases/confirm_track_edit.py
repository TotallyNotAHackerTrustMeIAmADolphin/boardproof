"""confirm_track_edit: registration for the write-guard test (issue 147 contract, issue 298)."""

TOOL = "confirm_track_edit"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import track_edit
        from tests.test_dangling_copper import NET, _add, _seg
        from tests.test_orphan_footprints import make_board

        board = make_board(tmp_path)
        _add(board, _seg(1, (1, 1), (2, 1)))
        window = {"net": NET, "layer": "F.Cu", "x_min": 0, "y_min": 0, "x_max": 3, "y_max": 2, "expected": 1}
        found = track_edit.propose_track_window_clear(board, [window], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: track_edit.confirm_track_edit(board, found["revision_token"]))

    return make
