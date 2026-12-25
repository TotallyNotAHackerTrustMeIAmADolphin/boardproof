"""propose_move_region / confirm_move_region (issue 509): move a block of a sheet as one unit.

Positions are read back from the raw ``(at ...)`` and ``(xy ...)`` nodes, nets from kicad-cli's netlist. The refusals that
come before the first kicad-cli run are cheap; every guard has a test that goes red when the guard is removed.
"""

from __future__ import annotations

import copy
import shutil
import tracemalloc
from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_block_move, sheet_editing as se, sheet_extents, sheet_overlaps, write_layer
from tests._table import pick
from tests import move_region_fixture as fx
from tests._fixture_copy import copy_fixture

REGION = fx.REGION
DEMOS = Path("/usr/share/kicad/demos")


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


@pytest.fixture(scope="module")
def tools() -> dict:
    return fx.tools()


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> Path:
    return fx.build(tmp_path_factory.mktemp("move-region"))


@pytest.fixture
def sch(template, tmp_path) -> Path:
    copy_fixture(template.parent, tmp_path / "proj")
    return tmp_path / "proj" / template.name


@pytest.fixture
def no_cli(monkeypatch):
    """The kicad-cli checks answer "unchanged": for tests of the checks that come before them."""
    monkeypatch.setattr(se, "read_nets", lambda *a, **k: {})
    monkeypatch.setattr(se, "tell_apart", lambda tree, sides: se.Told([nets for _changed, nets, _components in sides]))
    monkeypatch.setattr(sheet_block_move, "_net_changes", lambda sheet, root: lambda *a: [])


def _propose(tools, sch, dx=0.0, dy=0.0, **kw):
    if "region" not in kw and "references" not in kw and "uuids" not in kw:
        kw["region"] = REGION
    return tools["propose_move_region"](str(sch), {"dx": dx, "dy": dy}, **kw)


def _refused(tools, sch, code, dx=0.0, dy=0.0, **kw):
    before, mtime = sch.read_bytes(), sch.stat().st_mtime_ns
    result = _propose(tools, sch, dx, dy, **kw)
    assert (result.get("code"), result["ok"], result["written"]) == (code, False, False), result
    assert "revision_token" not in result
    assert (sch.read_bytes(), sch.stat().st_mtime_ns) == (before, mtime)
    return result


def _moved(tools, sch, dx=0.0, dy=0.0, **kw):
    before = sch.read_bytes()
    proposal = _propose(tools, sch, dx, dy, **kw)
    assert proposal["ok"] is True and proposal["written"] is False, proposal
    assert sch.read_bytes() == before
    result = tools["confirm_move_region"](str(sch), proposal["revision_token"])
    assert result["ok"] is True and result["written"] is True, result
    assert (result["moved"], result["edge_wires"]) == (proposal["moved"], proposal["edge_wires"])
    return result


def _w(*p):
    return frozenset({(p[0], p[1]), (p[2], p[3])})


def _uuid_of(sch, kind, test) -> str:
    return next(u for u, n in fx.nodes(sch).items() if n.name == kind and test(n))


# --------------------------------------------------------------------------- the move


def test_drag_stretches_the_edge_wire_straight(tools, sch, no_cli):
    # OUT sits on the middle of the edge wire, so a slanted wire would lose it
    assert "OUT" in _refused(tools, sch, "no_clear_path", 0, 10.16, edge_wires="drag")["reason"]
    # R2 below its own wire: the wire would run back through the resistor
    assert "R2" in _refused(tools, sch, "no_clear_path", 0, 10.16, references=["R1", "R2", "#PWR01"], edge_wires="drag")["reason"]
    (edge,) = _moved(tools, sch, -2.54, 0, references=["R1", "R2", "#PWR01"], edge_wires="drag")["edge_wires"]
    assert edge["now"] == [[60.96, 54.61], [63.5, 58.42]] and edge["added"] == []
    assert _w(60.96, 54.61, 63.5, 58.42) in fx.wires(sch)


def test_refuse_mode_names_the_edge_wire(tools, sch):
    result = _refused(tools, sch, "crosses_region", 0, 10.16, edge_wires="refuse")
    assert [w["kind"] for w in result["crossing"]] == ["wire"]
    assert _propose(tools, sch, 0, 10.16, edge_wires="refuse", region={**REGION, "x2": 100, "y2": 80})["ok"] is True


