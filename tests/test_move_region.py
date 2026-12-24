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
from tests import move_region_fixture as fx
from tests._fixture_copy import copy_fixture

SExp = write_layer.SExp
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


def test_a_region_moves_as_one_unit_and_an_edge_wire_gets_a_right_angled_jog(tools, sch, tmp_path):
    old, nets, erc = fx.nodes(sch), fx.nets(sch, tmp_path), kicad_cli.run_erc(sch)
    result = _moved(tools, sch, -5.08, 10.16)
    assert result["moved"] == {"junction": 1, "label": 2, "symbol": 3, "text": 1, "wire": 7}
    assert fx.symbol_at(sch) == {"R1": (45.72, 60.96), "R2": (58.42, 60.96), "R3": (88.9, 62.23), "#PWR01": (45.72, 71.12), "#PWR02": (88.9, 71.12)}
    assert fx.text_at(sch) == {"IN": (52.07, 49.53), "OUT": (63.5, 68.58), "block": (40.64, 45.72), "stays": (120.65, 35.56)}
    (edge,) = result["edge_wires"]
    path = [tuple(p) for p in edge["now"]]
    assert path[0] == (58.42, 68.58) and path[-1] == (88.9, 58.42) and len(path) == 4 and len(edge["added"]) == 2
    assert all(a[0] == b[0] or a[1] == b[1] for a, b in zip(path, path[1:], strict=False))
    assert {_w(*a, *b) for a, b in zip(path, path[1:], strict=False)} <= fx.wires(sch)
    assert _w(52.07, 53.34, 58.42, 53.34) in fx.wires(sch)  # an inner corner wire, on no pin
    new = fx.nodes(sch)
    for ref in ("R3", "#PWR02"):
        uid = next(u for u, n in old.items() if n.name == "symbol" and se._ref(n) == ref)
        assert write_layer.serialise(new[uid]) == write_layer.serialise(old[uid])
    assert fx.nets(sch, tmp_path) == nets
    assert len(kicad_cli.run_erc(sch)["sheets"][0]["violations"]) == len(erc["sheets"][0]["violations"])


def test_property_texts_move_with_their_symbol(tools, sch, no_cli):
    def texts(node):
        return [se._at(p) for p in se._kids(node, "property")]
    uid = _uuid_of(sch, "symbol", lambda n: se._ref(n) == "R1")
    before = texts(fx.nodes(sch)[uid])
    _moved(tools, sch, -5.08, 10.16)
    assert texts(fx.nodes(sch)[uid]) == [(pytest.approx(x - 5.08), pytest.approx(y + 10.16), a) for x, y, a in before]


def test_drag_stretches_the_edge_wire_straight(tools, sch, no_cli):
    # OUT sits on the middle of the edge wire, so a slanted wire would lose it
    assert "OUT" in _refused(tools, sch, "no_clear_path", 0, 10.16, edge_wires="drag")["reason"]
    # R2 below its own wire: the wire would run back through the resistor
    assert "R2" in _refused(tools, sch, "no_clear_path", 0, 10.16, references=["R1", "R2", "#PWR01"], edge_wires="drag")["reason"]
    (edge,) = _moved(tools, sch, -2.54, 0, references=["R1", "R2", "#PWR01"], edge_wires="drag")["edge_wires"]
    assert edge["now"] == [[60.96, 54.61], [63.5, 58.42]] and edge["added"] == []
    assert _w(60.96, 54.61, 63.5, 58.42) in fx.wires(sch)


def test_a_move_along_the_edge_wire_only_changes_its_length(tools, sch, no_cli):
    (edge,) = _moved(tools, sch, -5.08, 0)["edge_wires"]
    assert edge["now"] == [[58.42, 58.42], [88.9, 58.42]] and edge["added"] == []
    assert len(fx.wires(sch)) == 9


def test_an_edge_wire_that_would_shrink_to_a_point_is_refused(tools, sch):
    assert tools["add_wires"](str(sch), [{"p1": [152.4, 50.8], "p2": [160.02, 50.8], "route": "direct", "snap": False}])["status"] == "ok"
    region = {"x1": 150, "y1": 49, "x2": 155, "y2": 52}
    _refused(tools, sch, "empty_block", 2.54, 0, region=region)  # one wire end alone is no block
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 152.4, "y": 50.8, "text": "TIP", "snap": False}])["status"] == "ok"
    assert _propose(tools, sch, 5.08, 0, region=region)["ok"] is True
    assert "both ends" in _refused(tools, sch, "no_clear_path", 7.62, 0, region=region)["reason"]


def test_refuse_mode_names_the_edge_wire(tools, sch):
    result = _refused(tools, sch, "crosses_region", 0, 10.16, edge_wires="refuse")
    assert [w["kind"] for w in result["crossing"]] == ["wire"]
    assert _propose(tools, sch, 0, 10.16, edge_wires="refuse", region={**REGION, "x2": 100, "y2": 80})["ok"] is True


