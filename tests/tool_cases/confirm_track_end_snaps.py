"""confirm_track_end_snaps: registration for the write-guard test (issue 147 contract, issue 486)."""

TOOL = "confirm_track_end_snaps"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import track_end_snaps
        from tests.test_track_end_snaps import board, seg

        pcb = board(tmp_path, seg(140, 80, 145, 80), seg(145.005, 80, 147, 80))
        found = track_end_snaps.propose_track_end_snaps(pcb, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(pcb, lambda: track_end_snaps.confirm_track_end_snaps(pcb, found["revision_token"]))

    return make
