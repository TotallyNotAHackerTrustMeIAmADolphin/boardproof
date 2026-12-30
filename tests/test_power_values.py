"""add_labels, kind power: the value, the net it gives and the place of its text (GitHub issue 701, points 2 and 3).

The net names are read from kicad-cli's netlist of the written sheet, on the pin of a resistor the power symbol sits on.
"""

from __future__ import annotations

import copy
import shutil
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, outside_changes, power_values, sheet_editing as se, symbol_libs, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests import _kicad_faults as faults
from tests.rename_fixture import copy_of, nets
from tests.test_census_whole import _name_tops


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


@pytest.fixture(scope="module")
def template(tmp_path_factory, tools) -> Path:
    """R1 and R2 with their pin 1 at (50.8, 46.99) and (76.2, 46.99)."""
    sheet = Path(project_toolset._project_create(str(tmp_path_factory.mktemp("t701p") / "p"), "demo")["schematic_path"])
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "ref": f"R{i + 1}", "x": 50.8 + 25.4 * i, "y": 50.8, "value": "1k"} for i in range(2)])["status"] == "ok"
    return sheet


@pytest.fixture
def sch(template, tmp_path) -> Path:
    return copy_of(template, tmp_path / "p")


def _power(x: float, y: float = 46.99, text: str = "power:+3.3VA", **more) -> dict:
    return {"kind": "power", "text": text, "x": x, "y": y, **more}


def _net(sch: Path, node: str) -> str:
    return next(name for name, pins in nets(sch).items() if node in pins)


def test_the_value_names_the_net_and_the_other_value_is_named(sch, tools):
    out = tools["add_labels"](str(sch), [_power(50.8, value="+3V3A")])
    assert out["status"] == "ok" and _net(sch, "R1.1") == "+3V3A", out
    assert out["power"] == [{"lib_id": "power:+3.3VA", "value": "+3V3A", "nets": ["+3V3A"], "specs": [0]}]
    before = sch.read_bytes()
    dry = tools["add_labels"](str(sch), [_power(76.2)], dry_run=True)
    assert sch.read_bytes() == before
    out = tools["add_labels"](str(sch), [_power(76.2)])
    assert _net(sch, "R2.1") == "+3.3VA", "a call without value keeps the net name it always had"
    assert out["power"] == dry["power"] == [{"lib_id": "power:+3.3VA", "value": "+3.3VA", "nets": ["+3.3VA"], "specs": [0], "other_values": {"+3V3A": 1}}]


def test_a_stronger_name_a_flag_and_two_values_in_one_call(sch, tools):
    assert tools["add_labels"](str(sch), [{"kind": "global", "text": "RAIL", "x": 50.8, "y": 46.99, "stub": False}])["status"] == "ok"
    out = tools["add_labels"](str(sch), [_power(50.8, value="VX"), _power(76.2, value="A/B"), _power(101.6, value="VY"), _power(127.0, text="power:PWR_FLAG")])
    assert out["status"] == "ok", out
    assert _net(sch, "R1.1") == "RAIL" and _net(sch, "R2.1") == "A{slash}B"
    first, slash, alone, flag = out["power"]
    assert (first["nets"], first["specs"], first["other_values"]) == (["RAIL"], [0], {"A/B": 1, "VY": 1}) and "another name" in first["note"]
    assert (slash["nets"], slash["other_values"]) == (["A{slash}B"], {"VX": 1, "VY": 1}) and "note" not in slash
    assert (alone["nets"], alone["specs"]) == (["VY"], [2]) and "note" not in alone, "a power symbol on nothing has its net too"
    assert flag["nets"] == [] and "names no net" in flag["note"]


def _local_library(folder: Path) -> None:
    """mine:LOC, a power symbol of its sheet only (power local) whose Value LOCV is not its name, made from the stock +3.3VA."""
    stock = write_layer.load(symbol_libs.kicad_symbol_dirs()[0] / "power.kicad_sym")
    entry = copy.deepcopy(next(e for e in stock.find_children("symbol") if e.get_string(0) == "+3.3VA"))
    for node in (entry, *entry.find_children("symbol")):
        write_layer.set_string(node, 0, node.get_string(0).replace("+3.3VA", "LOC"))
    write_layer.set_string(se._property(entry, "Value"), 1, "LOCV")
    entry.find_children("power")[0].children[:] = [write_layer.symbol("local")]
    library = write_layer.parse_string('(kicad_symbol_lib (version 20241209) (generator "boardproof"))')
    library.children.append(entry)
    write_layer.save(library, folder / "mine.kicad_sym")
    table = b'(sym_lib_table (version 7) (lib (name "mine")(type "KiCad")(uri "${KIPRJMOD}/mine.kicad_sym")(options "")(descr "")))'
    write_layer.save_bytes(table, folder / "sym-lib-table", verify=lambda temp: write_layer.same_bytes(temp, table))


