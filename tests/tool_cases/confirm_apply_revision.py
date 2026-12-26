"""confirm_apply_revision: registration for the write-guard test (issue 745)."""

TOOL = "confirm_apply_revision"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import apply_revision
        from tests.test_apply_revision import _make_board_and_revision

        src, rev = _make_board_and_revision(tmp_path)
        found = apply_revision.propose_apply_revision(src, rev)
        assert found["status"] == "proposed", found
        return h.Scenario(src, lambda: apply_revision.confirm_apply_revision(src, found["revision_token"]))

    return make