def test_a_list_takes_the_wiring_between_its_items_along(tools, sch, tmp_path):
    nets = fx.nets(sch, tmp_path)
    result = _moved(tools, sch, -2.54, 0, references=["R1", "R2", "#PWR01"])
    assert result["moved"] == {"junction": 1, "label": 1, "symbol": 3, "wire": 6}
    assert result["came_along_count"] == 8
    assert fx.text_at(sch) == {"IN": (54.61, 39.37), "OUT": (68.58, 58.42), "block": (45.72, 35.56), "stays": (120.65, 35.56)}
    (edge,) = result["edge_wires"]
    assert edge["was"] == [[63.5, 54.61], [63.5, 58.42]] and edge["now"][0] == [60.96, 54.61] and edge["now"][-1] == [63.5, 58.42]
    assert fx.nets(sch, tmp_path) == nets


def test_a_label_on_a_named_pin_comes_along_when_the_wiring_goes_on_to_other_parts(tools, sch, no_cli):
    assert tools["add_labels"](str(sch), [{"kind": "label", "x": 63.5, "y": 46.99, "text": "TAP", "snap": False, "stub": False}])["status"] == "ok"
    result = _moved(tools, sch, 2.54, 0, references=["R2"])
    assert result["moved"] == {"label": 1, "symbol": 1} and len(result["edge_wires"]) == 2
    assert fx.text_at(sch)["TAP"] == (66.04, 46.99) and fx.text_at(sch)["IN"] == (57.15, 39.37)


def test_items_by_uuid(tools, sch, no_cli):
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "block")
    result = _moved(tools, sch, 0, 2.54, uuids=[note])
    assert result["moved"] == {"text": 1} and fx.text_at(sch)["block"] == (45.72, 38.1)
    assert _refused(tools, sch, "not_found", 0, 2.54, uuids=["nope"], references=["R9"])["not_found"] == ["R9", "nope"]


# --------------------------------------------------------------------------- the edge of the block


def _rectangle(uid: str, x1, y1, x2, y2) -> SExp:
    n = write_layer.number
    return SExp.list("rectangle", SExp.list("start", n(x1), n(y1)), SExp.list("end", n(x2), n(y2)),
                     SExp.list("stroke", SExp.list("width", n(0)), SExp.list("type", write_layer.symbol("default"))),
                     SExp.list("fill", SExp.list("type", write_layer.symbol("none"))), SExp.list("uuid", write_layer.string(uid)))


def test_a_shape_in_the_block_moves_and_a_frame_around_it_stays(tools, sch, no_cli):
    inner, frame = "11111111-1111-4111-8111-111111111111", "22222222-2222-4222-8222-222222222222"
    fx.edit(sch, lambda root: root.children.extend([_rectangle(inner, 41.91, 34.29, 71.12, 66.04), _rectangle(frame, 30.48, 30.48, 100.33, 80.01)]))
    result = _moved(tools, sch, 0, 2.54)
    assert [i["uuid"] for i in result["left_in_place"]] == [frame]
    start = {u: tuple(fx.nodes(sch)[u].find_children("start")[0].get_float(k) for k in (0, 1)) for u in (inner, frame)}
    assert start == {inner: (41.91, 36.83), frame: (30.48, 30.48)}


def test_a_symbol_partly_inside_is_refused(tools, sch):
    result = _refused(tools, sch, "crosses_region", 0, 2.54, region={**REGION, "y2": 52.07})
    assert {i["reference"] for i in result["crossing"]} == {"R1", "R2"}


def test_a_rail_that_passes_through_is_not_cut(tools, sch):
    fx.edit(sch, lambda root: [se._remove(root, [n for n in se._kids(root, "wire") if _w(57.15, 43.18, 63.5, 43.18) == frozenset(se._wire_ends(n))]),
                               [se._set_wire_end(n, 1, 63.5, 43.18) for n in se._kids(root, "wire") if _w(50.8, 43.18, 57.15, 43.18) == frozenset(se._wire_ends(n))]])
    result = _refused(tools, sch, "would_disconnect", 0, -2.54, region={"x1": 53.34, "y1": 36.83, "x2": 60.96, "y2": 45.72})
    assert any("junction" in name for pair in result["contacts"]["lost"] for name in pair)


def test_a_sheet_symbol_is_refused(tools, sch):
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    added = tools["add_sheet_symbols"](str(sch), [{"name": "child", "file": "child.kicad_sch", "x": 152.4, "y": 50.8, "height": 25.4, "pins": [{"name": "SER", "direction": "input"}]}])
    assert added["ok"] is True, added
    assert _refused(tools, sch, "unsupported_item", 0, 2.54, region={"x1": 140, "y1": 40, "x2": 200, "y2": 90})["unsupported"][0]["kind"] == "sheet"
    _refused(tools, sch, "crosses_region", 0, 2.54, region={"x1": 160, "y1": 40, "x2": 200, "y2": 90})


# --------------------------------------------------------------------------- the place


def test_a_new_contact_is_refused_even_on_the_same_net(tools, sch):
    result = _refused(tools, sch, "would_connect", 38.1, 10.16, references=["#PWR01"], edge_wires="drag")  # GND on GND
    assert all("GND" in " ".join(p) or "#PWR0" in " ".join(p) for p in result["contacts"]["gained"])


