"""confirm_track_widening: registration for the write-guard test (issue 147 contract, issue 295)."""

TOOL = "confirm_track_widening"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import track_widening
        from tests.test_dangling_copper import NET, _add, _seg
        from tests.test_orphan_footprints import make_board

        board = make_board(tmp_path)
        _add(board, _seg(1, (1, 1), (2, 1)))
        clean = {"violations": [], "unconnected_items": []}
        found = track_widening.propose_track_widening(board, [NET], 0.5, output_dir=tmp_path / "out", drc=lambda p: clean)
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: track_widening.confirm_track_widening(board, found["revision_token"], drc=lambda p: clean))

    return make
