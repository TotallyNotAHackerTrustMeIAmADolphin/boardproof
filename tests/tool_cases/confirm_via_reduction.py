"""confirm_via_reduction: registration for the write-guard test (issue 147 contract, issue 414)."""

TOOL = "confirm_via_reduction"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import via_reduction
        from tests.test_track_jogs import seg
        from tests.test_via_reduction import _board, _propose, _router

        board = _board(tmp_path)
        found = _propose(board, _router([seg(141, 86.23, 147.5, 85.5)]), output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: via_reduction.confirm_via_reduction(board, found["revision_token"]))

    return make