def test_a_symbol_of_its_sheet_only_on_a_sheet_used_twice_and_a_value_on_the_root(sch, tools):
    _local_library(sch.parent)
    assert tools["create_sheets"](str(sch), [{"file": "sub.kicad_sch"}])["status"] == "ok"
    assert tools["add_labels"](str(sch), [_power(50.8, text="mine:LOC", value="OTHER")])["power"][0]["nets"] == ["/OTHER"]
    assert tools["add_sheet_symbols"](str(sch), [{"file": "sub.kicad_sch", "name": "S1", "x": 101.6, "y": 50.8, "pins": [{"name": "P", "direction": "input"}]}])["status"] == "ok"
    root = write_layer.load(sch)
    twin = copy.deepcopy(se._kids(root, "sheet")[0])
    write_layer.set_string(next(p for p in se._kids(twin, "property") if p.get_string(0) == "Sheetname"), 1, "S2")
    write_layer.set_string(twin.find_children("uuid")[0], 0, "11111111-1111-4111-8111-111111111111")
    se._set_at(twin, 152.4, 50.8)
    root.children.insert(root.children.index(se._kids(root, "sheet")[0]) + 1, twin)
    write_layer.save(root, sch)
    out = tools["add_labels"](str(sch.parent / "sub.kicad_sch"), [_power(101.6, 50.8, text="mine:LOC")])
    row = out["power"][0]
    assert (row["value"], row["nets"], row["library_value"], row["other_values"]) == ("LOC", ["/S1/LOC", "/S2/LOC"], "LOCV", {"OTHER": 1}), out
    assert (row["sheets_read"], out["compared"]) == ("demo.kicad_sch as root", "sub.kicad_sch as root"), "the values are read from the project's root"


def test_a_value_that_would_not_be_the_net_name_is_refused(sch, tools):
    before = sch.read_bytes()
    for spec, says in (({"value": ""}, "empty"), ({"value": " +5V"}, "outer spaces"), ({"value": "a\nb"}, "one line"), ({"value": "${V}"}, "text variable"),
                       ({"value": "~"}, "older sheets"), ({"value": 5}, "value"), ({"kind": "label", "value": "X"}, "kind power only")):
        out = tools["add_labels"](str(sch), [{**_power(50.8), **spec}])
        assert out["ok"] is False and out["code"] == "invalid_spec" and says in out["reason"], out
    assert sch.read_bytes() == before


def test_a_value_kicad_reads_as_another_text_is_refused_and_a_plain_one_is_not(sch, tools):
    before = sch.read_bytes()
    for value, read in (("@{1+1}", "2"), ("{colon}", ":")):
        out = tools["add_labels"](str(sch), [_power(50.8, value=value)])
        assert out["ok"] is False and out["code"] == "invalid_spec" and repr(read) in out["reason"], out
    assert sch.read_bytes() == before
    # beside a stronger name the plain value is taken and the note names the true cause
    assert tools["add_labels"](str(sch), [{"kind": "global", "text": "RAIL", "x": 50.8, "y": 46.99, "stub": False}])["status"] == "ok"
    out = tools["add_labels"](str(sch), [_power(50.8, value="~{RST}")])
    assert out["power"][0]["nets"] == ["RAIL"] and "another name" in out["power"][0]["note"], out


