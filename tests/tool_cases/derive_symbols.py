"""derive_symbols: registration for the write-guard test (issue 147 contract, issue 515)."""

TOOL = "derive_symbols"
WRITES = True


WORDING_ALLOWED = {"code write_not_verified": "the name of an error code on a refusal, not a claim"}


def scenario(h):
    def make(tmp_path):
        from boardproof import symbol_derive

        project = h._project(tmp_path)["dir"]
        spec = {"lib_id": "Device:R", "name": "R_3", "stacked_pins": {"1": ["3"]}}
        assert symbol_derive.derive_symbols(str(project), [{**spec, "name": "R_first"}])["ok"] is True
        library = project / "lib" / "derived_symbols.kicad_sym"
        return h.Scenario(library, lambda: symbol_derive.derive_symbols(str(project), [spec]))

    return make