def test_a_pin_on_the_middle_of_a_wire_is_refused(tools, sch):
    # R3 pin 1 would end on the body of the wire (57.15, 43.18)-(63.5, 43.18), which kicad-cli does not join
    _refused(tools, sch, "would_connect", -27.94, -15.24, references=["R3"], edge_wires="drag")


def test_a_symbol_on_a_symbol_is_refused(tools, sch):
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R4", "value": "4k"}])["status"] == "ok"
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 167.64, "y": 50.8, "ref": "R5", "value": "5k"}])["status"] == "ok"
    result = _refused(tools, sch, "lands_on_items", -13.97, 1.27, references=["R5"])
    (bodies,) = [o for o in result["overlaps"] if o["kind"] == "symbol_symbol"]
    assert {i["reference"] for i in bodies["items"]} == {"R4", "R5"}


def test_a_text_on_a_symbol_or_a_wire_is_refused(tools, sch):
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "ref": "R4", "value": "4k"}])["status"] == "ok"
    assert tools["add_wires"](str(sch), [{"p1": [172.72, 44.45], "p2": [172.72, 60.96], "route": "direct", "snap": False}])["status"] == "ok"
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    assert _refused(tools, sch, "lands_on_items", 31.75, 15.24, uuids=[note])["overlaps"][0]["estimated"] is True
    assert _refused(tools, sch, "lands_on_items", 52.07, 17.78, uuids=[note])["overlaps"][0]["kind"] == "text_wire"


def test_the_wire_through_a_body_check(tools, sch):
    """A vertical wire beside the pins of a resistor turned by 90 degrees runs through its body and touches no pin."""
    assert tools["add_symbols"](str(sch), [{"lib_id": "Device:R", "x": 152.4, "y": 50.8, "rotation": 90, "ref": "R4", "value": "4k"}])["status"] == "ok"
    assert tools["add_wires"](str(sch), [{"p1": [172.72, 40.64], "p2": [172.72, 60.96], "route": "direct", "snap": False}])["status"] == "ok"
    wire = _uuid_of(sch, "wire", lambda n: _w(172.72, 40.64, 172.72, 60.96) == frozenset(se._wire_ends(n)))
    for selection, dx in (({"uuids": [wire]}, -20.32), ({"references": ["R4"]}, 20.32)):
        assert "wire_symbol" in {o["kind"] for o in _refused(tools, sch, "lands_on_items", dx, 0, **selection)["overlaps"]}


@pytest.mark.parametrize("dy", [-27.94, -45.72])
def test_leaving_the_frame_or_the_page_is_refused(tools, sch, dy):
    assert "page" in _refused(tools, sch, "outside_page", 0, dy, edge_wires="elbow")["reason"]


def test_a_shape_off_the_page_and_an_item_further_off_the_page_are_refused(tools, sch, no_cli):
    uid = "11111111-1111-4111-8111-111111111111"
    fx.edit(sch, lambda root: root.children.append(_rectangle(uid, 2.54, 101.6, 12.7, 106.68)))
    _refused(tools, sch, "outside_page", -5.08, 0, uuids=[uid])
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    fx.edit(sch, lambda root: [se._set_at(n, 120.65, 220.98) for n in se._kids(root, "text") if se._uuid(n) == note])
    _refused(tools, sch, "outside_page", 0, 2.54, uuids=[note])
    assert _propose(tools, sch, 0, -2.54, uuids=[note])["ok"] is True  # still off the page, but nearer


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


# --------------------------------------------------------------------------- what the netlist cannot show (issue 567)


def _set_reference(root: SExp, old: str, new: str) -> None:
    for node in se._kids(root, "symbol"):
        if se._ref(node) == old:
            write_layer.set_string(se._property(node, "Reference"), 1, new)
            for entry in (e for i in node.find_children("instances") for p in i.find_children("project") for e in p.find_children("path")):
                write_layer.set_string(entry.find_children("reference")[0], 0, new)


@pytest.mark.parametrize("old, new", [("R3", "R1"), ("R3", "R?"), ("R2", "R1"), ("R1", "R?")])
def test_shared_or_open_references_are_told_apart(tools, sch, monkeypatch, old, new):
    """Issue 567: the block moves, and a pin that leaves its net is still seen (the contact check is off for that)."""
    fx.edit(sch, lambda root: _set_reference(root, old, new))
    assert _propose(tools, sch, 0, 2.54)["ok"] is True
    _no_contact_check(monkeypatch)
    uid = next(u for u, n in fx.nodes(sch).items() if n.name == "symbol" and se._same(se._at(n)[:2], (50.8, 50.8)))  # R1, as built
    result = _refused(tools, sch, "connectivity_changed", 38.1, 3.81, uuids=[uid], edge_wires="drag")
    assert "BPU" not in str(result), result


