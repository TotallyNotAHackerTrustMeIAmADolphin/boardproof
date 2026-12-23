"""confirm_jog_straightening: registration for the write-guard test (issue 147 contract, issue 487)."""

TOOL = "confirm_jog_straightening"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from tests.test_jog_straightening import board, chain

        from boardproof import jog_straightening

        pcb = board(tmp_path, *chain())
        found = jog_straightening.propose_jog_straightening(pcb, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: jog_straightening.confirm_jog_straightening(pcb, found["revision_token"]))

    return make