def test_the_text_is_where_the_library_symbol_has_it_turned_with_the_symbol(sch, tools):
    specs = [_power(101.6 + 25.4 * i, 101.6, rotation=r) for i, r in enumerate((0, 90, 180, 270))] + [_power(101.6, 152.4, text="power:GND")]
    assert tools["add_labels"](str(sch), specs)["status"] == "ok"
    placed = [n for n in se._kids(write_layer.load(sch), "symbol") if se._ref(n).startswith("#")]
    offsets = [tuple(round(v - s, 3) for v, s in zip(se._at(se._property(n, "Value"))[:2], se._at(n)[:2], strict=True)) for n in placed]
    assert offsets == [(0, -3.556), (-3.556, 0), (0, 3.556), (3.556, 0), (0, 3.81)]
    assert not [f for f in tools["find_overlaps"](str(sch), ["text_over_own_graphics"])["findings"] if f["items"][0]["text"] in ("+3.3VA", "GND")]
    # the place before issue 701: find_overlaps does see it, so that point of the report did not hold
    assert tools["set_property_positions"](str(sch), [{"references": [se._ref(placed[0])], "properties": {"Value": {"offset": [0, -2.54]}}}])["ok"]
    assert [f["items"][0]["text"] for f in tools["find_overlaps"](str(sch), ["text_over_own_graphics"])["findings"] if f["items"][0]["text"] == "+3.3VA"] == ["+3.3VA"]


@pytest.mark.parametrize("break_it", ["value", "place"])
def test_the_self_check_fires_on_a_corrupted_text(sch, tools, monkeypatch, break_it):
    real = power_values.PowerValues.apply

    def corrupt(self, root):
        real(self, root)
        prop = se._property(self._nodes(root)[0], "Value")
        if break_it == "value":
            write_layer.set_string(prop, 1, "+5V")
        else:
            se._set_at(prop, 0.0, 0.0)
    monkeypatch.setattr(power_values.PowerValues, "apply", corrupt)
    before = sch.read_bytes()
    out = tools["add_labels"](str(sch), [_power(50.8, value="+3V3A")])
    assert out["ok"] is False and out["code"] == "write_not_verified" and "power_values" in out["reason"], out
    assert sch.read_bytes() == before


def test_a_library_symbol_without_a_value_place_keeps_the_text_where_it_was():
    root = write_layer.parse_string(
        '(kicad_sch (lib_symbols (symbol "p:X" (power) (property "Value" "X"))) (symbol (lib_id "p:X") (at 10 10 0) (uuid "u1")'
        ' (property "Value" "X" (at 10 7.46 0) (effects (font (size 1.27 1.27))))))')
    values = power_values.PowerValues(Path("x.kicad_sch"), set(), [(0, "p:X", "Y")], str)
    values.apply(root)
    values.check(write_layer.serialise(root))
    prop = se._property(se._kids(root, "symbol")[0], "Value")
    assert prop.get_string(1) == "Y" and se._at(prop) == (10.0, 7.46, 0.0)


def test_the_angle_and_the_justification_come_from_the_library_symbol_too():
    root = write_layer.parse_string(
        '(kicad_sch (lib_symbols (symbol "p:X" (power) (property "Value" "X" (at 1 2 90) (effects (font (size 1.27 1.27)) (justify left)))))'
        ' (symbol (lib_id "p:X") (at 10 10 0) (uuid "u1") (property "Value" "X" (at 10 7.46 0) (effects (font (size 1.27 1.27))))))')
    values = power_values.PowerValues(Path("x.kicad_sch"), set(), [(0, "p:X", None)], str)
    values.apply(root)
    prop = se._property(se._kids(root, "symbol")[0], "Value")
    assert se._at(prop) == (11.0, 8.0, 90.0) and se._raw_justify(prop) == ["left"]


@pytest.fixture
def record(tmp_path, monkeypatch) -> None:
    """The record of written files (issue 702), which the test configuration turns off, in a folder of its own."""
    monkeypatch.setenv(outside_changes.ENV_VAR, str(tmp_path / "record"))
    monkeypatch.setattr(outside_changes, "default_dir", lambda: tmp_path / "default")
    monkeypatch.setattr(outside_changes, "_distrusted", set())
    monkeypatch.setattr(outside_changes, "_undelivered", {})


def test_the_sheet_is_recorded_and_a_change_from_outside_is_named(sch, record):
    from tests.test_sheet_pins import _wrapped

    add = _wrapped()["add_labels"]
    first = add(str(sch), [_power(50.8, value="+3V3A")])
    assert first["status"] == "ok" and outside_changes.KEY not in first and outside_changes.compare(sch)[0] == outside_changes.SAME, first
    faults.drift(sch)
    out = add(str(sch), [_power(76.2)])
    assert out["status"] == "ok" and [Path(f["file"]).name for f in out[outside_changes.KEY]["files"]] == [sch.name], out
    assert outside_changes.compare(sch)[0] == outside_changes.SAME


