"""confirm_pad_stitching_vias: registration for the write-guard test (issue 147 contract, issue 488)."""

TOOL = "confirm_pad_stitching_vias"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import pad_stitching_vias as psv
        from tests.test_pad_stitching_vias import BOTH, board, smd

        pcb = board(tmp_path, *BOTH, smd("U1"))
        found = psv.propose_pad_stitching_vias(pcb, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: psv.confirm_pad_stitching_vias(pcb, found["revision_token"]))

    return make