def test_items_by_uuid(tools, sch, no_cli):
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "block")
    result = _moved(tools, sch, 0, 2.54, uuids=[note])
    assert result["moved"] == {"text": 1} and fx.text_at(sch)["block"] == (45.72, 38.1)
    assert _refused(tools, sch, "not_found", 0, 2.54, uuids=["nope"], references=["R9"])["not_found"] == ["R9", "nope"]


# --------------------------------------------------------------------------- the edge of the block


def test_a_symbol_partly_inside_is_refused(tools, sch):
    result = _refused(tools, sch, "crosses_region", 0, 2.54, region={**REGION, "y2": 52.07})
    assert {i["reference"] for i in result["crossing"]} == {"R1", "R2"}


def test_a_rail_that_passes_through_is_not_cut(tools, sch):
    fx.edit(sch, lambda root: [se._remove(root, [n for n in se._kids(root, "wire") if _w(57.15, 43.18, 63.5, 43.18) == frozenset(se._wire_ends(n))]),
                               [se._set_wire_end(n, 1, 63.5, 43.18) for n in se._kids(root, "wire") if _w(50.8, 43.18, 57.15, 43.18) == frozenset(se._wire_ends(n))]])
    result = _refused(tools, sch, "would_disconnect", 0, -2.54, region={"x1": 53.34, "y1": 36.83, "x2": 60.96, "y2": 45.72})
    assert any("junction" in name for pair in result["contacts"]["lost"] for name in pair)


# --------------------------------------------------------------------------- the place


def test_a_new_contact_is_refused_even_on_the_same_net(tools, sch):
    result = _refused(tools, sch, "would_connect", 38.1, 10.16, references=["#PWR01"], edge_wires="drag")  # GND on GND
    assert all("GND" in " ".join(p) or "#PWR0" in " ".join(p) for p in result["contacts"]["gained"])


def test_a_pin_on_the_middle_of_a_wire_is_refused(tools, sch):
    # R3 pin 1 would end on the body of the wire (57.15, 43.18)-(63.5, 43.18), which kicad-cli does not join
    _refused(tools, sch, "would_connect", -27.94, -15.24, references=["R3"], edge_wires="drag")


@pytest.mark.parametrize("dy", [-27.94, -45.72])
def test_leaving_the_frame_or_the_page_is_refused(tools, sch, dy):
    assert "page" in _refused(tools, sch, "outside_page", 0, dy, edge_wires="elbow")["reason"]


def test_an_unreadable_paper_is_refused(tools, sch, monkeypatch):
    monkeypatch.setattr(sheet_block_move.sheet_extents, "page_size_mm", lambda root: None)
    _refused(tools, sch, "page_unreadable", 0, 2.54)


# --------------------------------------------------------------------------- arguments


@pytest.mark.parametrize(("code", "args"), [
    ("off_grid", {"dx": 1.0}), ("off_grid", {"dy": 1.905}), ("invalid_spec", {}), ("invalid_spec", {"dx": float("nan")}),
    ("invalid_spec", {"dx": 2.54, "edge_wires": "bend"}), ("invalid_spec", {"dx": 2.54, "grid": 0}), ("invalid_spec", {"dx": 2.54, "references": "R1"}),
    ("invalid_spec", {"dx": 2.54, "region": None}), ("invalid_spec", {"dx": 2.54, "region": REGION, "references": ["R1"]}),
    ("invalid_spec", {"dx": 2.54, "region": {"x1": 1, "y1": 1, "x2": 1, "y2": 5}}), ("empty_block", {"dx": 2.54, "region": {"x1": 200, "y1": 100, "x2": 210, "y2": 110}})])
def test_bad_arguments_are_refused(tools, sch, code, args):
    assert _refused(tools, sch, code, **args)["reason"]


def test_a_finer_grid_is_accepted_when_asked_for(tools, sch, no_cli):
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "block")
    assert _propose(tools, sch, 0.635, 0, uuids=[note], grid=0.635)["ok"] is True


# --------------------------------------------------------------------------- unreadable sheets


