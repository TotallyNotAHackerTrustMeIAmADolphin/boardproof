"""confirm_testpoint_placement: registration for the write-guard test (issue 147 contract, issue 522)."""

TOOL = "confirm_testpoint_placement"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import testpoint_placement as tpp
        from tests.test_testpoint_placement import SIGNAL, board, tp

        pcb = board(tmp_path, SIGNAL, tp("TP1", "SIG"))
        found = tpp.propose_testpoint_placement(pcb, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: tpp.confirm_testpoint_placement(pcb, found["revision_token"]))

    return make