def test_a_shared_reference_that_cannot_be_told_apart_is_refused(tools, sch):
    fx.edit(sch, lambda root: _set_reference(root, "R3", "R1"))
    fx.edit(sch, lambda root: write_layer.set_string(next(n for n in root.find_children("label") if n.get_string(0) == "IN"), 0, "${X}"))
    assert "R1" in _refused(tools, sch, "connectivity_unverifiable", 0, 2.54)["reason"]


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


# --------------------------------------------------------------------------- the checkpoint


def test_drift_and_a_spent_token_are_refused(tools, sch, no_cli):
    first, second = (_propose(tools, sch, 0, 2.54)["revision_token"] for _ in range(2))
    done = tools["confirm_move_region"](str(sch), first)
    assert done["written"] is True, done
    after = sch.read_bytes()
    assert tools["confirm_move_region"](str(sch), first)["code"] == "invalid_token"
    assert tools["confirm_move_region"](str(sch), second)["code"] == "drift_detected"
    assert sch.read_bytes() == after


def test_an_open_sheet_is_refused_and_the_token_stays_valid(tools, sch, no_cli):
    token = _propose(tools, sch, 0, 2.54)["revision_token"]
    lock = sch.parent / f"~{sch.name}.lck"
    lock.write_text("{}", encoding="utf-8")
    assert tools["confirm_move_region"](str(sch), token)["code"] == "file_open_in_kicad"
    lock.unlink()
    assert tools["confirm_move_region"](str(sch), token)["written"] is True


# --------------------------------------------------------------------------- KiCad's own sheets


def _demo(tmp_path, name) -> Path:
    if not (DEMOS / name).is_dir():
        pytest.skip("KiCad demos not installed")
    return copy_fixture(DEMOS / name, tmp_path / name)


def test_parallel_wires_of_a_connector_get_jogs_that_do_not_touch(tools, tmp_path):
    sch = _demo(tmp_path, "interf_u") / "interf_u.kicad_sch"
    nets = fx.nets(sch, tmp_path)
    result = _moved(tools, sch, 1.27, 1.27, region={"x1": 170, "y1": 15, "x2": 210, "y2": 70})
    assert len(result["edge_wires"]) > 10 and fx.nets(sch, tmp_path) == nets


def test_one_unit_of_a_part_moves_and_its_other_units_stay(tools, tmp_path):
    sch = _demo(tmp_path, "pic_programmer") / "pic_programmer.kicad_sch"
    units = {u: se._at(n)[:2] for u, n in fx.nodes(sch).items() if n.name == "symbol" and se._ref(n) == "U2"}
    result = _moved(tools, sch, 2.54, 2.54, region={"x1": 80, "y1": 66, "x2": 135, "y2": 93})
    now = {u: se._at(n)[:2] for u, n in fx.nodes(sch).items() if u in units}
    assert len(units) == 4 and sum(now[u] != units[u] for u in units) == 1
    assert [s["reference"] for s in result["symbols"]].count("U2") == 1


def test_a_sheet_used_twice_is_checked_in_its_project(tools, tmp_path):
    root = _demo(tmp_path, "complex_hierarchy") / "complex_hierarchy.kicad_sch"
    result = _propose(tools, root.parent / "ampli_ht.kicad_sch", 0, 2.54, region={"x1": 28, "y1": 45, "x2": 50, "y2": 62}, root_sch=str(root))
    assert result["ok"] is True, result
    assert "standalone_sheet" not in result and result["connectivity"]["nets_before"] > 40
    assert result["edge_wires"]


def test_a_bus_with_its_entries_moves_with_the_block(tools, no_cli, tmp_path):
    root = _demo(tmp_path, "vme-wren")
    result = _propose(tools, root / "pcie_connector.kicad_sch", 0, 2.54, region={"x1": 40, "y1": 50, "x2": 290, "y2": 155})
    assert result["ok"] is True, result
    assert (result["moved"]["bus"], result["moved"]["bus_entry"]) == (7, 7)
    # without the bus the entries' wires would part from it
    _refused(tools, root / "pcie_connector.kicad_sch", "crosses_region", 0, 2.54, region={"x1": 84, "y1": 50, "x2": 290, "y2": 155})


def test_a_rule_area_is_not_entered_or_left(tools, tmp_path):
    sch = _demo(tmp_path, "royalblue54L_feather") / "sch" / "Debugger.kicad_sch"
    _refused(tools, sch, "rule_area", 0, 2.54, region={"x1": 156, "y1": 44, "x2": 159.5, "y2": 47})
    _refused(tools, sch, "rule_area", 0, 2.54, uuids=[_uuid_of(sch, "netclass_flag", lambda n: True)])


# --------------------------------------------------------------------------- the sheet tree and the library copy


@pytest.mark.parametrize("root_is", ["given", "found", "missing"])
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


