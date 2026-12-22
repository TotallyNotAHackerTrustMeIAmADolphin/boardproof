"""confirm_zone_outline_edits: registration for the write-guard test (issue 147 contract, issue 560)."""

TOOL = "confirm_zone_outline_edits"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import zone_outline_edit
        from tests.test_zone_outline_edit import A, TAB, _two

        board = _two(tmp_path)
        found = zone_outline_edit.propose_zone_outline_edits(board, [{"uuid": A, "add_rect": TAB}], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: zone_outline_edit.confirm_zone_outline_edits(board, found["revision_token"]))

    return make
