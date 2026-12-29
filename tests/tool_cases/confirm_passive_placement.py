"""confirm_passive_placement: registration for the write-guard test (issue 551)."""

TOOL = "confirm_passive_placement"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import passive_placement as pp
        from tests.test_passive_placement import U1, make_board, two

        pcb = make_board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
        found = pp.propose_passive_placement(pcb, ["R1"], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: pp.confirm_passive_placement(pcb, found["revision_token"]))

    return make
