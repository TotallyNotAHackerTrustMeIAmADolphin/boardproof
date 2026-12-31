"""confirm_decoupling_placement: registration for the write-guard test (issue 147 contract, issue 27)."""

TOOL = "confirm_decoupling_placement"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import kicad_cli
        from boardproof import krt_decoupling_placement as kdp
        from tests.test_krt_decoupling_placement import RULE_C3, _stand_in
        from tests.test_krt_decoupling_placement import board as make_board

        board = make_board.__wrapped__(tmp_path)
        kicad_cli.refill_and_save(board)  # with its pour unfilled no move is all clear (issue 894)
        saved = kdp._placer_problem, kdp._run_placer
        kdp._placer_problem, kdp._run_placer = (lambda: None), _stand_in({"C3": RULE_C3})
        try:
            found = kdp.propose_decoupling_placement(board, ["C3"], output_dir=tmp_path / "out")
        finally:
            kdp._placer_problem, kdp._run_placer = saved
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: kdp.confirm_decoupling_placement(board, found["revision_token"]))

    return make
