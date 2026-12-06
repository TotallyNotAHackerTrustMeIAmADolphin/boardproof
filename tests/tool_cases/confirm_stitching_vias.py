"""confirm_stitching_vias: registration for the write-guard test (issue 147 contract, issue 296)."""

TOOL = "confirm_stitching_vias"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import stitching_vias
        from tests.test_zone_islands import island_board

        board = island_board(tmp_path)
        found = stitching_vias.propose_stitching_vias(board, ["GND"], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: stitching_vias.confirm_stitching_vias(board, found["revision_token"]))

    return make
