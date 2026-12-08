"""confirm_fab_rules: registration for the write-guard test (issue 147 contract, issue 73 tool)."""
from tests._fixture_copy import copy_fixture

TOOL = "confirm_fab_rules"
WRITES = True
WORDING_ALLOWED = {"code write_not_verified": "the name of an error code of the tool's own write check, not a board verdict"}


def scenario(h):
    def make(tmp_path):
        from boardproof import fab_rules

        copy_fixture(h.t_outline.GOLDEN_DIR, tmp_path / "proj")
        board = tmp_path / "proj" / h.t_outline.GOLDEN_NAME
        proposal = fab_rules.propose_fab_rules(board, "jlcpcb", output_dir=tmp_path / "out")
        assert proposal["status"] == "proposed", proposal
        fired = {"violations": [{"description": "boardproof_probe_track"}], "unconnected_items": []}
        return h.Scenario(board, lambda: fab_rules.confirm_fab_rules(board, proposal["revision_token"], drc=lambda p, **_k: fired))

    return make