def test_items_that_cannot_be_read_are_refused(tools, sch, template):
    def restore():
        shutil.copyfile(template, sch)

    fx.edit(sch, lambda root: se._remove(se._kids(root, "lib_symbols")[0], [e for e in se._kids(se._kids(root, "lib_symbols")[0], "symbol") if e.get_string(0) == "power:GND"]))
    assert "library symbol" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]
    restore()

    def twin(root):
        a, b = se._kids(root, "text")
        write_layer.set_string(b.find_children("uuid")[0], 0, se._uuid(a))
    fx.edit(sch, twin)
    assert "used 2 times" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]
    restore()
    fx.edit(sch, lambda root: [se._remove(n, n.find_children("uuid")) for n in se._kids(root, "text")])
    assert "no uuid" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]


@pytest.mark.parametrize(("change", "words"), [
    (lambda root: se._kids(root, "wire")[0].find_children("pts")[0].children.append(write_layer.parse_string("(xy 1.27 1.27)")), "two points"),
    (lambda root: root.children.append(write_layer.parse_string("(hologram (at 1 1))")), "unknown kind"),
    (lambda root: se._remove(se._kids(root, "text")[1], se._kids(root, "text")[1].find_children("at")), "unreadable")])
def test_an_unknown_or_broken_item_anywhere_on_the_sheet_is_refused(tools, sch, monkeypatch, change, words):
    real = write_layer.load

    def load(path):  # kicad-cli would refuse such a file, so only the tree in memory is changed
        root = real(path)
        if Path(path) == sch:
            change(root)
        return root
    monkeypatch.setattr(write_layer, "load", load)
    assert words in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]


# --------------------------------------------------------------------------- the guards fire


def _no_contact_check(monkeypatch):
    monkeypatch.setattr(sheet_block_move, "_contact_changes", lambda *a: ([], []))
    monkeypatch.setattr(sheet_block_move, "_over", lambda *a: set())
    monkeypatch.setattr(sheet_block_move, "_check_contacts", lambda *a: None)
    monkeypatch.setattr(sheet_block_move, "_check_place", lambda *a: [])


def test_the_netlist_check_fires_without_the_contact_check(tools, sch, monkeypatch):
    _no_contact_check(monkeypatch)
    result = _refused(tools, sch, "connectivity_changed", 38.1, 3.81, references=["R1"], edge_wires="drag")
    assert result["connectivity"]["changed"] is True


def test_the_strict_netlist_comparison_fires_where_compare_nets_sees_nothing(tools, sch, monkeypatch):
    monkeypatch.setattr(se, "compare_nets", lambda *a: [])
    _no_contact_check(monkeypatch)
    assert _refused(tools, sch, "connectivity_changed", 38.1, 3.81, references=["R1"], edge_wires="drag")["connectivity"]["changes"]["items"][0]["type"] == "differs"


def test_the_erc_check_fires_when_the_nets_stay_equal(tools, sch, monkeypatch):
    """A no-connect marker is in no netlist: moved off its pin only ERC tells."""
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R4", "value": "4k"}])["status"] == "ok"
    assert tools["add_no_connects"](str(sch), [{"references": ["R4"], "pins": ["1", "2"]}])["ok"] is True
    marker = next(u for u, n in fx.nodes(sch).items() if n.name == "no_connect")
    assert _refused(tools, sch, "would_disconnect", 7.62, 0, uuids=[marker])
    _no_contact_check(monkeypatch)
    assert _refused(tools, sch, "erc_grew", 7.62, 0, uuids=[marker])["erc_grown"]


def test_the_rigid_check_fires_on_an_item_that_moved_differently(tools, sch, monkeypatch, no_cli):
    real = sheet_block_move._shift
    monkeypatch.setattr(sheet_block_move, "_shift", lambda node, dx, dy: real(node, dx + (1.27 if node.name == "text" else 0), dy))
    assert _refused(tools, sch, "write_not_verified", 0, 2.54)["check"] == "block_moved_rigidly"


def test_the_rigid_check_fires_on_a_changed_text(tools, sch, monkeypatch, no_cli):
    real = sheet_block_move._shift

    def corrupt(node, dx, dy):
        real(node, dx, dy)
        if node.name == "label":
            write_layer.set_string(node, 0, "OTHER")
    monkeypatch.setattr(sheet_block_move, "_shift", corrupt)
    assert _refused(tools, sch, "write_not_verified", 0, 2.54)["check"] == "block_moved_rigidly"


