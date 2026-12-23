"""confirm_connector_pin_labels: registration for the write-guard test (issue 147 contract, issue 521)."""

TOOL = "confirm_connector_pin_labels"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from unittest import mock

        from boardproof import connector_pin_labels as cpl
        from tests.test_connector_pin_labels import SHEET, _board, _header, _out, _sch

        board = _board(tmp_path, "b", [_header()])
        netlist = mock.patch.object(cpl, "_read_schematic", lambda path, exporter: _sch())

        def call():
            with netlist:
                return cpl.confirm_connector_pin_labels(board, found["revision_token"])

        with netlist:
            found = cpl.propose_connector_pin_labels(board, ["J9"], SHEET, _out(board))
        assert found["status"] == "proposed", found
        return h.Scenario(board, call)

    return make
