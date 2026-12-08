"""confirm_silk_trim: registration for the write-guard test (issue 147 contract, issue 417)."""

TOOL = "confirm_silk_trim"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import silk_trim
        from tests.test_silk_trim import project

        board = project(tmp_path)
        found = silk_trim.propose_silk_trim(board, ["C_1206"], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: silk_trim.confirm_silk_trim(board, found["revision_token"]))

    return make