def test_the_contacts_are_read_again_from_the_edited_tree(tools, sch, monkeypatch, no_cli):
    real = se._set_wire_end
    monkeypatch.setattr(se, "_set_wire_end", lambda wire, k, x, y: real(wire, k, x + 1.27, y))
    _refused(tools, sch, "would_disconnect", -5.08, 0)


def test_the_staged_check_fires_when_an_outside_item_changes(tools, sch, monkeypatch, no_cli):
    stays = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    real = sheet_block_move._check_place

    def corrupt(root, *a):
        for node in se._kids(root, "text"):
            if se._uuid(node) == stays:
                se._set_at(node, 130.81, 35.56)
        return real(root, *a)
    monkeypatch.setattr(sheet_block_move, "_check_place", corrupt)
    assert stays in _refused(tools, sch, "write_not_verified", 0, 2.54)["reason"]


def test_a_corrupted_write_leaves_the_sheet_as_it_was(tools, sch, monkeypatch, no_cli):
    token = _propose(tools, sch, 0, 2.54)["revision_token"]
    before = sch.read_bytes()
    real = write_layer.save

    def corrupt(root, path, **kw):
        bad = copy.deepcopy(root)
        se._set_at(se._kids(bad, "text")[0], 1.27, 1.27)
        return real(bad, path, **kw)
    monkeypatch.setattr(write_layer, "save", corrupt)
    result = tools["confirm_move_region"](str(sch), token)
    assert (result["ok"], result["code"], result["written"]) == (False, "write_not_verified", False)
    assert sch.read_bytes() == before


# --------------------------------------------------------------------------- KiCad's own sheets


def _demo(tmp_path, name) -> Path:
    if not (DEMOS / name).is_dir():
        pytest.skip("KiCad demos not installed")
    return copy_fixture(DEMOS / name, tmp_path / name)


# --------------------------------------------------------------------------- the sheet tree and the library copy


@pytest.mark.parametrize("root_is", ["missing"])
def test_a_sheet_in_a_subfolder_is_checked_in_its_project_or_refused(tools, tmp_path, root_is):
    root = _demo(tmp_path, "royalblue54L_feather")
    sheet = root / "sch" / "Debugger.kicad_sch"
    kw = {"root_sch": str(root / "RoyalBlue54L-Feather.kicad_sch")} if root_is == "given" else {}
    if root_is == "missing":  # the sheet alone does not know the references its project gives it
        for pro in root.rglob("*.kicad_pro"):
            pro.unlink()
    result = _propose(tools, sheet, 2.54, 0, uuids=[_uuid_of(sheet, "symbol", lambda n: se._ref(n) == "TP9")], **kw)
    if root_is == "missing":
        assert (result["ok"], result["code"]) == (False, "connectivity_unverifiable") and "pass root_sch" in result["reason"], result
    else:
        assert result["ok"] is True and "standalone_sheet" not in result and result["connectivity"]["nets_before"] > 50, result


# --------------------------------------------------------------------------- the first review: a stage with one free item of every
# movable kind and one of every kind a block must not land on

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
LOOK = "(stroke (width 0) (type default)) (fill (type none))"
FONT = "(effects (font (size 1.27 1.27)))"


def _uid(k: int) -> str:
    return f"{k:08d}-1111-4111-8111-111111111111"