def test_a_reference_used_again_on_another_sheet_is_told_apart(tools, sch):
    assert tools["create_sheets"](str(sch), [{"file": "child.kicad_sch"}])["status"] == "ok"
    spec = {"file": "child.kicad_sch", "name": "child", "x": 152.4, "y": 50.8, "height": 25.4, "pins": [{"name": "SER", "direction": "input"}]}
    assert tools["add_sheet_symbols"](str(sch), [spec])["status"] == "ok"
    child = sch.parent / "child.kicad_sch"
    assert tools["add_symbols"](str(child), [{"lib_id": "Device:R", "x": 101.6, "y": 101.6, "ref": "R8", "value": "1k"}])["status"] == "ok"
    fx.edit(child, lambda root: _set_reference(root, "R8", "R1"))
    assert _propose(tools, sch, 0, 2.54)["ok"] is True
    child.unlink()  # a sheet of the tree that cannot be read
    _refused(tools, sch, "sheet_tree_incomplete", 0, 2.54)


def test_a_symbol_with_a_local_library_copy_moves(tools, sch, no_cli):
    def local_copy(root):
        table = se._kids(root, "lib_symbols")[0]
        entry = copy.deepcopy(next(e for e in se._kids(table, "symbol") if e.get_string(0) == "Device:R"))
        write_layer.set_string(entry, 0, "R_1")
        for sub in se._kids(entry, "symbol"):
            write_layer.set_string(sub, 0, sub.get_string(0).replace("R_", "R_1_", 1))
        table.children.append(entry)
        node = next(n for n in se._kids(root, "symbol") if se._ref(n) == "R1")
        node.children.insert(0, SExp.list("lib_name", write_layer.string("R_1")))
    fx.edit(sch, local_copy)
    _refused(tools, sch, "would_connect", 38.1, 3.81, references=["R1"], edge_wires="drag")  # its pins are read
    assert _moved(tools, sch, 0, 2.54)["moved"]["symbol"] == 3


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


@pytest.mark.parametrize("kind", [*MOVERS, "symbol"])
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


def test_an_overlap_from_before_is_no_new_one(tools, stage, no_cli):
    fx.edit(stage, _add(f'(rectangle (start 147.32 45.72) (end 157.48 55.88) {LOOK} (uuid "{_uid(93)}"))'))  # drawn over R4
    assert _propose(tools, stage, 1.27, 0, uuids=[_uid(93)])["ok"] is True


def test_a_text_on_a_pin_number_is_named(tools, sch, no_cli):
    assert tools["add_symbols"](str(sch), [{"lib_id": "Connector_Generic:Conn_01x01", "x": 152.4, "y": 50.8, "ref": "J1", "value": "C"}])["status"] == "ok"
    root = write_layer.load(sch)
    body = next(n for n in se._kids(root, "symbol") if se._ref(n) == "J1")
    number = _centre(next(b[3] for b in sheet_overlaps._pin_text_boxes(root, body)))
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    result = _refused(tools, sch, "lands_on_items", round(number[0] - 120.65, 2), round(number[1] - 35.56, 2), uuids=[note], grid=0.01)
    assert "text_over_pin_text" in {o["kind"] for o in result["overlaps"]}


def test_a_shape_smaller_than_the_tolerance_is_refused_on_a_text(tools, stage, no_cli):
    fx.edit(stage, _add(f'(rectangle (start 101.6 50.8) (end 101.9 51.1) {LOOK} (uuid "{_uid(94)}"))'))
    _refused(tools, stage, "lands_on_items", 139.7, 50.8, uuids=[_uid(94)])


# --------------------------------------------------------------------------- rule areas


def _area(x1, y1, x2, y2) -> str:
    return (f"(rule_area (exclude_from_sim no) (in_bom yes) (on_board yes) (dnp no) (polyline (pts (xy {x1} {y1}) (xy {x2} {y1}) (xy {x2} {y2}) (xy {x1} {y2}) (xy {x1} {y1})) "
            f'(stroke (width 0) (type dash)) (fill (type none)) (uuid "{_uid(80)}")))')


@pytest.mark.parametrize("mode", ["elbow", "drag"])
@pytest.mark.parametrize("area", [(74.93, 60.96, 82.55, 81.28), (73.66, 54.61, 75.5, 60.96)], ids=["enter", "leave"])
def test_an_edge_wire_that_enters_or_leaves_a_rule_area_is_refused(tools, sch, no_cli, area, mode):
    fx.edit(sch, lambda root: se._remove(root, [n for n in se._kids(root, "label") if n.get_string(0) == "OUT"]))  # it would part from a slanted wire
    assert _propose(tools, sch, 0, 10.16, edge_wires=mode)["ok"] is True
    fx.edit(sch, _add(_area(*area)))
    assert "edge wire" in _refused(tools, sch, "rule_area", 0, 10.16, edge_wires=mode)["reason"]


def test_a_block_that_enters_a_rule_area_is_refused(tools, sch, no_cli):
    fx.edit(sch, _add(_area(116.84, 45.72, 132.08, 55.88)))
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "stays")
    _refused(tools, sch, "rule_area", 0, 15.24, uuids=[note])
    assert _propose(tools, sch, 0, 2.54, uuids=[note])["ok"] is True


# --------------------------------------------------------------------------- buses, lists


