"""The netlist census of the builder tools holds every sheet below the edited one, or the write is refused (issue 616).

``hw/mid.kicad_sch`` is a sheet of the project ``demo`` and uses ``../shared.kicad_sch`` beside the root sheet. The census of
``mid`` left that child out, so ``add_wires`` reported a join with the child's net as a rename. Graded with real kicad-cli.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_authoring, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._table import pick
from tests._fixture_copy import copy_fixture
from tests.rename_fixture import tools as make_tools

HARMLESS = {
    "add_symbols": [{"lib_id": "Device:R", "x": 152.4, "y": 152.4, "ref": "R9038", "value": "1k"}],
    "add_wires": [{"p1": [12.7, 12.7], "p2": [17.78, 12.7], "route": "direct"}],
    "add_junctions": [[12.7, 12.7]],
    "add_labels": [{"kind": "label", "text": "T38", "x": 12.7, "y": 12.7}],
}


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture
def tools() -> dict:
    return make_tools()


def _ok(result: dict) -> dict:
    assert result["status"] == "ok", result
    return result


def _pins(tools: dict, sheet: Path, ref: str) -> list[tuple[float, float]]:
    pins = tools["get_symbol_pins"](str(sheet), [ref], compact=True)["pins"]
    return [(p["x"], p["y"]) for p in sorted(pins, key=lambda p: p["number"])]


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return _project(tmp_path_factory.mktemp("template"), make_tools()).parent.parent


@pytest.fixture
def mid(template, tmp_path) -> Path:
    """``_project`` with the child above mid's folder."""
    copy_fixture(template, tmp_path / "proj")
    return tmp_path / "proj" / "hw" / "mid.kicad_sch"


def _project(tmp_path: Path, tools: dict, child: str = "../shared.kicad_sch") -> Path:
    """demo.kicad_sch uses hw/mid.kicad_sch (R3), which uses ``child`` (R1, pin 1 on the sheet pin A); returns mid."""
    made = project_toolset._project_create(str(tmp_path / "proj"), "demo")
    assert made["status"] == "created", made
    root = Path(made["schematic_path"])
    (root.parent / "hw").mkdir()
    mid, below = root.parent / "hw" / "mid.kicad_sch", (root.parent / "hw" / child).resolve()
    _ok(sheet_authoring.create_sheets(str(root), [{"file": "hw/mid.kicad_sch"}, {"file": below.relative_to(root.parent.resolve()).as_posix()}]))
    for sheet, ref in ((below, "R1"), (mid, "R3")):
        _ok(tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 50.8, "y": 50.8, "ref": ref, "value": "1k"}]))
    x, y = _pins(tools, below, "R1")[0]
    _ok(tools["add_labels"](str(below), [{"kind": "hier", "text": "A", "x": x, "y": y, "snap": False, "stub": False}]))
    pin = [{"name": "M", "direction": "input"}]
    _ok(sheet_authoring.add_sheet_symbols(str(root), [{"file": "hw/mid.kicad_sch", "name": "Mid", "x": 101.6, "y": 50.8, "pins": pin}]))
    pin = [{"name": "A", "direction": "input"}]
    _ok(sheet_authoring.add_sheet_symbols(str(mid), [{"file": child, "name": "Below", "x": 101.6, "y": 50.8, "pins": pin}]))
    return mid


def _files(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def _census_refs(sheet: Path) -> list[str]:
    return sorted(schematic_toolset._netlist_census(sheet)["refs"])


def _refused(tools: dict, mid: Path, why: str, only: str | None = None) -> None:
    """Every tool that relies on the census refuses with ``why`` and leaves every file as it was."""
    before = _files(mid.parent.parent)
    for name, specs in HARMLESS.items():
        if only in (None, name):
            result = tools[name](str(mid), specs)
            assert result["ok"] is False and result["status"] == "incomplete" and result["code"] == "sheet_tree_incomplete", (name, result)
            assert why in result["reason"] and "nothing was written" in result["reason"], (name, result)
    assert _files(mid.parent.parent) == before


@pytest.mark.parametrize("tool", pick(sorted(HARMLESS), 2))
def test_the_four_tools_write_beside_a_child_above(mid, tools, tool):
    assert "sheets_without_file" not in _ok(tools[tool](str(mid), HARMLESS[tool]))
    assert set(_census_refs(mid)) == {"R1", "R3"} | ({"R9038"} if tool == "add_symbols" else set())


def test_a_label_with_a_stub_beside_a_child_without_a_file_is_accepted(mid, tools):
    (mid.parent.parent / "shared.kicad_sch").unlink()
    x, y = _pins(tools, mid, "R3")[0]
    result = _ok(tools["add_labels"](str(mid), [{"kind": "label", "text": "SIG", "x": x, "y": y, "snap": False}]))
    assert len(result["stubs"]) == 1 and result["sheets_without_file"][0]["file"] == "../shared.kicad_sch"


@pytest.mark.parametrize("name", ["a\tb.kicad_sch", "a\u2028b.kicad_sch", "$(X).kicad_sch", "@{1+1}.kicad_sch", "a/..", "."])
def test_a_name_outside_the_measured_form_is_not_taken_as_written(name):
    assert not sheet_tree._read_as_written(name)


def test_a_load_check_that_could_not_run_is_not_called_a_missing_sheet(mid, tools, monkeypatch):
    def fails(*_args, **_kwargs):
        raise write_layer.WriteLayerError("kicad_cli_unavailable", "no kicad-cli")

    monkeypatch.setattr(write_layer, "parse_check", fails)
    before = _files(mid.parent.parent)
    result = tools["add_wires"](str(mid), HARMLESS["add_wires"])
    assert result["status"] == "incomplete" and "kicad_cli_unavailable" in result["reason"] and "code" not in result, result
    assert _files(mid.parent.parent) == before


def test_dots_behind_a_folder_link_refuse_the_write(mid, tools):
    """KiCad takes ``hw/..`` for the project folder; the file system takes the folder above the link's target."""
    project = mid.parent.parent
    (project / "deep" / "er").mkdir(parents=True)
    (project / "hw").rename(project / "deep" / "er" / "hw")
    try:
        (project / "hw").symlink_to(project / "deep" / "er" / "hw", target_is_directory=True)
    except OSError:
        pytest.skip("this system does not let the test make links")
    shutil.copyfile(project / "shared.kicad_sch", project / "deep" / "er" / "shared.kicad_sch")
    _refused(tools, mid, "folder link", "add_wires")


@pytest.mark.parametrize("tool", ["fix_annotation"])
def test_a_child_sheet_with_a_child_above_names_the_root_sheet_to_call(mid, tools, tool):
    root = mid.parent.parent / "demo.kicad_sch"
    args = ({"R3": "Resistor_SMD:R_0402_1005Metric"},) if tool == "assign_footprints" else ()
    before = _files(root.parent)
    result = tools[tool](str(mid), *args)
    assert result["status"] == "incomplete", result
    assert "sheet file outside the project: ../shared.kicad_sch" in result["reason"]
    assert f"mid.kicad_sch is a child sheet: call it on the project's root sheet, {root}" in result["reason"]
    assert _files(root.parent) == before
    assert "outside the project" not in str(tools[tool](str(root), *args))


def test_without_a_project_around_the_reason_claims_no_root(mid, tools):
    (mid.parent.parent / "demo.kicad_pro").unlink()
    reason = tools["check_connectivity"](str(mid))["reason"]
    assert "if mid.kicad_sch is a child sheet, call it on the project's root sheet" in reason and "demo" not in reason