def _movers(y: float = 170.18) -> dict[str, tuple[str, str]]:
    """kind -> (uuid, node text): one free item per kind, 12.7 mm apart."""
    out = {}

    def put(kind: str, body) -> None:
        k = len(out) + 1
        x = round(25.4 + 12.7 * k, 4)
        out[kind] = (_uid(k), "(" + body(x) + f' (uuid "{_uid(k)}"))')

    put("rectangle", lambda x: f"rectangle (start {x} {y}) (end {x + 2.54:g} {y + 2.54:g}) {LOOK}")
    put("polyline", lambda x: f"polyline (pts (xy {x} {y}) (xy {x + 5.08:g} {y})) {LOOK}")  # flat: its box has no height
    put("circle", lambda x: f"circle (center {x} {y}) (radius 1.27) {LOOK}")
    put("arc", lambda x: f"arc (start {x} {y}) (mid {x + 1.27:g} {y - 1.27:g}) (end {x + 2.54:g} {y}) {LOOK}")
    put("bezier", lambda x: f"bezier (pts (xy {x} {y}) (xy {x + 1:g} {y + 2:g}) (xy {x + 2:g} {y - 2:g}) (xy {x + 3:g} {y})) {LOOK}")
    put("text_box", lambda x: f'text_box "TB" (exclude_from_sim no) (at {x} {y} 0) (size 5.08 5.08) (margins 0.95 0.95 0.95 0.95) {LOOK} {FONT}')
    put("image", lambda x: f'image (at {x} {y}) (data "{PNG}")')
    put("no_connect", lambda x: f"no_connect (at {x} {y})")
    put("bus_entry", lambda x: f"bus_entry (at {x} {y}) (size 2.54 2.54) (stroke (width 0) (type default))")
    put("bus", lambda x: f"bus (pts (xy {x} {y}) (xy {x + 5.08:g} {y})) (stroke (width 0) (type default))")
    put("wire", lambda x: f"wire (pts (xy {x} {y}) (xy {x + 5.08:g} {y})) (stroke (width 0) (type default))")
    put("junction", lambda x: f"junction (at {x} {y}) (diameter 0) (color 0 0 0 0)")
    put("netclass_flag", lambda x: f'netclass_flag "" (length 2.54) (shape round) (at {x} {y} 0) (fields_autoplaced yes) {FONT}')
    put("text", lambda x: f'text "MOVED" (exclude_from_sim no) (at {x} {y} 0) {FONT}')
    put("label", lambda x: f'label "MOVED" (at {x} {y} 0) (effects (font (size 1.27 1.27)) (justify left bottom))')
    return out


MOVERS = _movers()


def _add(*nodes: str):
    return lambda root: root.children.extend(write_layer.parse_string(n) for n in nodes)


@pytest.fixture(scope="module")
def stage_template(tools, template, tmp_path_factory) -> Path:
    folder = tmp_path_factory.mktemp("stage") / "proj"
    copy_fixture(template.parent, folder)
    sheet = folder / template.name
    assert tools["add_symbols"](str(sheet), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R4", "value": "4k"},
                                             {"lib_id": "Device:R", "x": 254, "y": 170.18, "ref": "R5", "value": "5k"}])["status"] == "ok"
    assert tools["create_sheets"](str(sheet), [{"file": "child.kicad_sch"}])["status"] == "ok"
    added = tools["add_sheet_symbols"](str(sheet), [{"name": "child", "file": "child.kicad_sch", "x": 203.2, "y": 40.64, "height": 25.4,
                                                     "pins": [{"name": "SER", "direction": "input"}]}])
    assert added["ok"] is True, added
    fx.edit(sheet, _add(*(n for _, n in MOVERS.values()),
                        f'(text_box "STAYBOX" (exclude_from_sim no) (at 152.4 101.6 0) (size 25.4 12.7) (margins 0.95 0.95 0.95 0.95) {LOOK} {FONT} (uuid "{_uid(90)}"))',
                        f'(label "STAYLABEL" (at 203.2 101.6 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{_uid(91)}"))',
                        f'(text "STAYTEXT" (exclude_from_sim no) (at 241.3 101.6 0) {FONT} (uuid "{_uid(92)}"))'))
    return sheet


@pytest.fixture
def stage(stage_template, tmp_path) -> Path:
    copy_fixture(stage_template.parent, tmp_path / "stage")
    return tmp_path / "stage" / stage_template.name


def _centre(box) -> tuple[float, float]:
    return (box[0] + box[2]) / 2, (box[1] + box[3]) / 2


def _own_centre(root, node) -> tuple[float, float]:
    """The middle of what a node draws: the text for a label or text, else the measured box."""
    for text in sheet_overlaps._read(root)[1]:
        if text.node is node:
            return _centre(text.box)
    if node.name in ("symbol", "netclass_flag", "image"):
        return se._at(node)[:2]
    entries = sheet_extents.sheet_extents(root)
    e = next(e for e in entries if e["uuid"] == se._uuid(node))
    return _centre((e["x1"], e["y1"], e["x2"], e["y2"]))


# --------------------------------------------------------------------------- landing on what stays