def test_a_bus_that_passes_through_the_region_stays_and_is_listed(tools, sch, no_cli):
    fx.edit(sch, _add(f'(bus (pts (xy 48.26 20.32) (xy 48.26 101.6)) (stroke (width 0) (type default)) (uuid "{_uid(70)}"))'))
    result = _propose(tools, sch, 0, 2.54)
    assert result["ok"] is True and [i["uuid"] for i in result["left_in_place"]] == [_uid(70)], result


def test_a_bus_entry_cut_by_the_region_is_refused(tools, stage, no_cli):
    x = se._at(write_layer.parse_string(MOVERS["bus_entry"][1]))[0]
    region = {"x1": x - 1.27, "y1": 168.91, "x2": x + 1.27, "y2": 181.61}
    assert _refused(tools, stage, "crosses_region", 0, 2.54, region=region)["crossing"][0]["kind"] == "bus_entry"


def test_wiring_that_ends_at_an_unnamed_bus_entry_does_not_come_along(tools, stage, no_cli):
    fx.edit(stage, _add(f'(wire (pts (xy 152.4 54.61) (xy 152.4 63.5)) (stroke (width 0) (type default)) (uuid "{_uid(71)}"))',
                        f'(bus_entry (at 152.4 63.5) (size 2.54 2.54) (stroke (width 0) (type default)) (uuid "{_uid(72)}"))'))
    result = _propose(tools, stage, 2.54, 0, references=["R4"])
    assert result["ok"] is True and result["came_along"] == [] and [e["uuid"] for e in result["edge_wires"]] == [_uid(71)], result
    both = _propose(tools, stage, 2.54, 0, references=["R4"], uuids=[_uid(72)])
    assert [i["uuid"] for i in both["came_along"]] == [_uid(71)] and both["edge_wires"] == [], both


def test_a_label_at_the_point_of_a_named_label_comes_along(tools, stage, no_cli):
    fx.edit(stage, _add(f'(global_label "G" (shape input) (at 203.2 101.6 180) (effects (font (size 1.27 1.27)) (justify right)) (uuid "{_uid(73)}"))'))
    assert [i["uuid"] for i in _propose(tools, stage, 0, 12.7, uuids=[_uid(91)])["came_along"]] == [_uid(73)]


def test_the_texts_say_what_the_block_selection_does(tools):
    text = " ".join(tools["propose_move_region"].__doc__.split())
    for words in ("a bus with one end inside", "with both ends outside stays and is listed in left_in_place", "a bus entry that is not named stops it",
                  "the bounding box of a rule area", "left_in_place_count", "warnings_count", "move_sheet_symbols"):
        assert words in text, words


# --------------------------------------------------------------------------- contacts


def test_a_wire_and_label_do_not_part_from_a_sheet_pin(tools, stage, no_cli):
    sheet = next(iter(se._kids(write_layer.load(stage), "sheet")))
    x, y = se._at(se._kids(sheet, "pin")[0])[:2]
    fx.edit(stage, _add(f'(wire (pts (xy {x:g} {y:g}) (xy {x - 7.62:g} {y:g})) (stroke (width 0) (type default)) (uuid "{_uid(60)}"))'))
    assert "sheet" in _refused(tools, stage, "would_disconnect", 0, 5.08, uuids=[_uid(60)])["reason"]


def _on_a_line(line: str, kind: str):
    """A free vertical wire or bus with a bus entry or a class flag on its middle (the entry goes away from it)."""
    item = ("bus_entry (at 101.6 109.22) (size 2.54 2.54) (stroke (width 0) (type default))" if kind == "bus_entry"
            else f'netclass_flag "" (length 2.54) (shape round) (at 101.6 109.22 0) (fields_autoplaced yes) {FONT}')
    return _add(f'({line} (pts (xy 101.6 101.6) (xy 101.6 116.84)) (stroke (width 0) (type default)) (uuid "{_uid(61)}"))', f'({item} (uuid "{_uid(62)}"))')


@pytest.mark.parametrize(("line", "kind"), [("bus", "bus_entry"), ("wire", "netclass_flag")])
def test_what_joins_the_middle_of_a_line_does_not_part_from_it(tools, sch, no_cli, line, kind):
    fx.edit(sch, _on_a_line(line, kind))
    _refused(tools, sch, "would_disconnect", 7.62, 0, region={"x1": 100.33, "y1": 107.95, "x2": 105.41, "y2": 113.03})


def test_a_bus_entry_on_the_middle_of_a_wire_is_not_joined_to_it(tools, sch, no_cli):
    fx.edit(sch, _on_a_line("wire", "bus_entry"))
    result = _propose(tools, sch, 7.62, 0, uuids=[_uid(62)])
    assert result["ok"] is True and result["came_along"] == [], result


def test_a_pair_that_only_touched_and_is_then_joined_is_a_gain():
    pair = frozenset({("a",), ("b",)})
    touching, joined = {pair: frozenset({"touching"})}, {pair: frozenset({"joined"})}
    assert sheet_block_move._contact_changes(touching, joined) == ([], [pair])
    assert sheet_block_move._contact_changes(touching, {}) == ([], [])
    assert sheet_block_move._contact_changes(joined, touching) == ([pair], [pair])


