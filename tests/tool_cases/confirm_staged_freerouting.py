"""confirm_staged_freerouting: registration for the write-guard test (issue 525)."""

TOOL = "confirm_staged_freerouting"
WRITES = True


def scenario(h):
    def make(tmp_path):
        from boardproof import freerouting_staged as fs

        pcb = tmp_path / "board.kicad_pcb"
        from tests.test_freerouting_staged import _make_synthetic_project

        pcb = _make_synthetic_project(tmp_path)
        token = fs._PENDING.issue(
            pcb,
            {
                "out_dir": str(tmp_path / "out"),
                "trace_specs": [],
                "via_specs": [],
                "expected_copper": [],
                "stages": [],
                "dsn_warnings": [],
                "plateau_hints": [],
            },
        )
        return h.Scenario(
            pcb,
            lambda: fs.confirm_staged_freerouting(
                pcb,
                token,
                drc=lambda _p: {"violations": [], "unconnected_items": []},
            ),
        )

    return make