@pytest.mark.parametrize("kind", pick([*MOVERS, "symbol"], 2, 6, 9, 15))
def test_every_moved_kind_is_refused_on_every_promised_kind(tools, stage, no_cli, kind):
    root = write_layer.load(stage)
    nodes = {se._uuid(n): n for n in root.children if not n.is_atom and se._uuid(n)}
    mover = MOVERS[kind][0] if kind in MOVERS else _uuid_of(stage, "symbol", lambda n: se._ref(n) == "R5")
    targets = {"symbol": _uuid_of(stage, "symbol", lambda n: se._ref(n) == "R4"), "sheet": _uuid_of(stage, "sheet", lambda n: True),
               "text_box": _uid(90), "label": _uid(91), "text": _uid(92)}
    at = _own_centre(root, nodes[mover])
    passed = []
    for name, uid in targets.items():
        to = _own_centre(root, nodes[uid])
        if kind == name == "symbol":  # exactly on each other their pins would meet, which is refused earlier
            to = to[0] + 1, to[1]
        result = _propose(tools, stage, round(to[0] - at[0], 2), round(to[1] - at[1], 2), uuids=[mover], grid=0.01)
        if result.get("code") != "lands_on_items":
            passed.append((name, result.get("code"), result.get("reason")))
        else:
            assert any(uid in (i.get("uuid"), i.get("owner_uuid")) for o in result["overlaps"] for i in o["items"]), result["overlaps"]
    assert not passed
    assert _propose(tools, stage, 0, -2.54, uuids=[mover], grid=0.01)["ok"] is True  # the free place beside it


# --------------------------------------------------------------------------- rule areas


def _area(x1, y1, x2, y2) -> str:
    return (f"(rule_area (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no) (polyline (pts (xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2}) (xy {x1} {y1})) "
            f'(stroke (width 0) (type dash)) (fill (type none)) (uuid "{_uid(80)}")))')


def test_a_block_that_enters_a_rule_area_is_refused(tools, sch, no_cli):
    fx.edit(sch, _add(_area(116.84, 45.72, 132.08, 55.88)))
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    _refused(tools, sch, "rule_area", 0, 15.24, uuids=[note])
    assert _propose(tools, sch, 0, 2.54, uuids=[note])["ok"] is True


# --------------------------------------------------------------------------- buses, lists


def test_a_bus_entry_cut_by_the_region_is_refused(tools, stage, no_cli):
    x = se._at(write_layer.parse_string(MOVERS["bus_entry"][1]))[0]
    region = {"x1": x - 1.27, "y1": 168.91, "x2": x + 1.27, "y2": 181.61}
    assert _refused(tools, stage, "crosses_region", 0, 2.54, region=region)["crossing"][0]["kind"] == "bus_entry"


def test_the_texts_say_what_the_block_selection_does(tools):
    text = " ".join(tools["propose_move_region"].__doc__.split())
    for words in ("a bus with one end inside", "with both ends outside stays and is listed in left_in_place", "a bus entry that is not named stops it",
                  "the bounding box of a rule area", "left_in_place_count", "warnings_count", "move_sheet_symbols"):
        assert words in text, words


# --------------------------------------------------------------------------- contacts


def _on_a_line(line: str, kind: str):
    """A free vertical wire or bus with a bus entry or a class flag on its middle (the entry goes away from it)."""
    item = ("bus_entry (at 101.6 109.22) (size 2.54 2.54) (stroke (width 0) (type default))" if kind == "bus_entry"
            else f'netclass_flag "" (length 2.54) (shape round) (at 101.6 109.22 0) (fields_autoplaced yes) {FONT}')
    return _add(f'({line} (pts (xy 101.6 101.6) (xy 101.6 116.84)) (stroke (width 0) (type default)) (uuid "{_uid(61)}"))', f'({item} (uuid "{_uid(62)}"))')


@pytest.mark.parametrize(("line", "kind"), [("bus", "bus_entry")])
def test_what_joins_the_middle_of_a_line_does_not_part_from_it(tools, sch, no_cli, line, kind):
    fx.edit(sch, _on_a_line(line, kind))
    _refused(tools, sch, "would_disconnect", 7.62, 0, region={"x1": 100.33, "y1": 107.95, "x2": 105.41, "y2": 113.03})