# --------------------------------------------------------------------------- unreadable items, references, drift


def test_an_edge_wire_without_a_uuid_is_refused(tools, sch, no_cli):
    fx.edit(sch, lambda root: [se._remove(n, n.find_children("uuid")) for n in se._kids(root, "wire") if _w(63.5, 58.42, 88.9, 58.42) == frozenset(se._wire_ends(n))])
    assert "no uuid" in _refused(tools, sch, "unreadable_item", 0, 2.54)["reason"]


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


def test_an_empty_reference_is_refused(tools, sch):
    fx.edit(sch, lambda root: _set_reference(root, "R3", ""))
    assert "(empty)" in _refused(tools, sch, "connectivity_unverifiable", 0, 2.54)["reason"]


def test_a_change_of_another_sheet_of_the_project_is_drift(tools, stage, no_cli):
    token = _propose(tools, stage, 0, 2.54)["revision_token"]
    before = stage.read_bytes()
    fx.edit(stage.parent / "child.kicad_sch", _add(f'(text "new" (exclude_from_sim no) (at 50.8 50.8 0) {FONT} (uuid "{_uid(50)}"))'))
    result = tools["confirm_move_region"](str(stage), token)
    assert (result["code"], result["written"]) == ("drift_detected", False), result
    assert stage.read_bytes() == before


@pytest.mark.parametrize("changed", ["root sheet", "project file"])
def test_a_change_above_the_folder_of_the_sheet_is_drift(tools, tmp_path, no_cli, changed):
    root = _demo(tmp_path, "royalblue54L_feather")
    sheet = root / "sch" / "Debugger.kicad_sch"
    token = _propose(tools, sheet, 2.54, 0, uuids=[_uuid_of(sheet, "symbol", lambda n: se._ref(n) == "TP9")])["revision_token"]
    if changed == "root sheet":
        fx.edit(root / "RoyalBlue54L-Feather.kicad_sch", _add(f'(text "new" (exclude_from_sim no) (at 50.8 50.8 0) {FONT} (uuid "{_uid(50)}"))'))
    else:
        (root / "RoyalBlue54L-Feather.kicad_pro").unlink()
    result = tools["confirm_move_region"](str(sheet), token)
    assert (result["code"], result["written"]) == ("drift_detected", False), result


# --------------------------------------------------------------------------- the result


def test_the_connectivity_refusal_offers_no_override(tools, sch, monkeypatch):
    _no_contact_check(monkeypatch)
    result = _refused(tools, sch, "connectivity_changed", 38.1, 3.81, references=["R1"], edge_wires="drag")
    assert "allow_connectivity_change" not in result["reason"] and "nothing was written" in result["reason"]
    assert result["connectivity"]["changed"] is True and result["connectivity"]["changes"]["count"] >= 1


def test_cut_lists_come_with_their_count(tools, sch, no_cli):
    fx.edit(sch, lambda root: root.children.extend(_rectangle(_uid(100 + k), 30.48, 30.48, 100.33, 80.01) for k in range(60)))
    result = _propose(tools, sch, 0, 2.54)
    assert (result["left_in_place_count"], len(result["left_in_place"])) == (60, se.MAX_LISTED), result
    assert result["warnings_count"] == len(result["warnings"])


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


@pytest.mark.parametrize("target", ["symbol", "text"])
@pytest.mark.parametrize(("w", "h"), [(0.2, 0.2), (0.24, 0.24), (0.4, 0)])
def test_a_very_small_shape_is_refused(tools, stage, no_cli, target, w, h):
    x, y = (152.4, 50.8) if target == "symbol" else (241.3, 101.6)
    node = f"(polyline (pts (xy 25.4 120.65) (xy {25.4 + w} {120.65 + h})) {LOOK}" if h == 0 else f"(rectangle (start 25.4 120.65) (end {25.4 + w} {120.65 + h}) {LOOK}"
    fx.edit(stage, _add(f'{node} (uuid "{_uid(95)}"))'))
    _refused(tools, stage, "lands_on_items", round(x - 25.4, 2), round(y - 120.65, 2), uuids=[_uid(95)], grid=0.01)


def test_the_text_states_what_counts_by_its_anchor_and_the_smallest_overlap(tools):
    text = " ".join(tools["propose_move_region"].__doc__.split())
    for words in ("an image and a directive label count by their anchor alone", "Small overlaps may be missed", "has no uuid"):
        assert words in text, words


def test_a_text_that_already_lay_on_a_text_box_may_move_on_it(tools, stage, no_cli):
    fx.edit(stage, _add(f'(label "IN_BOX" (at 157.48 109.22 0) (effects (font (size 1.27 1.27)) (justify left bottom)) (uuid "{_uid(96)}"))'))
    assert _propose(tools, stage, 1.27, 0, uuids=[_uid(96)])["ok"] is True


