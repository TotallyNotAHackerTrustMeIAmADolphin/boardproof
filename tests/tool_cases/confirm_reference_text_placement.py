"""confirm_reference_text_placement: registration for the write-guard test (issue 147 contract, build ticket 415)."""

TOOL = "confirm_reference_text_placement"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import reference_text_placement as rtp
        from tests.test_reference_text_placement import _board, _fp, _out

        board = _board(tmp_path, "b", [_fp("R9", (148, 92, 0))])
        found = rtp.propose_reference_text_placement(board, ["R9"], output_dir=_out(tmp_path))
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: rtp.confirm_reference_text_placement(board, found["revision_token"]))

    return make