def _two_tops(folder: Path, tools: dict, *, own_project: bool, shared_reference: bool = False) -> tuple[Path, Path]:
    """a.kicad_pro names a and b as top-level sheets; a holds a symbol of value VA, b one of value VB. ``own_project``: b keeps
    a .kicad_pro of its own. ``shared_reference``: both hold an R9, so that their pins cannot be told apart."""
    made = [Path(project_toolset._project_create(str(folder / f"new-{n}"), n)["schematic_path"]) for n in ("a", "b")]
    b = made[0].parent / "b.kicad_sch"
    shutil.copyfile(made[1], b)
    if own_project:
        shutil.copyfile(made[1].with_suffix(".kicad_pro"), b.with_suffix(".kicad_pro"))
    for sheet, value in ((made[0], "VA"), (b, "VB")):
        assert tools["add_labels"](str(sheet), [_power(50.8, 50.8, value=value)])["status"] == "ok"
        if shared_reference:
            assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "ref": "R9", "x": 127.0, "y": 127.0, "value": "1k"}])["status"] == "ok"
    _name_tops(made[0], "a.kicad_sch", "b.kicad_sch")
    return made[0], b


def _values_on(folder: Path, compared: str) -> list[str]:
    """The Value of every +3.3VA symbol in the sheet files ``compared`` names, from the files themselves."""
    names = [part.removesuffix(" as root").removeprefix("top-level sheets also read: ") for part in compared.split("; ")]
    return [se._property(n, "Value").get_string(1) for name in names for n in se._kids(write_layer.load(folder / name), "symbol")
            if n.find_children("lib_id")[0].get_string(0) == "power:+3.3VA"]


@pytest.mark.parametrize("shape", ["b with its own project", "b without", "the root of both", "a plain project"])
def test_other_values_are_those_of_the_sheets_compared_names(sch, tmp_path, tools, shape):
    """Issue 832: a.kicad_pro names b, and nothing about b says so."""
    if shape == "a plain project":
        sheet = sch
        assert tools["add_labels"](str(sheet), [_power(50.8, value="VX")])["status"] == "ok"
        read, others = "demo.kicad_sch as root", {"VX": 1}
    else:
        a, b = _two_tops(tmp_path, tools, own_project=shape != "b without")
        sheet = a if shape == "the root of both" else b
        read = "a.kicad_sch as root; top-level sheets also read: b.kicad_sch" if sheet == a else "b.kicad_sch as root"
        others = {"VA": 1, "VB": 1} if sheet == a else {"VB": 1}
    for dry in (True, False):
        out = tools["add_labels"](str(sheet), [_power(101.6, 101.6)], dry_run=dry)
        row = out["power"][0]
        assert (out["compared"], row["other_values"]) == (read, others) and "sheets_read" not in row and "scope" not in row, out
    assert sorted(_values_on(sheet.parent, out["compared"])) == sorted([*others, row["value"]]), out


def test_a_flag_on_the_root_counts_the_values_of_the_further_top_level_sheets(tmp_path, tools):
    """A flag asks for no net, so the values are read without a netlist."""
    a, _b = _two_tops(tmp_path, tools, own_project=False)
    flag = _power(101.6, 101.6, text="power:PWR_FLAG")
    assert tools["add_labels"](str(a), [{**flag, "x": 76.2}])["status"] == "ok"
    b = a.parent / "b.kicad_sch"
    assert tools["add_labels"](str(b), [{**flag, "x": 152.4, "value": "FB"}])["status"] == "ok"
    out = tools["add_labels"](str(a), [flag])
    row = out["power"][0]
    assert row["other_values"] == {"FB": 1} and "sheets_read" not in row and "b.kicad_sch" in out["compared"], out


def test_a_row_needs_no_sheets_of_its_own_where_a_reference_is_shared_across_top_level_sheets(tmp_path, tools):
    """Issue 831: pins are told apart across all top-level sheets, so ``compared`` names every sheet the values come from."""
    a, _b = _two_tops(tmp_path, tools, own_project=False, shared_reference=True)
    out = tools["add_labels"](str(a), [_power(101.6, 101.6)])
    assert out["compared"] == "a.kicad_sch as root; top-level sheets also read: b.kicad_sch", out
    assert out["power"][0]["other_values"] == {"VA": 1, "VB": 1} and "sheets_read" not in out["power"][0], out


