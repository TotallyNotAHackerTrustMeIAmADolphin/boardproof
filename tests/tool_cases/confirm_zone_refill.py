"""confirm_zone_refill: registration for the write-guard test (issue 147 contract, issue 384)."""

TOOL = "confirm_zone_refill"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import zone_refill
        from tests.test_zone_refill import OBSTACLE, _copy

        board = _copy(OBSTACLE, tmp_path)
        found = zone_refill.propose_zone_refill(board, output_dir=tmp_path / "out")
        assert found["status"] == "proposed", found
        return h.Scenario(board, lambda: zone_refill.confirm_zone_refill(board, found["revision_token"]))

    return make
