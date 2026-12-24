"""Netlist guards where parts share a reference (GitHub issue 567), with real kicad-cli.

kicad-cli's netlist is keyed by (reference, pin): with two parts named R1, or two unannotated R?, a pin that moved to
another net can be invisible in it. Every tool that guards or reports a net change is run here on one small project in three
forms: the two parallel resistors have references of their own, share R1, or are both R?. The first form shows what the edit
does; the other two must say the same.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import kicad_cli, sheet_editing, sheet_tree, write_layer
from boardproof.toolsets import project as project_toolset
from boardproof.toolsets import schematic as schematic_toolset
from tests._table import pick
from tests._fixture_copy import copy_fixture

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623

FORMS = {"own": ("R1", "R9"), "shared": ("R1", "R1"), "unannotated": ("R?", "R?")}


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="session")
def tools() -> dict:
    mcp = MCPServer("test")
    schematic_toolset.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def _done(result: dict) -> dict:
    assert result["status"] == "ok", result
    return result


def _rename(sheet: Path, uid: str, new: str) -> None:
    root = write_layer.load(sheet)
    node = next(s for s in root.find_children("symbol") if sheet_editing._uuid(s) == uid)
    write_layer.set_string(sheet_editing._property(node, "Reference"), 1, new)
    for entry in node.find_children("instances")[0].find_children("project")[0].find_children("path"):
        write_layer.set_string(entry.find_children("reference")[0], 0, new)
    write_layer.save(root, sheet)


@pytest.fixture(scope="session")
def bases(tmp_path_factory, tools) -> dict:
    """The project in its three forms. A at x 50.8 and B at 76.2 lie between the global nets zV (pin 1, top) and zG (pin 2),
    R5 at 127 between AAA and zG, each pin on its own wire with its own label. A free wire of AAA ends at (63.5, 46.99).
    The names matter: compare_nets keeps the last net of a (reference, pin), and zV sorts after AAA and unconnected-(..)."""
    home = tmp_path_factory.mktemp("base")
    sch = Path(project_toolset._project_create(str(home / "own"), "p")["schematic_path"])
    placed = _done(tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": ref, "value": "1k"}
                                                   for x, ref in ((50.8, "R1"), (76.2, "R9"), (127.0, "R5"))]))
    wires, labels = [{"p1": [63.5, 46.99], "p2": [63.5, 40.64], "route": "direct"}], [(63.5, 40.64, "AAA")]
    for x, top in ((50.8, "zV"), (76.2, "zV"), (127.0, "AAA")):
        wires += [{"p1": [x, 46.99], "p2": [x, 40.64], "route": "direct"}, {"p1": [x, 54.61], "p2": [x, 60.96], "route": "direct"}]
        labels += [(x, 40.64, top), (x, 60.96, "zG")]
    _done(tools["add_wires"](str(sch), wires))
    _done(tools["add_labels"](str(sch), [{"kind": "global", "x": x, "y": y, "text": t, "stub": False} for x, y, t in labels]))
    ids = [row["uuid"] for row in placed["symbols"]]
    out = {"own": sch.parent, "ids": ids}
    for form in ("shared", "unannotated"):
        out[form] = copy_fixture(sch.parent, home / form)
        for uid, ref in zip(ids, FORMS[form], strict=False):
            _rename(out[form] / sch.name, uid, ref)
    return out


class Case:
    """One copy of a form; ``a``, ``b`` and ``r5`` are the uuids of the resistors."""

    def __init__(self, tools: dict, sheet: Path, form: str, ids: list[str]) -> None:
        self.tools, self.sheet, self.form = tools, sheet, form
        self.a, self.b, self.r5 = ids

    def __call__(self, tool: str, *args, sheet: Path | None = None, **kwargs) -> dict:
        result = self.tools[tool](str(sheet or self.sheet), *args, **kwargs)
        assert "BPU" not in json.dumps(result), result  # a reference of a renamed copy never reaches the caller
        return result

    def allowed(self, tool: str, *args) -> None:
        result = self(tool, *args, allow_connectivity_change=True)
        assert result["ok"] is True and result["written"] is True, result

    def nodes(self, tag: str) -> list:
        return write_layer.load(self.sheet).find_children(tag)

    def label(self, x: float, y: float = 40.64) -> str:
        return next(sheet_editing._uuid(n) for n in self.nodes("global_label") if sheet_editing._same(sheet_editing._at(n)[:2], (x, y)))

    def wire(self, x: float, y: float = 46.99) -> str:
        return next(sheet_editing._uuid(n) for n in self.nodes("wire") if any(sheet_editing._same(e, (x, y)) for e in sheet_editing._wire_ends(n)))

    def bytes(self) -> dict:
        return {str(p): p.read_bytes() for p in sorted(self.sheet.parent.rglob("*.kicad_sch"))}

    def edit(self, change, sheet: Path | None = None) -> None:
        root = write_layer.load(sheet or self.sheet)
        change(root, {sheet_editing._uuid(s): s for s in root.find_children("symbol")})
        write_layer.save(root, sheet or self.sheet)


@pytest.fixture(params=list(FORMS))
def case(request, tmp_path, bases, tools) -> Case:
    return Case(tools, copy_fixture(bases[request.param], tmp_path / "p") / "p.kicad_sch", request.param, bases["ids"])


@pytest.fixture
def shared(tmp_path, bases, tools) -> Case:
    return Case(tools, copy_fixture(bases["shared"], tmp_path / "p") / "p.kicad_sch", "shared", bases["ids"])


def _types(result: dict) -> list[str]:
    return sorted({c["type"] for c in result["connectivity"]["changes"]["items"]})


# --------------------------------------------------------------------------- the pipeline of sheet_editing.run


def test_connect_pins_does_not_take_one_namesake_for_the_other(case):
    """The pin 1 of A is cut free while that of B stays on zV with R6: A.1 to R6.1 is not "already on one net"."""
    if case.form == "unannotated":
        refused = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R5.1"}])
        assert refused["code"] == "unannotated_symbol", refused
        return
    _done(case("add_symbols", [{"lib_id": "Device:R", "x": 101.6, "y": 25.4, "ref": "R6", "value": "1k"}]))
    _done(case("add_labels", [{"kind": "global", "x": 101.6, "y": 21.59, "text": "zV", "stub": False}]))
    case.allowed("delete_labels", [{"uuids": [case.label(50.8)]}])
    result = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R6.1"}])
    assert result["ok"] is True and result["written"] is True and result["count"] == 1 and result["already_connected"] == [], result
    assert result["nets"]["changed"] is True and result["connectivity"]["changed"] is False, result
    again = case("connect_pins", [{"from": {"uuid": case.a, "pin": "1"}, "to": "R6.1"}])
    assert again["written"] is False and [e["net"] for e in again["already_connected"]] == ["zV"], again


# --------------------------------------------------------------------------- what cannot be proven


def _unprovable(case: Case) -> None:
    """A text variable that names a net (of the free wire): it may depend on a reference, so no renamed copy proves anything."""
    _name_free_wire(case, "${X}")


def _name_free_wire(case: Case, text: str) -> None:
    uid = case.label(63.5)
    case.edit(lambda root, _s: write_layer.set_string(next(n for n in root.find_children("global_label") if sheet_editing._uuid(n) == uid), 0, text))


CALLS = {
    "delete_wires": lambda c: ([{"uuids": [c.wire(127.0)]}],),
    "set_symbol_flags": lambda c: ([{"uuid": c.a, "dnp": True}],),
    "connect_pins": lambda c: ([{"from": {"uuid": c.a, "pin": "1"}, "to": "R5.1"}],),
    "add_wires": lambda c: ([{"p1": [152.4, 50.8], "p2": [165.1, 50.8], "route": "direct"}],),
    "add_labels": lambda c: ([{"kind": "global", "x": 50.8, "y": 43.18, "text": "zz", "stub": False}],),
    "add_symbols": lambda c: ([{"lib_id": "Device:R", "x": 165.1, "y": 50.8, "ref": "R77", "value": "1k"}],),
}


@pytest.mark.parametrize("tool", pick(list(CALLS), 2, 5))
def test_what_cannot_be_proven_is_refused(shared, tool):
    _unprovable(shared)
    before = shared.bytes()
    result = shared(tool, *CALLS[tool](shared))
    assert result["ok"] is False and result["status"] == "incomplete" and result["code"] == "connectivity_unverifiable", result
    assert "R1" in result["reason"] and "text variable" in result["reason"] and "nothing was written" in result["reason"], result
    assert shared.bytes() == before


def test_an_allowed_edit_says_that_it_was_not_checked(shared):
    _unprovable(shared)
    result = shared("set_text", [{"uuid": shared.label(50.8), "text": "AAA"}], allow_connectivity_change=True)
    assert result["ok"] is True and _types(result) == ["label_renamed", "not_checked"], result


def test_every_text_that_can_name_a_net_is_read():
    root = write_layer.parse_string("""(kicad_sch (bus_alias "B" (members "m1"))
      (lib_symbols (symbol "p:V" (power) (symbol "V_1_1" (pin power_in line (at 0 0 0) (length 0) (name "pinname") (number "1"))))
                   (symbol "d:R" (symbol "R_1_1" (pin passive line (at 0 0 0) (length 0) (name "A") (number "1")))))
      (label "l") (global_label "g") (hierarchical_label "h")
      (sheet (property "Sheetname" "sn") (property "Sheetfile" "x.kicad_sch") (pin "sp" input))
      (symbol (lib_id "p:V") (property "Reference" "X1") (property "Value" "pv"))
      (symbol (lib_id "d:R") (property "Reference" "R1") (property "Value" "rv"))
      (symbol (lib_id "gone:G") (property "Reference" "G1") (property "Value" "gv")))""")
    texts = sheet_editing._net_naming_texts(root)
    assert "m1" in texts[0] and sorted(texts[1:]) == ["A", "g", "gv", "h", "l", "pinname", "pv", "sn", "sp"]


# --------------------------------------------------------------------------- the shared comparison itself


@pytest.mark.parametrize("side", [1])
def test_each_netlist_is_checked_for_doubt(tmp_path, bases, side):
    """A pin on two nets in either netlist alone is enough to distrust both."""
    sch = copy_fixture(bases["own"], tmp_path / "p") / "p.kicad_sch"
    tree = sheet_tree.walk(sch)
    capture: dict = {}
    nets = sheet_editing.read_nets(tree, sch, None, capture)
    sides = [({}, dict(nets), capture["components"]) for _ in range(2)]
    assert sheet_editing.tell_apart(tree, sides).renamed is False
    sides[side][1]["extra"] = frozenset({("R1", "1")})
    with pytest.raises(sheet_editing.Unverifiable, match="does not reproduce") as caught:
        sheet_editing.tell_apart(tree, sides)
    assert caught.value.advice == ""  # every part has a reference of its own already


def test_the_pins_one_placed_unit_draws_twice_get_a_number_each():
    """Style: a unit draws its own blocks and those of unit 0, in one body style; a number in another unit or style is free."""
    def block(name: str, *numbers: str) -> str:
        return f'(symbol "{name}" ' + " ".join(f'(pin passive line (at 0 0 0) (length 1) (name "x") (number "{n}"))' for n in numbers) + ")"

    entry = write_layer.parse_string('(symbol "L:A" ' + block("A_0_0", "9") + block("A_1_1", "1", "1", "9") + block("A_1_2", "1") + block("A_2_1", "1", "9", "9") + ")")
    sheet_editing._number_pins_apart(entry)
    got = {b.get_string(0): [p.find_children("number")[0].get_string(0).replace(sheet_editing._PIN_MARK, "~") for p in b.find_children("pin")]
           for b in entry.find_children("symbol")}
    assert got == {"A_0_0": ["9"], "A_1_1": ["1", "1~2", "9~2"], "A_1_2": ["1"], "A_2_1": ["1", "9~2", "9~3"]}
