"""confirm_track_cleanup: registration for the write-guard test (issue 147 contract, issue 304)."""

TOOL = "confirm_track_cleanup"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import track_merge
        from tests.test_dangling_copper import _add, _seg
        from tests.test_orphan_footprints import make_board

        board = make_board(tmp_path)
        _add(board, _seg(1, (1, 1), (2, 1)), _seg(2, (2, 1), (3, 1)))
        found = track_merge.propose_track_cleanup(board, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: track_merge.confirm_track_cleanup(board, found["revision_token"]))

    return make
