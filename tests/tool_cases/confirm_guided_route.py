"""confirm_guided_route: registration for the write-guard test (issue 147 contract, issue 489)."""

TOOL = "confirm_guided_route"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import guided_route
        from tests.test_guided_route import make_board

        pcb = make_board(tmp_path)
        found = guided_route.propose_guided_route(
            pcb,
            [{"net": "SIG", "start": "R1.1", "end": "R2.1", "layers": ["F.Cu"]}],
            grid_mm=0.5,
            output_dir=tmp_path / "out",
        )
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: guided_route.confirm_guided_route(pcb, found["revision_token"]))

    return make