def test_an_edge_wire_that_must_cross_a_text_is_a_counted_warning(tools, sch, no_cli):
    # the text fills the gap between the old and the new height of the wire, so every jog crosses it
    fx.edit(sch, _add(f'(text "{"W" * 20}" (exclude_from_sim no) (at 80.01 60.96 0) {FONT} (uuid "{_uid(97)}"))'))
    result = _propose(tools, sch, 0, 5.08)
    assert result["ok"] is True, result
    assert {w["code"] for w in result["warnings"]} == {"edge_wire_over_text"} and result["warnings_count"] == len(result["warnings"]) > 0


def test_a_slanted_bus_beside_the_region_is_not_listed(tools, sch, no_cli):
    # its box covers the region, its line runs past the corner (72.39, 67.31)
    fx.edit(sch, _add(f'(bus (pts (xy 30.48 127) (xy 132.08 25.4)) (stroke (width 0) (type default)) (uuid "{_uid(98)}"))'))
    result = _propose(tools, sch, 0, 2.54)
    assert result["ok"] is True and result["left_in_place"] == [], result


@pytest.mark.parametrize("kind", ["text", "junction", "wire", "symbol"])
def test_an_item_without_a_uuid_anywhere_on_the_sheet_is_refused(tools, sch, no_cli, kind):
    def strip(root):
        node = {"text": lambda n: n.get_string(0) == "stays", "symbol": lambda n: se._ref(n) == "R3", "junction": lambda n: True,
                "wire": lambda n: _w(88.9, 66.04, 88.9, 71.12) == frozenset(se._wire_ends(n))}[kind]
        n = next(n for n in se._kids(root, kind) if node(n))
        se._remove(n, n.find_children("uuid"))
    fx.edit(sch, strip)
    block = [_uuid_of(sch, "text", lambda n: n.get_string(0) == "block")]
    assert "no uuid" in _refused(tools, sch, "unreadable_item", 0, 2.54, uuids=block)["reason"]


@pytest.mark.parametrize("grid", [5e-324, 1e-7])
def test_a_grid_finer_than_a_sheet_can_store_is_refused(tools, sch, grid):
    assert "0.0001" in _refused(tools, sch, "invalid_spec", 0, 2.54, grid=grid)["reason"]


def test_a_staying_image_without_a_uuid_is_no_reason_to_refuse(tools, sch, no_cli):
    fx.edit(sch, _add(f'(image (at 203.2 101.6) (data "{PNG}"))'))
    note = _uuid_of(sch, "text", lambda n: n.get_string(0) == "block")
    assert _propose(tools, sch, 0, 2.54, uuids=[note])["ok"] is True
    assert "images of the block" in _refused(tools, sch, "unreadable_item", 0, 2.54, region={"x1": 200, "y1": 100, "x2": 210, "y2": 110})["reason"]


# --------------------------------------------------------------------------- the second delta review


@pytest.mark.parametrize(("inside", "code"), [(0.74, None), (0.8, "lands_on_items")])
def test_how_far_a_line_must_reach_into_a_symbol(tools, stage, no_cli, inside, code):
    left = sheet_overlaps.sheet_align.symbol_box(root := write_layer.load(stage), next(n for n in se._kids(root, "symbol") if se._ref(n) == "R4"))[0]
    dx = round(left + inside - 5.08 - 25.4, 4)
    fx.edit(stage, _add(f'(polyline (pts (xy 25.4 120.65) (xy 30.48 120.65)) {LOOK} (uuid "{_uid(95)}"))'))
    assert _propose(tools, stage, dx, -69.85, uuids=[_uid(95)], grid=0.0001).get("code") == code
    text = " ".join(tools["propose_move_region"].__doc__.split())
    assert "a line counts when more than 0.5 mm of it lies deeper than 0.25 mm inside an item" in text


TABLE = ('(table (column_count 1) (border (external yes) (header yes) (stroke (width 0) (type solid))) (separators (rows yes) (cols yes) (stroke (width 0) (type solid))) '
         '(column_widths 25.4) (row_heights 5.08) (cells (table_cell "A" (exclude_from_sim no) (at 203.2 101.6 0) (size 25.4 5.08) (margins 0.95 0.95 0.95 0.95) (span 1 1) '
         f'(fill (type none)) {FONT} (uuid "{_uid(51)}"))))')


def test_a_staying_table_without_a_uuid_is_no_reason_to_refuse(tools, sch, no_cli):
    fx.edit(sch, _add(TABLE))
    assert _propose(tools, sch, 0, 2.54)["ok"] is True


def test_an_image_without_a_uuid_off_the_page_does_not_count_as_moved(tools, sch, no_cli):
    fx.edit(sch, _add(f'(image (at -25.4 101.6) (data "{PNG}"))'))  # stored last: the wires of the jog are added before it
    result = _propose(tools, sch, 0, 5.08)
    assert result["ok"] is True and any(e["added"] for e in result["edge_wires"]), result


def test_items_without_a_uuid_are_kept_apart(tools, sch):
    root = write_layer.load(sch)
    root.children.extend(write_layer.parse_string(f'(image (at {x} 101.6) (data "{PNG}"))') for x in (203.2, 215.9))
    ids = [i.id for i in sheet_block_move._items(root)]
    assert len(set(ids)) == len(ids)