def test_a_pair_that_only_touched_and_is_then_joined_is_a_gain():
    pair = frozenset({("a",), ("b",)})
    touching, joined = {pair: frozenset({"touching"})}, {pair: frozenset({"joined"})}
    assert sheet_block_move._contact_changes(touching, joined) == ([], [pair])
    assert sheet_block_move._contact_changes(touching, {}) == ([], [])
    assert sheet_block_move._contact_changes(joined, touching) == ([pair], [pair])


def test_an_edge_wire_without_a_uuid_is_refused(tools, sch, no_cli):
    fx.edit(sch, lambda root: [se._remove(n, n.find_children("uuid")) for n in se._kids(root, "wire") if _w(63.5, 58.42, 88.9, 58.42) == frozenset(se._wire_ends(n))])
    assert "no uuid" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]


# --------------------------------------------------------------------------- unreadable items, references, drift


def test_a_library_symbol_that_extends_another_is_refused(tools, sch, monkeypatch):
    real = write_layer.load

    def load(path):  # its pins are in the parent symbol; only the tree in memory is changed
        root = real(path)
        if Path(path) == sch:
            entry = next(e for e in se._kids(se._kids(root, "lib_symbols")[0], "symbol") if e.get_string(0) == "Device:R")
            entry.children.insert(1, write_layer.parse_string('(extends "R_Base")'))
        return root
    monkeypatch.setattr(write_layer, "load", load)
    assert "library symbol" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]


# --------------------------------------------------------------------------- the result


def test_a_tiny_grid_does_not_list_every_jog():
    tracemalloc.start()
    try:
        routes = sheet_block_move._routes((0.0, 0.0), (100.0, 10.0), ((0.0, 0.0), (100.0, 0.0)), "elbow", 1e-3)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert len(routes) == sheet_block_move._MAX_JOGS + 2 and peak < 1_000_000
    assert routes[0] == [(0.0, 0.0), (50.0, 0.0), (50.0, 10.0), (100.0, 10.0)]


# --------------------------------------------------------------------------- the first delta review


def test_the_text_states_what_counts_by_its_anchor_and_the_smallest_overlap(tools):
    text = " ".join(tools["propose_move_region"].__doc__.split())
    for words in ("an image and a directive label count by their anchor alone", "Small overlaps may be missed", "has no uuid"):
        assert words in text, words


def test_an_edge_wire_that_must_cross_a_text_is_a_counted_warning(tools, sch, no_cli):
    # the text fills the gap between the old and the new height of the wire, so every jog crosses it
    fx.edit(sch, _add(f'(text "{"W" * 20}" (exclude_from_sim no) (at 80.01 60.96 0) {FONT} (uuid "{_uid(97)}"))'))
    result = _propose(tools, sch, 0, 5.08)
    assert result["ok"] is True, result
    assert {w["code"] for w in result["warnings"]} == {"edge_wire_over_text"} and result["warnings_count"] == len(result["warnings"]) > 0


@pytest.mark.parametrize("grid", [5e-324, 1e-7])
def test_a_grid_finer_than_a_sheet_can_store_is_refused(tools, sch, grid):
    assert "0.0001" in _refused(tools, sch, "invalid_spec", 0, 2.54, grid=grid)["reason"]


# --------------------------------------------------------------------------- the second delta review


TABLE = ('(table (column_count 1) (border (external yes) (header yes) (stroke (width 0) (type solid))) (separators (rows yes) (cols yes) (stroke (width 0) (type solid))) '
         '(column_widths 25.4) (row_heights 5.08) (cells (table_cell "A" (exclude_from_sim no) (at 203.2 101.6 0) (size 25.4 5.08) (margins 0.95 0.95 0.95 0.95) (span 1 1) '
         f'(fill (type none)) {FONT} (uuid "{_uid(51)}"))))')


def test_a_staying_table_without_a_uuid_is_no_reason_to_refuse(tools, sch, no_cli):
    fx.edit(sch, _add(TABLE))
    assert _propose(tools, sch, 0, 2.54)["ok"] is True


def test_items_without_a_uuid_are_kept_apart(tools, sch):
    root = write_layer.load(sch)
    root.children.extend(write_layer.parse_string(f'(image (at {x} 101.6) (data "{PNG}"))') for x in (203.2, 215.9))
    ids = [i.id for i in sheet_block_move._items(root)]
    assert len(set(ids)) == len(ids)