def _flag(sheet: Path, tools: dict) -> dict:
    out = tools["add_labels"](str(sheet), [_power(101.6, 101.6, text="power:PWR_FLAG")])
    assert out["status"] == "ok", out.get("reason")
    return out


def _child(sheet: Path, tools: dict, file: str) -> Path:
    """A sheet symbol on ``sheet`` for a new empty sheet ``file``."""
    assert tools["create_sheets"](str(sheet), [{"file": file}])["status"] == "ok"
    assert tools["add_sheet_symbols"](str(sheet), [{"file": file, "name": "S1", "x": 101.6, "y": 50.8, "pins": [{"name": "P", "direction": "input"}]}])["status"] == "ok"
    return sheet.parent / file


def test_the_values_of_a_sheet_below_a_further_top_level_sheet_are_counted(tmp_path, tools):
    a, b = _two_tops(tmp_path, tools, own_project=True)  # a sheet symbol is added with b as a project of its own
    below = _child(b, tools, "below.kicad_sch")
    assert tools["add_labels"](str(below), [_power(50.8, 50.8, value="VBELOW")])["status"] == "ok"
    assert tools["add_labels"](str(a), [_power(101.6, 101.6)])["power"][0]["other_values"] == {"VA": 1, "VB": 1, "VBELOW": 1}


def test_a_flag_is_still_placed_where_a_sheet_path_leaves_and_reenters_the_project_folder(sch, tools):
    """No netlist is asked for a flag, so a layout no project copy can hold is not refused for it."""
    _child(sch, tools, "sub.kicad_sch")
    root = write_layer.load(sch)
    prop = next(p for p in se._kids(se._kids(root, "sheet")[0], "property") if p.get_string(0) == "Sheetfile")
    write_layer.set_string(prop, 1, f"../{sch.parent.name}/sub.kicad_sch")
    write_layer.save(root, sch)
    assert "sheets_read" not in _flag(sch, tools)["power"][0]


def test_a_child_of_the_same_file_name_as_its_root_says_which_sheet_was_read(sch, tools):
    (sch.parent / "sub").mkdir()
    child = _child(sch, tools, "sub/demo.kicad_sch")
    out = _flag(child, tools)
    assert (out["compared"], out["power"][0]["sheets_read"]) == ("demo.kicad_sch as root", "../demo.kicad_sch as root"), out


def test_a_further_top_level_sheet_that_cannot_be_read_is_said_to_be_unread(tmp_path, tools):
    """On a sheet below the root, whose own comparison does not read the further sheet."""
    a, b = _two_tops(tmp_path, tools, own_project=False)
    child = _child(a, tools, "sub.kicad_sch")
    b.unlink()
    assert _flag(child, tools)["power"][0]["sheets_read"] == "a.kicad_sch as root; not read: b.kicad_sch"


def test_further_top_level_sheets_that_are_not_known_are_said_to_be_so(tmp_path, tools):
    a, _b = _two_tops(tmp_path, tools, own_project=False)
    child = _child(a, tools, "sub.kicad_sch")
    _name_tops(a, "a.kicad_sch", "folder/b.kicad_sch")
    assert _flag(child, tools)["power"][0]["sheets_read"] == "a.kicad_sch as root; further top-level sheets not known"


def test_a_missing_sheet_below_a_further_top_level_sheet_leaves_that_sheet_read(tmp_path, tools):
    """Only a flag reaches the row there: a power symbol with a reference of its own is refused on such a project."""
    a, b = _two_tops(tmp_path, tools, own_project=True)
    below = _child(b, tools, "below.kicad_sch")
    assert tools["add_labels"](str(b), [_power(152.4, 101.6, text="power:PWR_FLAG", value="FB")])["status"] == "ok"
    below.unlink()
    b.with_suffix(".kicad_pro").unlink()  # b had one only so that the sheet symbol could be added
    row = _flag(a, tools)["power"][0]
    assert row["other_values"] == {"FB": 1} and "sheets_read" not in row, row
