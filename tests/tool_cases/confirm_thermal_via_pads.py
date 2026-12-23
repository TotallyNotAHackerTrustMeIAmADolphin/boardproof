"""confirm_thermal_via_pads: registration for the write-guard test (issue 147 contract, issue 467)."""

TOOL = "confirm_thermal_via_pads"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import thermal_via_pad
        from tests.test_thermal_via_pad import SPEC, project

        board = project(tmp_path)
        found = thermal_via_pad.propose_thermal_via_pads(board, [SPEC], output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: thermal_via_pad.confirm_thermal_via_pads(board, found["revision_token"]))

    return make
