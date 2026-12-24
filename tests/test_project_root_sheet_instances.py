"""Issue 211: a new project writes the root (sheet_instances (path ...)) as "/", the form KiCad writes.

kicad_tools writes "/<root sheet uuid>" there; KiCad 10.0.7 loads both, the KiCad 11 nightly rejects
the uuid form ("malformed root sheet instance path"). Facts are read from the saved file's S-expression
through the write layer; nothing here edits KiCad text.
"""

from __future__ import annotations

import pytest

from boardproof import kicad_cli, write_layer
from boardproof.toolsets import project as project_toolset


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def test_the_guard_refuses_a_tree_without_exactly_one_root_path(tmp_path):
    from kicad_tools.schematic.models.schematic import Schematic

    good = Schematic(title="t", project_name="t").to_sexp()
    none = write_layer.parse_string(good)
    none.children[:] = [c for c in none.children if c.is_atom or c.name != "sheet_instances"]
    with pytest.raises(write_layer.WriteLayerError) as zero:
        project_toolset._set_root_sheet_instance_path(none)
    assert zero.value.code == "root_sheet_instance_missing"
    assert "found 0" in str(zero.value)

    two = write_layer.parse_string(good)
    si = next(c for c in two.children if not c.is_atom and c.name == "sheet_instances")
    si.children.append(si.children[0])
    with pytest.raises(write_layer.WriteLayerError) as many:
        project_toolset._set_root_sheet_instance_path(two)
    assert many.value.code == "root_sheet_instance_missing"
    assert "found 2" in str(many.value)


def test_a_refused_schematic_leaves_no_project_file_behind(tmp_path, monkeypatch):
    def broken(root):
        raise write_layer.WriteLayerError("root_sheet_instance_missing", "expected one, found 0; nothing was written")

    monkeypatch.setattr(project_toolset, "_set_root_sheet_instance_path", broken)
    with pytest.raises(write_layer.WriteLayerError):
        project_toolset._project_create(str(tmp_path / "p"), "demo")
    assert not list((tmp_path / "p").glob("demo.*"))
