"""Issue 521: propose/confirm_connector_pin_labels writes connector pin labels from the schematic onto the silkscreen.

Small boards are the simple_led fixture (outline 136..161 x 77.5..97.5) with a header appended through the write layer
and a schematic given as the dict ``_read_schematic`` returns. The netlist itself, the real pad matching and KiCad's DRC
are tested on copies of KiCad's demo projects.
"""

from __future__ import annotations

import copy
import json
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import LineString, Point, box

from boardproof import connector_pin_labels as cpl
from boardproof import drc_compare, kicad_cli, raw_geometry, write_layer
from tests import _kicad_faults as faults
from tests import _kicad_oracle as oracle
from tests.test_silk_overlap import FIXTURE, _uid

NETS = ["VBUS", "/usb/D+", "/usb/D-", "GND"]
SHEET = FIXTURE.with_suffix(".kicad_sch")
BOARD = box(136, 77.5, 161, 97.5)


def _board(tmp_path: Path, name: str, items: list[str]) -> Path:
    """The fixture's outline with only ``items`` on it: its own parts and tracks would stand where the headers go."""
    pcb = tmp_path / f"{name}.kicad_pcb"
    root = write_layer.load(FIXTURE)
    for node in [c for c in root.children if not c.is_atom and c.name in ("footprint", "segment", "via", "zone")]:
        root.remove(node)
    for item in items:
        root.append(parse_string(item))
    write_layer.save(root, pcb)
    return pcb


def _header(ref: str = "J9", at: tuple = (148, 84, 0), side: str = "front", nets: list[str] | None = None, pitch: float = 2.54,
            extra: str = "", tag: str = "") -> str:
    """A 1xN through-hole header along its own y axis, with a courtyard 1.8 mm around the pad centres."""
    nets = NETS if nets is None else nets
    f = "F" if side == "front" else "B"
    end = (len(nets) - 1) * pitch + 1.8
    pads = "".join(
        f'(pad "{i + 1}" thru_hole circle (at 0 {round(i * pitch, 4)} {at[2]}) (size 1.7 1.7) (drill 1) (layers "*.Cu" "*.Mask")'
        f' {f"""(net "{net}")""" if net else ""} (pinfunction "Pin_{i + 1}") (uuid "{_uid(f"{ref}{tag}/pad{i}")}"))'
        for i, net in enumerate(nets)
    )
    return (
        f'(footprint "T:H{len(nets)}" (layer "{f}.Cu") (uuid "{_uid(ref + tag)}") (at {at[0]} {at[1]} {at[2]})'
        f' (property "Reference" "{ref}" (at 0 0 0) (layer "{f}.Fab") (uuid "{_uid(ref + tag + "/r")}") (effects (font (size 1 1) (thickness 0.15))))'
        f' (path "/{_uid(ref + "/symbol")}")'
        f' (fp_rect (start -1.8 -1.8) (end 1.8 {end}) (stroke (width 0.05) (type solid)) (fill no) (layer "{f}.CrtYd") (uuid "{_uid(ref + tag + "/c")}"))'
        f"{extra}{pads})"
    )


def _sch(nets: list[str] | None = None, names: list[str] | None = None, ref: str = "J9") -> dict:
    nets = NETS if nets is None else nets
    names = names or [f"Pin_{i + 1}" for i in range(len(nets))]
    return {
        "components": {ref: {"footprint": f"T:H{len(nets)}", "paths": {"/" + _uid(ref + "/symbol")}}},
        "pins": {ref: {str(i + 1): [(net, name)] for i, (net, name) in enumerate(zip(nets, names, strict=True))}},
    }


def _plan(pcb: Path, sch: dict | None = None, refs: list[str] | None = None, clearance: float = 0.15, path: Path | None = None) -> dict:
    return cpl._plan(write_layer.load(pcb), sch or _sch(), refs or ["J9"], clearance, 1.0, 0.15, path)


def _out(pcb: Path, name: str = "out") -> Path:
    return pcb.parent.parent / f"{pcb.parent.name}_{name}"


@pytest.fixture
def given(tmp_path, monkeypatch):
    """``given(sch)`` makes the tool read ``sch`` as the schematic's netlist; the .kicad_sch file only stands there."""

    def use(sch: dict, folder: Path = tmp_path) -> None:
        shutil.copy(SHEET, folder / "root.kicad_sch")
        monkeypatch.setattr(cpl, "_read_schematic", lambda path, exporter: copy.deepcopy(sch))

    return use


def _propose(pcb: Path, refs: list[str] | None = None, name: str = "out", **kw) -> dict:
    return cpl.propose_connector_pin_labels(pcb, refs or ["J9"], pcb.parent / "root.kicad_sch", _out(pcb, name), **kw)


def _apply(pcb: Path, name: str = "out", **kw) -> tuple[dict, Path]:
    proposed = _propose(pcb, name=name, **kw)
    assert proposed["status"] == "proposed", proposed
    done = cpl.confirm_connector_pin_labels(pcb, proposed["revision_token"])
    assert done["status"] == "applied", done
    return done, Path(done["output_pcb"])


def _texts(pcb: Path) -> list:
    return [c for c in write_layer.load(pcb).children if not c.is_atom and c.name == "gr_text"]


def _by_pad(plan: dict) -> dict[str, dict]:
    return {row["pad"]: row for row in plan["labels"]}


def _edit(pcb: Path, change) -> None:
    root = write_layer.load(pcb)
    change(root)
    write_layer.save(root, pcb)


def _fp(root, ref: str = "J9"):
    return next(f for f in cpl._footprints(root) if raw_geometry.reference_of(f) == ref)


# --- what a label says -----------------------------------------------------------------------------


@pytest.mark.parametrize(("number", "pin", "net", "expected"), [
    ("1", "VBUS", "/usb/5V", ("VBUS", "pin_name")),
    ("A4", "VBUS", "unconnected-(J1-VBUS-PadA4)", ("VBUS", "pin_name")),
    ("3", "~{RESET}", "Net-(J8-~{RESET})", ("~{RESET}", "pin_name")),
    ("1", "Pin_1", "/power/+5V", ("+5V", "net_name")),
    ("1", "P1", "GND", ("GND", "net_name")),
    ("1", "P", "/pair_p", ("P", "pin_name")),
    ("7", "7", "/a/b/SCL", ("SCL", "net_name")),
    ("a1", "Pin_a1", "GND", ("GND", "net_name")),
    ("A1", "A1", "GND", ("GND", "net_name")),
    ("T", "", "/AUDIO", ("AUDIO", "net_name")),
    ("1", "~", "GND", ("GND", "net_name")),
    ("1", "1", "/x/VPP{slash}MCLR", ("VPP/MCLR", "net_name")),
])
def test_the_label_is_the_pin_name_or_for_a_generic_one_the_net_name(number, pin, net, expected):
    assert cpl.label_text(number, pin, net) == expected


@pytest.mark.parametrize(("pin", "net", "reason"), [
    ("Pin_1", "Net-(J1-Pin_1)", "no useful name"),
    ("Pin_1", "unconnected-(J1-Pin_1-Pad1)", "no useful name"),
    ("Pin_1", "", "no useful name"),
    ("MountPin", "GND", "mounting pin"),
    ("${VALUE}", "GND", "text variable"),
    ("Pin_1", "/@{1+1}", "text variable"),
    ("A{return}B", "GND", "line break"),
    ("Pin_1", "/x ", "blanks"),
    ("Pin_1", "/sheet/", "empty"),
    ("A\u2028B", "GND", "line break"),
])
def test_a_pin_without_a_useful_name_gets_no_text_and_a_reason(pin, net, reason):
    text, why = cpl.label_text("1", pin, net)
    assert text == "" and reason in why


# --- against KiCad's own projects --------------------------------------------------------------------


def _raw_netlist(sch: Path, out: Path) -> dict[tuple[str, str], tuple[str, str]]:
    """(reference, pad) -> (net, pinfunction) read by this test from kicad-cli's file."""
    root = write_layer.load(kicad_cli.export_netlist(sch, out))
    pins = {}
    for net in root.find("nets").find_all("net"):
        for node in net.find_all("node"):
            fn = node.find("pinfunction")
            pins[str(node.find("ref").values[0]), str(node.find("pin").values[0])] = (str(net.find("name").values[0]), str(fn.values[0]) if fn else "")
    return pins


def test_demo_labels_match_the_netlist_pass_drc_and_a_second_run_changes_nothing(kicad_demo, tmp_path):
    project = kicad_demo("complex_hierarchy")
    pcb = project / "complex_hierarchy.kicad_pcb"
    before = pcb.read_bytes()
    proposed = cpl.propose_connector_pin_labels(pcb, ["P*"], output_dir=tmp_path / "one")
    assert proposed["status"] == "proposed" and pcb.read_bytes() == before, proposed
    assert not proposed["refused"]
    pins = _raw_netlist(pcb.with_suffix(".kicad_sch"), tmp_path / "n.net")
    assert {row["source"] for row in proposed["labels"]} == {"pin_name", "net_name"}
    for row in proposed["labels"]:
        net, function = pins[row["reference"], row["pad"]]
        assert row["net"] == net
        assert row["text"] == (function.removesuffix(f"_{row['pad']}") if row["source"] == "pin_name" else net.rsplit("/", 1)[-1])
    assert len(proposed["labels"]) >= 6
    # every pin of every connector is accounted for exactly once
    told = [(r["reference"], r["pad"]) for r in proposed["labels"] + proposed["not_labelled"]]
    assert sorted(told) == sorted(k for k in pins if k[0].startswith("P"))

    done = cpl.confirm_connector_pin_labels(pcb, proposed["revision_token"])
    assert done["status"] == "applied" and done["drc_new_findings"] == 0, done
    assert pcb.read_bytes() == before
    out = Path(done["output_pcb"])
    pads = {(f.reference, p.number): Point(p.at_mm).buffer(min(p.size_mm) / 2) for f in raw_geometry.read_footprints(write_layer.load(out)) for p in f.pads}
    for row in done["labels"]:  # the nearest pad, measured here from the raw tokens
        at = Point(row["at"][:2])
        assert min(pads, key=lambda k: pads[k].distance(at)) == (row["reference"], row["pad"])
    again = cpl.propose_connector_pin_labels(out, ["P*"], output_dir=tmp_path / "two")
    assert again["status"] == "nothing_to_do" and again["revision_token"] is None
    assert {r["action"] for r in again["labels"]} == {"kept"} and len(again["labels"]) == len(done["labels"])


def test_two_swapped_pad_nets_refuse_the_connector_by_name(kicad_demo, tmp_path):
    """The board says pin 1 is the net of pin 2: a label from order or position would be wrong."""
    pcb = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_pcb"

    def swap(root):
        a, b = (p.find("net") for p in cpl._kids(_fp(root, "P301"), "pad"))
        first, second = str(a.values[0]), str(b.values[0])
        write_layer.set_string(a, 0, second)
        write_layer.set_string(b, 0, first)

    _edit(pcb, swap)
    found = cpl.propose_connector_pin_labels(pcb, ["P301", "P302"], output_dir=tmp_path / "o")
    assert [r["reference"] for r in found["refused"]] == ["P301"]
    assert "pad 1 is on net 'GND'" in found["refused"][0]["reasons"][0]
    assert {r["reference"] for r in found["labels"]} == {"P302"}


def test_a_netlist_whose_pin_names_lack_the_number_is_never_guessed(kicad_demo, tmp_path):
    pcb = kicad_demo("complex_hierarchy") / "complex_hierarchy.kicad_pcb"

    def exporter(sch, out):
        from kicad_tools.operations.netlist import Netlist

        netlist = Netlist.load(kicad_cli.export_netlist(sch, out))
        for node in (n for net in netlist.nets for n in net.nodes if n.reference == "P301"):
            node.pin_function = "VBUS"
        return netlist

    found = cpl.propose_connector_pin_labels(pcb, ["P301"], output_dir=tmp_path / "o", netlist_exporter=exporter)
    assert found["status"] == "blocked" and "<name>_<number>" in found["reason"], found


def test_text_boxes_cover_what_kicad_draws(tmp_path):
    """KiCad's own drawn outline of each text lies inside the box this module keeps clear (at 0, 90, 30 degrees, both sides)."""
    printable = "".join(chr(c) for c in range(33, 127))
    words = ["VBUS", "+5V", "GND", "~{RESET}", "I2C_SCL", "mmmmWWW%%&&", "gjpqy", "Größe", *(printable[i:i + 8] for i in range(0, 94, 8))]
    rows = []
    for i, word in enumerate(words):
        for j, (layer, angle) in enumerate((("F.SilkS", 0.0), ("B.SilkS", 0.0), ("F.SilkS", 30.0), ("B.SilkS", 30.0), ("F.SilkS", 90.0))):
            rows.append({"text": word, "layer": layer, "at": [140.0 + i, 80.0, angle], "uuid": _uid(f"box{i}/{j}")})
    pcb = _board(tmp_path, "boxes", [])
    _edit(pcb, lambda root: [root.append(cpl._label_node(r, (0.15, 1.0, 0.15))) for r in rows])
    drawn = oracle._run_pcbnew_script(oracle.kicad_python(), Path(__file__).with_name("_pcbnew_text_outlines.py"), [pcb], tmp_path)
    for row in rows:
        kept = cpl._text_polygon(row["text"], tuple(row["at"]), 1.0, 0.15)
        points = [(x / 1e6, y / 1e6) for x, y in drawn[row["uuid"]]]
        assert points, row
        assert all(kept.buffer(1e-3).covers(Point(p)) for p in points), row


# --- disagreements -----------------------------------------------------------------------------------


def _pad(root, number: str):
    return next(p for p in cpl._kids(_fp(root), "pad") if str(p.values[0]) == number)


def _break_net(root):
    write_layer.set_string(_pad(root, "2").find("net"), 0, "GND")


def _break_missing_pad(root):
    _fp(root).remove(_pad(root, "4"))


def _break_extra_pad(root):
    write_layer.set_string(_pad(root, "4"), 0, "5")


def _break_pin_name(root):
    write_layer.set_string(_pad(root, "3").find("pinfunction"), 0, "D+")


def _break_library(root):
    write_layer.set_string(_fp(root), 0, "T:Other")


def _break_link(root):
    write_layer.set_string(cpl._kids(_fp(root), "path")[0], 0, "/" + _uid("another symbol"))


def _break_duplicate(root):
    root.append(parse_string(_header(at=(156, 84, 0), tag="copy")))


@pytest.mark.parametrize(("change", "reason"), [
    (_break_net, "pad 2 is on net 'GND', the schematic says '/usb/D+'"),
    (_break_missing_pad, "pin 4 has no pad"),
    (_break_extra_pad, "pad '5' is on net 'GND' but the schematic has no such pin"),
    (_break_pin_name, "pad 3 stores the pin name 'D+'"),
    (_break_library, "the board has footprint 'T:Other'"),
    (_break_link, "linked to another symbol"),
    (_break_duplicate, "2 footprints on the board have this reference"),
])
def test_each_disagreement_refuses_the_connector_with_its_reason(tmp_path, change, reason):
    pcb = _board(tmp_path, "b", [_header()])
    assert len(_plan(pcb)["labels"]) == 4
    _edit(pcb, change)
    plan = _plan(pcb)
    assert plan["labels"] == [] and [r["reference"] for r in plan["refused"]] == ["J9"]
    assert any(reason in why for why in plan["refused"][0]["reasons"]), plan["refused"]


def test_a_pin_the_netlist_lists_twice_or_a_part_it_lacks_refuses(tmp_path):
    pcb = _board(tmp_path, "b", [_header()])
    twice = _sch()
    twice["pins"]["J9"]["2"].append(("GND", "Pin_2"))
    assert "lists pin 2 2 times" in _plan(pcb, twice)["refused"][0]["reasons"][0]
    assert "no such part" in _plan(pcb, _sch(ref="J8"))["refused"][0]["reasons"][0]
    assert "no footprint" in _plan(pcb, refs=["X*"])["refused"][0]["reasons"][0]


def test_an_open_pin_agrees_with_a_pad_on_no_net(tmp_path):
    pcb = _board(tmp_path, "b", [_header(nets=["VBUS", ""])])
    plan = _plan(pcb, _sch(["VBUS", "unconnected-(J9-Pin_2-Pad2)"]))
    assert not plan["refused"] and list(_by_pad(plan)) == ["1"]
    named = _sch(["VBUS", "Net-(J9-Pin_2)"])
    assert "pad 2 is on net ''" in _plan(pcb, named)["refused"][0]["reasons"][0]


def test_two_footprints_with_one_symbol_link_are_refused(tmp_path):
    pcb = _board(tmp_path, "b", [_header(), _header("J8", (156, 84, 0))])
    _edit(pcb, lambda root: write_layer.set_string(cpl._kids(_fp(root, "J8"), "path")[0], 0, cpl._link(_fp(root))))
    assert "2 footprints have this symbol link" in _plan(pcb)["refused"][0]["reasons"][0]


def test_missing_evidence_is_no_agreement(tmp_path):
    """Review 1, finding 6."""
    for i, (change, reason) in enumerate((
        (lambda root: _fp(root).remove(_fp(root).find("path")), "no link to a symbol"),
        (lambda root: _pad(root, "2").remove(_pad(root, "2").find("pinfunction")), "pad 2 stores no pin name"),
    )):
        pcb = _board(tmp_path, f"b{i}", [_header()])
        _edit(pcb, change)
        plan = _plan(pcb)
        assert plan["labels"] == [] and reason in plan["refused"][0]["reasons"][0]


def test_a_numbered_pad_without_net_and_pin_is_listed(tmp_path):
    shield = f'(pad "SH" thru_hole circle (at 0 -3) (size 1 1) (drill 0.5) (layers "*.Cu" "*.Mask") (uuid "{_uid("sh")}"))'
    plan = _plan(_board(tmp_path, "b", [_header(extra=shield)]))
    assert len(plan["labels"]) == 4
    assert plan["not_labelled"] == [{"reference": "J9", "pad": "SH", "reason": "the schematic has no pin for this pad, and it is on no net"}]


# --- where a label goes -------------------------------------------------------------------------------


@pytest.mark.parametrize("side", ["front", "back"])
@pytest.mark.parametrize("angle", [0, 90, 180, 270, 45])
def test_labels_sit_next_to_their_own_pad_clear_and_readable_on_the_footprints_side(tmp_path, side, angle):
    pcb = _board(tmp_path, "b", [_header(at=(148, 87, angle), side=side)])
    plan = _plan(pcb)
    assert {n: r["text"] for n, r in _by_pad(plan).items()} == {"1": "VBUS", "2": "D+", "3": "D-", "4": "GND"}, plan["not_labelled"]
    (fp,) = [f for f in raw_geometry.read_footprints(write_layer.load(pcb)) if f.reference == "J9"]
    pads = {p.number: Point(p.at_mm).buffer(0.85) for p in fp.pads}
    placed = []
    for number, row in _by_pad(plan).items():
        assert row["layer"] == ("F.SilkS" if side == "front" else "B.SilkS")
        shape = cpl._text_polygon(row["text"], tuple(row["at"]), 1.0, 0.15)
        distance = {n: shape.distance(p) for n, p in pads.items()}
        assert min(distance, key=distance.get) == number and distance[number] < 3
        assert min(distance.values()) >= 0.15 - 1e-3 and BOARD.contains(shape)
        assert all(shape.distance(other) >= 0.15 for other in placed)
        placed.append(shape)
        seen = row["at"][2] if side == "front" else -row["at"][2]  # a mirrored text, seen from the back, turns the other way
        assert -90 < seen <= 90


def _block(x0: float, y0: float, x1: float, y1: float, layer: str = "F.SilkS", kind: str = "gr_rect", tag: str = "") -> str:
    return (f'({kind} (start {x0} {y0}) (end {x1} {y1}) (stroke (width 0.1) (type solid)) (fill yes) (layer "{layer}")'
            f' (uuid "{_uid(f"block{x0}{y0}{layer}{tag}")}"))')


_VIA = '(via (at 150.6 {y}) (size 0.8) (drill 0.4) (layers "F.Cu" "B.Cu") (net "GND") (uuid "{u}"))'


@pytest.mark.parametrize("obstacle", [
    _block(149.9, 77, 160, 97),
    _block(149.9, 77, 160, 97, "F.Mask"),
    _block(149.9, 77, 160, 97, "Edge.Cuts").replace("(fill yes)", "(fill no)").replace("77)", "78)"),
    "".join(["(footprint \"T:M\" (layer \"F.Cu\") (uuid \"", _uid("M1"), "\") (at 155 87 0) ",
             _block(-5, -9, 5, 9, "F.CrtYd", "fp_rect", "m"), ")"]),
    *[[_VIA.format(y=84 + i * 2.54, u=_uid(f"v{i}")) for i in range(4)]],
], ids=["silk", "mask", "edge", "courtyard", "vias"])
def test_an_obstacle_on_the_right_is_kept_clear(tmp_path, obstacle):
    """Without it all four labels stand right of the header at the smallest gap; with it none may touch it."""
    free = _by_pad(_plan(_board(tmp_path, "f", [_header()])))
    assert {row["at"][0] > 148 for row in free.values()} == {True}
    pcb = _board(tmp_path, "b", [_header(), *([obstacle] if isinstance(obstacle, str) else obstacle)])
    rows = _by_pad(_plan(pcb))
    assert len(rows) == 4
    blocked = box(149.9, 77, 160, 97) if isinstance(obstacle, str) else Point(150.6, 84).buffer(0.4)
    for row in rows.values():
        shape = cpl._text_polygon(row["text"], tuple(row["at"]), 1.0, 0.15)
        assert shape.distance(blocked) >= 0.1
        assert row["at"] != free[row["pad"]]["at"]


def test_an_opposite_side_item_is_no_obstacle(tmp_path):
    pcb = _board(tmp_path, "b", [_header(), _block(149.9, 77, 160, 97, "B.SilkS")])
    assert _plan(pcb)["labels"] == _plan(_board(tmp_path, "f", [_header()]))["labels"]


def test_a_hidden_text_is_no_obstacle(tmp_path):
    hidden = (f'(gr_text "HIDDENHIDDEN" (at 153 88) (layer "F.SilkS") (uuid "{_uid("h")}")'
              ' (effects (font (size 5 5) (thickness 0.15)) (hide yes)))')
    free = _plan(_board(tmp_path, "f", [_header()]))["labels"]
    assert _plan(_board(tmp_path, "b", [_header(), hidden]))["labels"] == free
    shown = _plan(_board(tmp_path, "s", [_header(), hidden.replace(" (hide yes)", "")]))
    assert shown["labels"] != free


def test_a_visible_text_that_reads_hide_is_an_obstacle(tmp_path):
    text = f'(gr_text "hide" (at 153 88) (layer "F.SilkS") (uuid "{_uid("h")}") (effects (font (size 5 5) (thickness 0.15))))'
    assert _plan(_board(tmp_path, "b", [_header(), text]))["labels"] != _plan(_board(tmp_path, "f", [_header()]))["labels"]


def test_labels_at_a_fine_pitch_do_not_touch_each_other(tmp_path):
    """At 1.3 mm two neighbouring labels do not fit side by side, so they alternate or are listed."""
    plan = _plan(_board(tmp_path, "b", [_header(pitch=1.3).replace("(size 1.7 1.7) (drill 1)", "(size 0.9 0.9) (drill 0.5)")]))
    shapes = [cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15) for r in plan["labels"]]
    assert len(shapes) >= 3
    assert all(a.distance(b) >= 0.15 for i, a in enumerate(shapes) for b in shapes[:i])


def test_a_placed_label_takes_its_space(tmp_path):
    root = write_layer.load(_board(tmp_path, "b", [_header()]))
    space = cpl._Space(cpl._side_view(root, "front", set()), BOARD, 0.15)
    label = cpl._text_polygon("VBUS", (152.5, 84.0, 0.0), 1.0, 0.15)
    assert space.fits(label, (0, "1")) and not space.fits(label, (0, "1"), [label])
    space.labels["u"] = label
    assert not space.fits(label, (0, "1")) and space.fits(label, (0, "1"), uuid="u")


def test_a_pin_without_room_is_listed_and_the_others_are_labelled(tmp_path):
    pcb = _board(tmp_path, "b", [_header(), _block(138, 86.2, 146.5, 86.9), _block(149.6, 86.2, 160, 86.9)])
    plan = _plan(pcb)
    assert sorted(_by_pad(plan)) == ["1", "3", "4"]
    assert plan["not_labelled"] == [{"reference": "J9", "pad": "2", "reason": "no room for 'D+' next to the pad on F.SilkS"}]


def test_a_place_nearer_to_a_foreign_pad_is_no_place(tmp_path):
    """A free spot beyond another part's pad would read as that pad's label."""
    other = ('(footprint "T:X" (layer "F.Cu") (uuid "{u}") (at 0 0 0) {pads})')
    pads = "".join(f'(pad "{x}{i}" smd rect (at {x} {84 + i * 2.54}) (size 0.3 2.2) (layers "F.Cu" "F.Mask") (uuid "{_uid(f"x{x}{i}")}"))'
                   for x in (145.5, 150.5) for i in range(4))
    plan = _plan(_board(tmp_path, "b", [_header(), other.format(u=_uid("X1"), pads=pads)]))
    fp_pads = [Point(148, 84 + i * 2.54).buffer(0.85) for i in range(4)]
    for row in plan["labels"]:
        shape = cpl._text_polygon(row["text"], tuple(row["at"]), 1.0, 0.15)
        strange = min(shape.distance(box(x - 0.15, 84 + i * 2.54 - 1.1, x + 0.15, 84 + i * 2.54 + 1.1)) for x in (145.5, 150.5) for i in range(4))
        assert shape.distance(fp_pads[int(row["pad"]) - 1]) < strange
    assert {"2", "3"} <= {r["pad"] for r in plan["not_labelled"]}


@pytest.mark.parametrize("item", [
    '(gr_text "${TITLE}" (at 158 95) (layer "F.SilkS") (uuid "%s") (effects (font (size 1 1) (thickness 0.15))))',
    '(gr_text_box "${CURRENT_DATE}" (start 156 94) (end 160 96) (margins 0 0 0 0) (layer "F.SilkS") (uuid "%s")'
    ' (effects (font (size 1 1) (thickness 0.15))) (border no) (stroke (width 0.1) (type solid)))',
    '(gr_text "K" (at 158 95) (layer "F.SilkS" knockout) (uuid "%s") (effects (font (size 1 1) (thickness 0.15))))',
    '(gr_text "K" (at 158 95) (layer "F.SilkS") (uuid "%s") (effects (font (face "Arial") (size 1 1) (thickness 0.15))))',
    '(zone (net 0) (net_name "") (layer "F.Mask") (uuid "%s") (hatch edge 0.5) (connect_pads (clearance 0)) (min_thickness 0.25)'
    ' (fill (thermal_gap 0.5) (thermal_bridge_width 0.5)) (polygon (pts (xy 157 94) (xy 159 94) (xy 159 96))))',
], ids=["variable", "text box", "knockout", "truetype", "mask zone"])
def test_an_item_that_cannot_be_measured_blocks_its_side_by_name(tmp_path, item):
    pcb = _board(tmp_path, "b", [_header(), item % _uid("odd")])
    # without the board's path KiCad plots nothing; the tools give it, and then only the text box and the zone have no measure
    plan = _plan(pcb, path=pcb if "gr_text " not in item else None)
    assert plan["labels"] == [] and len(plan["not_labelled"]) == 4
    assert "not fully measured" in plan["not_labelled"][0]["reason"] and _uid("odd") in plan["not_labelled"][0]["reason"]


def _truetype(cached: str, angle: float, dx: float = 0.0) -> str:
    pts = " ".join(f"(xy {x + dx} {y})" for x, y in ((150, 83), (158, 83), (158, 93), (150, 93)))
    return (f'(gr_text "LOGO" (at 154 88 0) (layer "F.SilkS") (uuid "{_uid("tt")}") (effects (font (face "Arial") (size 3 3) (thickness 0.3)))'
            f' (render_cache "{cached}" {angle} (polygon (pts {pts}))))')


def test_a_truetype_text_counts_by_kicads_stored_outline_unless_that_is_stale(tmp_path):
    rows = _by_pad(_plan(_board(tmp_path, "b", [_header(), _truetype("LOGO", 0)])))
    assert len(rows) == 4 and all(r["at"][0] < 148 for r in rows.values())
    for i, stale in enumerate((_truetype("OLD", 0), _truetype("LOGO", 90), _truetype("LOGO", 0, dx=-40))):
        plan = _plan(_board(tmp_path, f"s{i}", [_header(), stale]))
        assert plan["labels"] == [] and "TrueType" in plan["not_labelled"][0]["reason"]


def test_a_pad_only_on_the_other_side_gets_no_label(tmp_path):
    pcb = _board(tmp_path, "b", [_header()])
    _edit(pcb, lambda root: _to_back(_pad(root, "1")))
    plan = _plan(pcb)
    assert plan["not_labelled"][0] == {"reference": "J9", "pad": "1", "reason": "the pad is not on the footprint's own side"}


def _to_back(pad) -> None:
    write_layer.set_symbol(pad, 1, "smd")
    pad.remove(pad.find("drill"))
    layers = pad.find("layers")
    write_layer.set_string(layers, 0, "B.Cu")
    write_layer.set_string(layers, 1, "B.Mask")


# --- text size -----------------------------------------------------------------------------------------


def test_text_is_never_below_the_silkscreen_minimums(tmp_path, given):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    plain = _propose(pcb)
    assert (plain["text_height_mm"], plain["text_thickness_mm"], plain["clearance_mm"]) == (1.0, 0.15, 0.15)
    for kw in ({"text_height_mm": 0.8}, {"text_thickness_mm": 0.1}):
        assert "below the silkscreen minimums" in _propose(pcb, **kw)["reason"]
    assert "a quarter" in _propose(pcb, text_height_mm=1.0, text_thickness_mm=0.3)["reason"]
    assert "positive number" in _propose(pcb, clearance_mm=0)["reason"]
    rules = {"min_text_height": 1.2, "min_text_thickness": 0.2, "min_silk_clearance": 0.25}
    sound = {"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}, "meta": {"version": 3}}
    write_layer.save_project({"board": {"design_settings": {"rules": rules}}, **sound}, pcb.with_suffix(".kicad_pro"))
    raised = _propose(pcb)
    assert (raised["text_height_mm"], raised["text_thickness_mm"], raised["clearance_mm"]) == (1.2, 0.2, 0.25)
    assert "below the silkscreen minimums" in _propose(pcb, text_height_mm=1.0)["reason"]
    write_layer.save_project(sound, pcb.with_suffix(".kicad_pro"))
    assert _propose(pcb)["text_height_mm"] == 1.0  # no rules in it: KiCad's defaults are below the tool's minimums
    faults.rewrite_bytes(pcb.with_suffix(".kicad_pro"), lambda data: data[:len(data) // 2])
    assert "minimums cannot be read" in _propose(pcb)["reason"]


# --- its own labels only --------------------------------------------------------------------------------


FOREIGN = f'(gr_text "VBUS" (at 140 95) (layer "F.SilkS") (uuid "{_uid("foreign")}") (effects (font (size 1 1) (thickness 0.15))))'


@pytest.mark.parametrize("side", ["front", "back"])
def test_write_then_rename_then_drop_touches_only_its_own_labels(tmp_path, given, side):
    pcb = _board(tmp_path, "b", [_header(side=side), FOREIGN])
    given(_sch())
    done, one = _apply(pcb)
    own = {raw_geometry.direct_uuid(t): t for t in _texts(one)}
    foreign = own.pop(_uid("foreign"))
    assert {str(t.values[0]) for t in own.values()} == {"VBUS", "D+", "D-", "GND"}
    assert all((t.find("effects").find("justify") is not None) == (side == "back") for t in own.values())
    assert done["drc_new_findings"] == 0

    names = ["Pin_1", "Pin_2", "Pin_3", "Pin_4"]
    renamed = ["VBUS", "/usb/D+", "/usb/D-", "GND"]
    given(_sch(renamed, [names[0], "DATA+", names[2], names[3]]), one.parent)
    _edit(one, lambda root: write_layer.set_string(_pad(root, "2").find("pinfunction"), 0, "DATA+"))
    done, two = _apply(one, "two")
    assert {r["pad"]: r["action"] for r in done["labels"]} == {"1": "kept", "2": "updated", "3": "kept", "4": "kept"}
    assert next(r for r in done["labels"] if r["pad"] == "2")["before"]["text"] == "D+"
    after = {raw_geometry.direct_uuid(t): t for t in _texts(two)}
    assert set(after) == {*own, _uid("foreign")}

    given(_sch(renamed, ["Pin_1", "DATA+", "MountPin", "Pin_4"]), two.parent)
    _edit(two, lambda root: write_layer.set_string(_pad(root, "3").find("pinfunction"), 0, "MountPin"))
    done, three = _apply(two, "three")
    assert [r["text"] for r in done["removed"]] == ["D-"]
    last = {raw_geometry.direct_uuid(t): write_layer.serialise(t, compact=True) for t in _texts(three)}
    assert len(last) == 4 and last[_uid("foreign")] == write_layer.serialise(foreign, compact=True)


def _written(tmp_path, change=None) -> Path:
    """A board that holds the four planned labels, ``change``d; the confirm that writes them has its own tests."""
    pcb = _board(tmp_path, "b", [_header()])
    root = write_layer.load(pcb)
    cpl._apply(root, cpl._plan(root, _sch(), ["J9"], 0.15, 1.0, 0.15), (0.15, 1.0, 0.15))
    if change:
        change(root)
    write_layer.save(root, pcb)
    return pcb


def _own(root, text: str):
    return next(n for n in cpl._owned(root).values() if str(n.values[0]) == text)


def _move(pcb: Path, text: str, x: float, y: float) -> None:
    def change(root):
        at = _own(root, text).find("at")
        write_layer.set_number(at, 0, x)
        write_layer.set_number(at, 1, y)

    _edit(pcb, change)


def test_a_label_moved_by_hand_stays_unless_it_reads_as_another_pads(tmp_path):
    pcb = _written(tmp_path)
    row = _by_pad(_plan(pcb))["1"]
    _move(pcb, "VBUS", row["at"][0] + 1, row["at"][1])
    kept = _by_pad(_plan(pcb))["1"]
    assert kept["action"] == "kept" and kept["at"][0] == row["at"][0] + 1
    _move(pcb, "VBUS", 156, 84 + 2.54)
    assert _by_pad(_plan(pcb))["1"]["action"] == "updated"
    _move(pcb, "VBUS", 158.4, 79)  # free and nearest to its own pad, but more than 8 mm away
    assert _by_pad(_plan(pcb))["1"]["action"] == "updated"


def test_a_label_moved_by_hand_keeps_its_place_when_only_its_text_changes(tmp_path):
    pcb = _written(tmp_path)
    at = _by_pad(_plan(pcb))["1"]["at"]
    _move(pcb, "VBUS", at[0] + 1, at[1])
    row = _by_pad(_plan(pcb, _sch(names=["VIN", "Pin_2", "Pin_3", "Pin_4"])))
    assert not row
    _edit(pcb, lambda root: write_layer.set_string(_pad(root, "1").find("pinfunction"), 0, "VIN"))
    row = _by_pad(_plan(pcb, _sch(names=["VIN", "Pin_2", "Pin_3", "Pin_4"])))["1"]
    assert (row["action"], row["text"], row["at"]) == ("updated", "VIN", [at[0] + 1, *at[1:]])


def test_a_label_turned_upside_down_is_turned_back(tmp_path):
    pcb = _written(tmp_path, lambda root: write_layer.set_number(_own(root, "VBUS").find("at"), 2, 180))
    row = _by_pad(_plan(pcb))["1"]
    assert row["action"] == "updated" and row["at"][2] == 0


@pytest.mark.parametrize("change", [
    lambda n: write_layer.set_number(n.find("effects").find("font").find("size"), 0, 0.5),
    lambda n: write_layer.set_number(n.find("effects").find("font").find("thickness"), 0, 0.05),
    lambda n: write_layer.set_string(n.find("layer"), 0, "F.Fab"),
    lambda n: n.find("effects").append(parse_string("(justify mirror)")),
    lambda n: n.find("effects").append(parse_string("(hide yes)")),
    lambda n: write_layer.set_string(n, 0, "GND"),
], ids=["size", "stroke", "layer", "mirror", "hidden", "text"])
def test_an_own_label_that_is_no_longer_right_is_rewritten(tmp_path, change):
    pcb = _written(tmp_path, lambda root: change(_own(root, "VBUS")))
    assert _by_pad(_plan(pcb))["1"]["action"] == "updated"


def test_a_locked_label_is_left_alone_and_named_when_it_is_wrong(tmp_path):
    pcb = _written(tmp_path, lambda root: _own(root, "VBUS").append(parse_string("(locked yes)")))
    plan = _plan(pcb)
    assert _by_pad(plan)["1"]["action"] == "kept" and plan["not_labelled"] == []
    _edit(pcb, lambda root: write_layer.set_string(_own(root, "VBUS"), 0, "OLD"))
    assert "it says 'OLD', the schematic 'VBUS'" in _plan(pcb)["not_labelled"][0]["reason"]


def test_a_label_that_no_longer_applies_but_is_grouped_is_listed_not_removed(tmp_path):
    def group(root):
        root.append(parse_string(f'(group "g" (uuid "{_uid("g")}") (members "{raw_geometry.direct_uuid(_own(root, "D-"))}" "{_uid("J9")}"))'))

    pcb = _written(tmp_path, group)
    plan = _plan(pcb, _sch(names=["Pin_1", "Pin_2", "Pin_3", "Pin_4"]))
    assert not cpl._changes(plan)
    sch = _sch()
    sch["pins"]["J9"]["3"] = [("/usb/D-", "MountPin")]
    _edit(pcb, lambda root: write_layer.set_string(_pad(root, "3").find("pinfunction"), 0, "MountPin"))
    plan = _plan(pcb, sch)
    assert plan["removed"] == [] and any("in a group" in r["reason"] for r in plan["not_labelled"])
    # review 1, finding 5: what stays is an obstacle. Pad 2's label is gone and pad 3's stands in the way of a new one

    def drop_and_shift(root):
        root.remove(_own(root, "D+"))
        at = _own(root, "D-").find("at")
        write_layer.set_number(at, 1, 86.54)

    _edit(pcb, drop_and_shift)
    stays = cpl._own_polygon(_own(write_layer.load(pcb), "D-"))
    row = _by_pad(_plan(pcb, sch))["2"]
    assert cpl._text_polygon("D+", tuple(row["at"]), 1.0, 0.15).distance(stays) >= 0.15


def test_a_refused_connector_keeps_its_labels_and_says_they_are_unchecked(tmp_path, given):
    given(_sch())
    pcb = _written(tmp_path, _break_net)
    found = _propose(pcb, name="next")
    assert found["status"] == "refused" and found["revision_token"] is None
    assert found["refused"][0]["existing_labels_not_checked"] == 4 and found["removed"] == []


def test_labels_of_another_connector_are_obstacles(tmp_path):
    pcb = _board(tmp_path, "b", [_header(), _header("J8", (155.5, 84, 0), nets=["LONGNAME1", "LONGNAME2", "LONGNAME3", "LONGNAME4"])])
    sch = _sch()
    other = _sch(["LONGNAME1", "LONGNAME2", "LONGNAME3", "LONGNAME4"], ref="J8")
    both = {k: {**sch[k], **other[k]} for k in sch}
    plan = _plan(pcb, both, ["J8", "J9"])
    shapes = [cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15) for r in plan["labels"]]
    assert {r["reference"] for r in plan["labels"]} == {"J8", "J9"}
    assert all(a.distance(b) >= 0.15 for i, a in enumerate(shapes) for b in shapes[:i])


# --- the confirm -----------------------------------------------------------------------------------------


def _fails(pcb: Path, reason: str, **kw) -> dict:
    before = pcb.read_bytes()
    proposed = _propose(pcb)
    done = cpl.confirm_connector_pin_labels(pcb, proposed["revision_token"], **kw)
    assert done["ok"] is False and done["code"] == "write_not_verified" and reason in done["reason"], done
    assert not _out(pcb).exists() and pcb.read_bytes() == before
    return done


def test_the_self_check_fires_on_a_label_written_elsewhere(tmp_path, given, monkeypatch):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    real = cpl._label_node
    monkeypatch.setattr(cpl, "_label_node", lambda row, style: real({**row, "at": [row["at"][0] + 1, *row["at"][1:]]}, style))
    _fails(pcb, "not as planned")


def test_the_self_check_fires_on_a_lost_label(tmp_path, given, monkeypatch):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    real = cpl._apply
    monkeypatch.setattr(cpl, "_apply", lambda root, plan, style: real(root, {**plan, "labels": plan["labels"][1:]}, style))
    _fails(pcb, "not as planned")


def test_the_self_check_fires_when_another_node_changes(tmp_path, given, monkeypatch):
    pcb = _board(tmp_path, "b", [_header(), FOREIGN])
    given(_sch())
    real = write_layer.save

    def corrupt(root, path):
        text = next(n for n in cpl._kids(root, "gr_text") if raw_geometry.direct_uuid(n) == _uid("foreign"))
        write_layer.set_string(text, 0, "5V")
        return real(root, path)

    monkeypatch.setattr(cpl.write_layer, "save", corrupt)
    _fails(pcb, "something other than the pin labels changed")


def test_the_self_check_fires_when_a_written_label_is_not_free(tmp_path, given, monkeypatch):
    """The confirm plans again on the reloaded board: a plan that ignored an obstacle would change there."""
    pcb = _board(tmp_path, "b", [_header(), _block(149.9, 77, 160, 97)])
    given(_sch())
    real, calls = cpl._Space.fits, []

    def blind(self, label, key, extra=(), uuid="", olds=True):
        return real(self, label, key, extra, uuid, olds) if calls else self.board.contains(label)

    real_save = write_layer.save
    monkeypatch.setattr(cpl._Space, "fits", blind)
    monkeypatch.setattr(cpl.write_layer, "save", lambda root, path: (calls.append(1), real_save(root, path)))
    _fails(pcb, "not free or not right")


def test_one_new_drc_finding_of_any_severity_refuses_the_write(tmp_path, given):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    one, two, three = sorted(drc_compare._uuids(write_layer.load(pcb))[0])[:3]

    def item(uid: str) -> dict:
        return {"uuid": uid, "description": f"item {uid}", "pos": {"x": 1, "y": 2}}

    old = {"type": "shorting_items", "severity": "warning", "description": "nets A and B", "items": [item(one), item(two)]}
    turned = {**old, "description": "nets B and A", "items": old["items"][::-1]}
    other = {**old, "items": [item(one), item(three)]}
    for after in ([old, other], [old, old], [{**old, "severity": "error"}], [old, {**old, "items": [item("made up by KiCad")]}]):
        reports = [{"violations": [old], "unconnected_items": []}, {"violations": after, "unconnected_items": []}]
        done = _fails(pcb, "1 finding(s) that the source board does not have", drc=lambda path, reports=reports: reports.pop(0))
        assert done["mismatches"]["count"] == 1
    for unreadable in ({"type": "odd"}, {**old, "items": [{}]}):
        both = {"violations": [unreadable], "unconnected_items": []}
        _fails(pcb, "cannot be compared", drc=lambda path, both=both: both)
    # an unconnected item counts too, and the same finding told the other way round is not new
    reports = [{"violations": [old], "unconnected_items": []}, {"violations": [turned], "unconnected_items": [old]}]
    _fails(pcb, "1 finding(s)", drc=lambda path: reports.pop(0))
    cut = {"violations": [{**old, "items": [item(f"n{i}")]} for i in range(199)], "unconnected_items": []}
    done = cpl.confirm_connector_pin_labels(pcb, _propose(pcb)["revision_token"], drc=lambda path: cut)
    assert done["status"] == "incomplete" and "shorting_items at 199" in done["reason"], done  # a new warning counts, so a cut warning list does
    same = [{"violations": [old], "unconnected_items": []}, {"violations": [turned], "unconnected_items": []}]
    assert cpl.confirm_connector_pin_labels(pcb, _propose(pcb)["revision_token"], drc=lambda path: same.pop(0))["status"] == "applied"


def test_a_changed_board_or_schematic_refuses_the_token(tmp_path, given):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    token = _propose(pcb)["revision_token"]
    faults.drift(pcb.parent / "root.kicad_sch")
    assert "changed since the proposal" in cpl.confirm_connector_pin_labels(pcb, token)["reason"]
    token = _propose(pcb)["revision_token"]
    faults.drift(pcb)
    assert "changed since the proposal" in cpl.confirm_connector_pin_labels(pcb, token)["reason"]


def test_a_schematic_outside_the_project_folder_is_in_the_token_too(tmp_path, given):
    folder = tmp_path / "p"
    folder.mkdir()
    pcb = _board(folder, "b", [_header()])
    given(_sch())
    token = cpl.propose_connector_pin_labels(pcb, ["J9"], tmp_path / "root.kicad_sch", _out(pcb))["revision_token"]
    faults.drift(tmp_path / "root.kicad_sch")
    assert "changed since the proposal" in cpl.confirm_connector_pin_labels(pcb, token)["reason"]


def test_another_plan_at_the_confirm_is_stale_and_writes_nothing(tmp_path, given):
    """A sub-sheet outside the project folder is in no hash: the confirm reads the netlist again and compares."""
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    token = _propose(pcb)["revision_token"]
    given(_sch(names=["VCC", "Pin_2", "Pin_3", "Pin_4"]))
    done = cpl.confirm_connector_pin_labels(pcb, token)
    assert done["status"] == "error" and done["stale"] and not _out(pcb).exists()
    assert "no longer holds the proposal" in cpl.confirm_connector_pin_labels(pcb, token)["reason"]  # issue 723: the cause


@pytest.mark.parametrize("refs", [[], "J9", [1], [""]])
def test_bad_refs_are_an_error(tmp_path, refs):
    pcb = _board(tmp_path, "b", [_header()])
    assert cpl.propose_connector_pin_labels(pcb, refs)["status"] == "error"


def test_the_tools_answer_through_the_server(tmp_path, given):
    import asyncio

    from mcp.server.mcpserver import MCPServer

    from boardproof.toolsets import placement

    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    server = MCPServer("t")
    placement.build(server)

    def call(name, args):
        return json.loads(asyncio.run(server.call_tool(name, args)).content[0].text)

    found = call("propose_connector_pin_labels", {"pcb_path": str(pcb), "refs": ["J*"], "schematic_path": str(pcb.parent / "root.kicad_sch"),
                                                  "output_dir": str(_out(pcb))})
    assert found["status"] == "proposed" and found["summary"]["new"] == 4, found
    done = call("confirm_connector_pin_labels", {"pcb_path": str(pcb), "revision_token": found["revision_token"]})
    assert done["status"] == "applied" and Path(done["output_pcb"]).is_file(), done


def test_the_reason_names_one_unmeasured_item_and_counts_the_rest(tmp_path):
    odd = '(gr_text "${DRC_ERROR x}" (at 158 95) (layer "F.SilkS") (uuid "%s") (effects (font (size 1 1) (thickness 0.15))))'
    pcb = _board(tmp_path, "b", [_header(), *(odd % _uid(f"odd{i}") for i in range(4))])
    plan = _plan(pcb, path=pcb)
    assert plan["not_labelled"][0]["reason"].endswith("; and 3 more)")


def test_a_board_edge_that_does_not_close_blocks_the_call(tmp_path, given):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())

    def open_edge(root):
        root.remove(next(c for c in root.children if not c.is_atom and c.name.startswith("gr_") and raw_geometry._on_edge_cuts(c)))
        root.append(parse_string(f'(gr_line (start 137 78) (end 160 78) (stroke (width 0.1) (type solid)) (layer "Edge.Cuts") (uuid "{_uid("e")}"))'))

    _edit(pcb, open_edge)
    found = _propose(pcb)
    assert found["status"] == "blocked" and "board edge is not understood" in found["reason"]


# --- review 1 --------------------------------------------------------------------------------------------


def _gap_to_openings(plan: dict, centres: list[tuple], half: float) -> float:
    return min(cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15).distance(box(x - half, y - half, x + half, y + half))
               for r in plan["labels"] for x, y in centres)


PINS = [(148, 84 + i * 2.54) for i in range(4)]


def _bare(margin: str = "") -> str:
    """The header without its courtyard, so only the pads and their openings keep a label away."""
    start = _header().index("(fp_rect")
    end = _header().index("(pad ")
    text = _header()[:start] + _header()[end:]
    return text.replace('(layers "*.Cu" "*.Mask")', f'(layers "*.Cu" "*.Mask") {margin}') if margin else text


def test_a_label_keeps_clear_of_mask_openings_not_only_of_copper(tmp_path):
    """Finding 1: KiCad's DRC says nothing about silk in an opening that is larger than its pad."""
    plan = _plan(_board(tmp_path, "pad", [_bare("(solder_mask_margin 0.4)")]))
    assert plan["labels"] and _gap_to_openings(plan, PINS, 0.85 + 0.4) >= 0.15

    footprint = _bare().replace("(property", "(solder_mask_margin 0.4) (property", 1)
    plan = _plan(_board(tmp_path, "fp", [footprint]))
    assert plan["labels"] and _gap_to_openings(plan, PINS, 0.85 + 0.4) >= 0.15

    pcb = _board(tmp_path, "setup", [_bare(), *(_VIA.format(y=y, u=_uid(f"mv{y}")) for _, y in PINS)])

    def widen(root):
        setup = root.find("setup")
        for old in cpl._kids(setup, "pad_to_mask_clearance"):
            setup.remove(old)
        setup.append(parse_string("(pad_to_mask_clearance 0.4)"))

    _edit(pcb, widen)
    plan = _plan(pcb)
    assert plan["labels"] and _gap_to_openings(plan, PINS, 0.85 + 0.4) >= 0.15
    vias = [Point(150.6, y).buffer(0.4 + 0.4) for _, y in PINS]
    items = cpl._side_view(write_layer.load(pcb), "front", set())["items"]
    assert all(any(g.buffer(1e-3).contains(v) for g in items) for v in vias)
    assert all(cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15).distance(v) >= 0.15 for r in plan["labels"] for v in vias)


def test_a_custom_rule_for_the_mask_openings_blocks_the_call(tmp_path, given):
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    pcb.with_suffix(".kicad_dru").write_text("(version 1)\n(rule m (constraint solder_mask_expansion (opt 0.5mm)))\n", encoding="utf-8")
    found = _propose(pcb)
    assert found["status"] == "incomplete" and "solder_mask_expansion" in found["reason"]


KNOCKOUT = ('(gr_text "K" (at 158 95) (layer "F.SilkS" knockout) (uuid "%s") (effects (font (size 1 1) (thickness 0.15))))' % _uid("ko"))


def test_labels_stay_when_something_else_on_their_side_cannot_be_measured(tmp_path):
    """Finding 2."""
    pcb = _written(tmp_path, lambda root: root.append(parse_string(KNOCKOUT)))
    plan = _plan(pcb)
    assert plan["removed"] == [] and plan["labels"] == [] and not cpl._changes(plan)
    assert len(plan["not_labelled"]) == 4 and all("its label stays, unchecked" in r["reason"] for r in plan["not_labelled"])
    _edit(pcb, lambda root: write_layer.set_string(_own(root, "VBUS"), 0, "OLD"))
    assert "it says 'OLD', the schematic 'VBUS'" in _plan(pcb)["not_labelled"][0]["reason"]


def test_a_footprint_placed_again_finds_its_labels(tmp_path):
    """Finding 3: a new footprint uuid, the same symbol."""
    pcb = _written(tmp_path, lambda root: write_layer.set_string(cpl._kids(_fp(root), "uuid")[0], 0, _uid("placed again")))
    assert [r["action"] for r in _plan(pcb)["labels"]] == ["kept"] * 4


def test_labels_whose_connector_is_gone_are_removed_or_named(tmp_path):
    """Finding 3: the symbol was drawn anew, so no footprint has the old link."""
    pcb = _written(tmp_path)
    other = _uid("J9/drawn anew")
    _edit(pcb, lambda root: write_layer.set_string(cpl._kids(_fp(root), "path")[0], 0, "/" + other))
    sch = _sch()
    sch["components"]["J9"]["paths"] = {"/" + other}
    plan = _plan(pcb, sch)
    assert [r["action"] for r in plan["labels"]] == ["new"] * 4
    assert sorted(r["text"] for r in plan["removed"]) == ["D+", "D-", "GND", "VBUS"]
    refused = _plan(pcb, sch, ["J9", "X1"])
    assert refused["removed"] == [] and sum("may belong to a connector" in r["reason"] for r in refused["not_labelled"]) == 4
    # another connector of the schematic without a link may be the owner as well
    _edit(pcb, lambda root: root.append(parse_string(_header("J8", (156, 84, 0)).replace(f'(path "/{_uid("J8/symbol")}")', ""))))
    sch["components"]["J8"] = {"footprint": "T:H4", "paths": set()}
    assert _plan(pcb, sch)["removed"] == []
    _edit(pcb, lambda root: (root.remove(_fp(root, "J8")), _own(root, "D+").append(parse_string("(locked yes)"))))
    del sch["components"]["J8"]
    plan = _plan(pcb, sch)
    assert "D+" not in {r["text"] for r in plan["removed"]} and "it is locked" in plan["not_labelled"][-1]["reason"]


def test_existing_labels_are_settled_before_another_connector_gets_new_ones(tmp_path):
    """Finding 4: J8 comes first in the run and would like the space J9's labels already use."""
    names = ["LNG1", "LNG2", "LNG3", "LNG4"]
    pcb = _written(tmp_path, lambda root: root.append(parse_string(_header("J8", (157, 84, 0), nets=names))))
    before = {n: r["at"] for n, r in _by_pad(_plan(pcb)).items()}
    assert all(at[0] > 148 for at in before.values())
    both = {k: {**_sch()[k], **_sch(names, ref="J8")[k]} for k in _sch()}
    plan = _plan(pcb, both, ["J*"])
    shapes = [cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15) for r in plan["labels"]]
    assert all(a.distance(b) >= 0.15 for i, a in enumerate(shapes) for b in shapes[:i])
    rows = [r for r in plan["labels"] if r["reference"] == "J9"]
    assert {r["pad"]: r["at"] for r in rows} == before and {r["action"] for r in rows} == {"kept"}


@pytest.mark.parametrize("old_form", [False, True])
def test_a_locked_label_at_another_pad_is_named_and_is_an_obstacle(tmp_path, old_form):
    """Findings 7 and 8: VBUS stands locked where pad 2's label belongs."""
    assert not cpl._locked(parse_string('(gr_text "locked" (locked no))'))

    def change(root):
        label = _own(root, "VBUS")
        write_layer.set_number(label.find("at"), 1, 86.54)
        root.remove(_own(root, "D+"))
        if old_form:
            label.children.insert(0, write_layer.symbol("locked"))
        else:
            label.append(parse_string("(locked yes)"))
        return label

    pcb = _board(tmp_path, "b", [_header()])
    root = write_layer.load(pcb)
    cpl._apply(root, _plan(pcb), (0.15, 1.0, 0.15))
    label = change(root)
    plan = cpl._plan(root, _sch(), ["J9"], 0.15, 1.0, 0.15)
    assert plan["not_labelled"] == [
        {"reference": "J9", "pad": "1", "reason": "its label is locked and stays as it is, but its place, size, layer or style is not right"}]
    row = _by_pad(plan)["2"]
    assert cpl._text_polygon("D+", tuple(row["at"]), 1.0, 0.15).distance(cpl._own_polygon(label)) >= 0.15


# finding 8: guards that had no red test


def test_a_label_keeps_its_clearance_from_the_board_edge(tmp_path):
    """The header moves towards the edge: whatever is placed beside it keeps the clearance, down to the last place that does."""
    nets, gaps = ["AB"], []
    for i in range(28):
        x = 155.5 + i * 0.05
        walls = [_block(150, 77.6, 160.9, 82.1), _block(150, 85.9, 160.9, 97.4, tag="low"), _block(150, 82.2, x - 1.9, 85.8)]
        root = write_layer.load(FIXTURE)
        for node in [c for c in root.children if not c.is_atom and c.name in ("footprint", "segment", "via", "zone")]:
            root.remove(node)
        for item in [_header(at=(x, 84, 0), nets=nets), *walls]:
            root.append(parse_string(item))
        gaps += [161 - cpl._text_polygon("AB", tuple(r["at"]), 1.0, 0.15).bounds[2] for r in cpl._plan(root, _sch(nets), ["J9"], 0.15, 1.0, 0.15)["labels"] if r["at"][0] > x]
    assert gaps and 0.15 <= min(gaps) < 0.21


def _foreign_pad(body: str) -> str:
    return f'(footprint "T:X" (layer "F.Cu") (uuid "{_uid("X1")}") (at 151 87.8 0) (pad "" smd {body} (uuid "{_uid("x")}")))'


@pytest.mark.parametrize(("body", "area"), [
    ('rect (at 0 0) (size 0.4 9) (layers "F.Mask")', (150.8, 83.3, 151.2, 92.3)),
    ('rect (at 0 0) (size 0.4 9) (drill (offset 1.2 0)) (layers "F.Cu" "F.Mask")', (152.0, 83.3, 152.4, 92.3)),
    ('custom (at 0 0) (size 0.2 0.2) (layers "F.Cu" "F.Mask") (options (clearance outline) (anchor rect)) (primitives'
     ' (gr_poly (pts (xy 1 -4.5) (xy 1.4 -4.5) (xy 1.4 4.5) (xy 1 4.5)) (width 0) (fill yes)))', (152.0, 83.3, 152.4, 92.3)),
], ids=["mask only", "offset", "custom"])
def test_the_whole_shape_of_a_foreign_pad_is_kept_clear(tmp_path, body, area):
    pcb = _board(tmp_path, "b", [_header(), _foreign_pad(body)])
    view = cpl._side_view(write_layer.load(pcb), "front", set())
    assert any(g.buffer(1e-6).contains(box(*area)) for _, g in view["pads"]) and any(g.buffer(1e-6).contains(box(*area)) for g in view["items"])
    plan = _plan(pcb)
    assert plan["labels"]
    assert all(cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15).distance(box(*area)) >= 0.15 for r in plan["labels"])


def test_a_via_counts_with_its_largest_size_and_without_one_blocks_the_call(tmp_path):
    root = write_layer.load(_board(tmp_path, "b", [_header()]))
    via = _VIA.format(y=84, u=_uid("pv"))
    stack = via[:-1] + ' (padstack (mode front_inner_back) (layer "Inner" (size 0.5)) (layer "B.Cu" (size 2.4))))'
    root.append(parse_string(stack))
    assert any(abs(g.bounds[2] - g.bounds[0] - 2.4) < 0.01 for g in cpl._side_view(root, "front", set())["items"])
    root.append(parse_string(via.replace("(size 0.8) ", "")))
    with pytest.raises(cpl._Refused, match="no readable size"):
        cpl._side_view(root, "front", set())


def test_one_label_for_a_pin_with_two_pads_may_stand_at_the_second(tmp_path):
    """Pad 1 exists twice; only the second one has room, and the first is no foreign pad."""
    second = (f'(pad "1" thru_hole circle (at -9 0) (size 1.7 1.7) (drill 1) (layers "*.Cu" "*.Mask") (net "VBUS") (pinfunction "Pin_1")'
              f' (uuid "{_uid("second")}"))')
    walls = [_block(149.9, 77, 160, 97), _block(141.9, 77, 146.1, 97), _block(146.2, 77, 149.8, 82.1)]
    header = _header(nets=["VBUS"])[:-1] + second + ")"
    # a foreign pad nearer to the label than pad 1's first copy, but not than its second
    strange = _foreign_pad('rect (at 0 0) (size 1 1) (layers "F.Cu" "F.Mask")').replace("(at 151 87.8 0)", "(at 144 84 0)")
    plan = _plan(_board(tmp_path, "b", [header, strange, *walls]), _sch(["VBUS"]))
    assert [(r["pad"], r["at"][0] < 142) for r in plan["labels"]] == [("1", True)], plan["not_labelled"]


def test_a_text_box_is_kept_clear(tmp_path):
    text_box = (f'(gr_text_box "NOTE" (start 150 80) (end 160 95) (layer "F.SilkS") (uuid "{_uid("tb")}")'
                ' (effects (font (size 1 1) (thickness 0.15))) (border yes) (stroke (width 0.1) (type solid)))')
    plan = _plan(_board(tmp_path, "b", [_header(), text_box]))
    assert len(plan["labels"]) == 4
    assert all(cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15).distance(box(150, 80, 160, 95)) >= 0.15 for r in plan["labels"])


# --- delta review 1 ----------------------------------------------------------------------------------------


def _setup(pcb: Path, token: str) -> None:
    def change(root):
        node, setup = parse_string(token), root.find("setup")
        for old in cpl._kids(setup, node.name):
            setup.remove(old)
        setup.append(node)

    _edit(pcb, change)


def _shapes(plan: dict) -> list:
    return [cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15) for r in plan["labels"]]


def _strip(layers: str, margin: str = "") -> str:
    return (f'(gr_rect (start 153.8 80) (end 154.2 95) (stroke (width 0.1) (type solid)) (fill yes) (layers {layers}) {margin}'
            f' (uuid "{_uid("strip")}"))')


@pytest.mark.parametrize(("item", "setup", "opening"), [
    (_strip('"F.Cu" "F.Mask"', "(solder_mask_margin 1)"), "", box(153.8, 80, 154.2, 95).buffer(1.05)),
    (_strip('"F.Cu" "F.Mask"'), "(pad_to_mask_clearance 1)", box(153.8, 80, 154.2, 95).buffer(1.05)),
    (_strip('"F.Mask"'), "(pad_to_mask_clearance 1)", box(153.8, 80, 154.2, 95).buffer(1.05)),
    (f'(arc (start 154 80) (mid 154.2 87) (end 154 95) (width 0.4) (layers "F.Cu" "F.Mask") (solder_mask_margin 1) (net "GND") (uuid "{_uid("a")}"))',
     "", LineString([(154, 80), (154.2, 87), (154, 95)]).buffer(1.15)),
], ids=["own margin", "board margin", "layers token with the mask alone", "arc track"])
def test_the_opening_of_a_graphic_or_track_grows_by_its_margin(tmp_path, item, setup, opening):
    """Finding 1; the sizes are KiCad 10.0.9's own F.Mask gerber apertures (stroke plus twice the margin). KiCad reads the plural
    ``(layers "F.Mask")`` as copper and mask."""
    pcb = _board(tmp_path, "b", [_bare(), _block(138, 77.6, 146, 97.4), item])
    if setup:
        _setup(pcb, setup)
    plan = _plan(pcb)
    assert plan["labels"] or plan["not_labelled"]
    assert all(shape.distance(opening) >= 0.15 for shape in _shapes(plan)), plan["labels"]
    items = cpl._side_view(write_layer.load(pcb), "front", set())["items"]
    assert any(g.buffer(0.02).contains(opening) for g in items)


def test_a_web_width_that_can_join_openings_around_a_label_blocks_the_call(tmp_path, given):
    """KiCad fills the mask between openings closer than ``solder_mask_min_width``, also where a label stands."""
    pcb = _board(tmp_path, "b", [_header()])
    given(_sch())
    _setup(pcb, "(solder_mask_min_width 0.9)")
    assert _propose(pcb)["status"] == "proposed"
    _setup(pcb, "(solder_mask_min_width 0.95)")
    found = _propose(pcb)
    assert found["status"] == "blocked" and "solder_mask_min_width" in found["reason"]
    _setup(pcb, "(solder_mask_min_width 1.05)")
    assert _propose(pcb, clearance_mm=0.5)["status"] == "blocked"  # wider than a label is high


def _relinked(tmp_path) -> tuple[Path, dict, dict]:
    """J9's labels are written, then its symbol moves to another sheet: a new link on the board and in the schematic."""
    names = ["LNG1", "LNG2", "LNG3", "LNG4"]
    pcb = _written(tmp_path, lambda root: root.append(parse_string(_header("J8", (157, 84, 0), nets=names))))
    moved = "/" + _uid("other sheet") + cpl._link(_fp(write_layer.load(pcb)))
    _edit(pcb, lambda root: write_layer.set_string(cpl._kids(_fp(root), "path")[0], 0, moved))
    both = {k: {**_sch()[k], **_sch(names, ref="J8")[k]} for k in _sch()}
    both["components"]["J9"]["paths"] = {moved}
    return pcb, both, _sch(names, ref="J8")


def test_a_run_for_another_connector_keeps_the_labels_of_one_with_a_new_link(tmp_path):
    """Finding 2: J9 is still there; only a run that names it replaces its labels."""
    pcb, both, only_j8 = _relinked(tmp_path)
    plan = _plan(pcb, both, ["J8"])
    kept = [r for r in plan["not_labelled"] if r["reference"] is None]
    assert plan["removed"] == [] and sorted(r["text"] for r in kept) == ["D+", "D-", "GND", "VBUS"]
    assert all(r["may_belong_to"] == "J9" and "J9" in r["reason"] for r in kept)
    own = [cpl._own_polygon(n) for n in cpl._owned(write_layer.load(pcb)).values()]
    assert len(own) == 4 and all(a.distance(b) >= 0.15 for a in _shapes(plan) for b in own)  # what stays is an obstacle
    # one renamed pin does not make the others anybody's
    _edit(pcb, lambda root: write_layer.set_string(_pad(root, "1").find("pinfunction"), 0, "VIN"))
    assert _plan(pcb, both, ["J8"])["removed"] == []
    named = _plan(pcb, both | {"pins": both["pins"] | {"J9": both["pins"]["J9"] | {"1": [("VBUS", "VIN")]}}}, ["J*"])
    assert len(named["removed"]) == 4 and not [r for r in named["not_labelled"] if r["reference"] is None]
    # the board alone tells it too, when the schematic does not know J9 any more
    assert _plan(pcb, only_j8, ["J8"])["removed"] == []
    _edit(pcb, lambda root: root.remove(_fp(root)))
    assert len(_plan(pcb, only_j8, ["J8"])["removed"]) == 4


def test_the_schematic_alone_tells_whose_an_earlier_label_is(tmp_path):
    """Finding 2: the board's pads of J9 lost nets and pin names, but its schematic pins still carry these names."""
    pcb, both, _ = _relinked(tmp_path)

    def clear(root):
        for pad in cpl._kids(_fp(root), "pad"):
            pad.remove(pad.find("net"))
            pad.remove(pad.find("pinfunction"))

    _edit(pcb, clear)
    assert _plan(pcb, both, ["J8"])["removed"] == []


def test_a_label_no_pin_uses_goes_also_where_silk_cannot_be_measured(tmp_path):
    """Finding 3, the narrower wording: only what depends on room stays there."""
    pcb = _written(tmp_path, lambda root: (root.append(parse_string(KNOCKOUT)),
                                           write_layer.set_string(_pad(root, "3").find("pinfunction"), 0, "MountPin")))
    sch = _sch()
    sch["pins"]["J9"]["3"] = [("/usb/D-", "MountPin")]
    plan = _plan(pcb, sch)
    assert [r["text"] for r in plan["removed"]] == ["D-"] and plan["labels"] == []
    assert sum("its label stays, unchecked" in r["reason"] for r in plan["not_labelled"]) == 3
    names = ["LNG1", "LNG2", "LNG3", "LNG4"]
    _edit(pcb, lambda root: (root.remove(_fp(root)), root.append(parse_string(_header("J8", (157, 84, 0), nets=names)))))
    assert len(_plan(pcb, _sch(names, ref="J8"), ["J8"])["removed"]) == 4


def _old_lock(root, text: str):
    """KiCad's old lock, ``(gr_text locked "TEXT" ...)``: the only place of the bare token that KiCad loads."""
    label = _own(root, text)
    label.children.insert(0, write_layer.symbol("locked"))
    return label


def test_the_old_lock_stands_before_the_text(tmp_path):
    """Finding 4. ``_written`` saves through the write layer, which has KiCad load the file."""
    pcb = _written(tmp_path, lambda root: _old_lock(root, "VBUS"))
    root = write_layer.load(pcb)
    (label,) = [n for n in cpl._owned(root).values() if cpl._locked(n)]
    assert cpl._label_state(label)["text"] == "VBUS"
    assert not cpl._locked(parse_string('(gr_text "locked" (at 0 0) (layer "F.SilkS"))'))
    assert cpl._label_state(parse_string('(gr_text locked "locked" (at 0 0) (layer "F.SilkS"))'))["text"] == "locked"
    plan = _plan(pcb)
    assert _by_pad(plan)["1"]["action"] == "kept" and not cpl._changes(plan)
    renamed = _sch(names=["VIN", "Pin_2", "Pin_3", "Pin_4"])
    _edit(pcb, lambda root: write_layer.set_string(_pad(root, "1").find("pinfunction"), 0, "VIN"))
    plan = _plan(pcb, renamed)
    assert "it is locked" not in str(plan["removed"]) and not cpl._changes(plan)
    assert "its label is locked and stays as it is; it says 'VBUS', the schematic 'VIN'" in plan["not_labelled"][0]["reason"]
    # an earlier label that nothing uses any more is named by its text, not by the lock
    gone = _sch()
    gone["pins"]["J9"]["1"] = [("VBUS", "MountPin")]
    _edit(pcb, lambda root: write_layer.set_string(_pad(root, "1").find("pinfunction"), 0, "MountPin"))
    assert [r["text"] for r in _plan(pcb, gone)["not_labelled"] if "text" in r] == ["VBUS"]
    _edit(pcb, lambda root: (root.remove(_fp(root)), root.append(parse_string(_header("J8")))))
    assert [r["text"] for r in _plan(pcb, _sch(ref="J8"), ["J8"])["not_labelled"] if r["reference"] is None] == ["VBUS"]


@pytest.mark.parametrize("item", [
    '(gr_text {lock} "{text}" (at 153 88) (layer "F.SilkS") (uuid "{u}") (effects (font (size 1 1) (thickness 0.15))))',
    '(footprint "T:X" (layer "F.Cu") (uuid "{f}") (at 153 88 0) (fp_text user {lock} "{text}" (at 0 0) (layer "F.SilkS") (uuid "{u}")'
    ' (effects (font (size 1 1) (thickness 0.15)))))',
], ids=["board", "footprint"])
def test_a_text_with_the_old_lock_is_measured_by_its_content(tmp_path, item):
    """Finding 8, and the same form in a footprint; a text that reads "hide" is not hidden by the lock before it."""
    def silk(name: str, lock: str, text: str) -> list:
        view = cpl._side_view(write_layer.load(_board(tmp_path, name, [item.format(lock=lock, text=text, u=_uid("t"), f=_uid("X1"))])), "front", set())
        assert view["unmeasured"] == []
        return [g.wkt for g in view["items"]]

    for text in ("ABCDEFGHIJ", "hide"):
        assert silk("locked", "locked", text) == silk("free", "", text) != []


def test_a_locked_label_of_another_size_is_named_not_changed(tmp_path):
    """Finding 5."""
    def grow(root):
        label = _own(root, "GND")
        size = label.find("effects").find("font").find("size")
        write_layer.set_number(size, 0, 1.1)
        write_layer.set_number(size, 1, 1.1)
        label.append(parse_string("(locked yes)"))

    plan = _plan(_written(tmp_path, grow))
    assert not cpl._changes(plan) and "4" not in _by_pad(plan)
    assert [r["pad"] for r in plan["not_labelled"]] == ["4"] and "size" in plan["not_labelled"][0]["reason"]


def test_a_locked_label_that_cannot_be_measured_blocks_its_side(tmp_path):
    """Finding 5: a TrueType face without KiCad's stored outline."""
    def face(root):
        label = _own(root, "VBUS")
        label.find("effects").find("font").append(parse_string('(face "Arial")'))
        label.append(parse_string("(locked yes)"))
        root.remove(_own(root, "D+"))

    pcb = _board(tmp_path, "b", [_header()])
    root = write_layer.load(pcb)
    cpl._apply(root, _plan(pcb), (0.15, 1.0, 0.15))
    face(root)
    plan = cpl._plan(root, _sch(), ["J9"], 0.15, 1.0, 0.15)
    assert plan["labels"] == [] and plan["removed"] == []
    assert all("not fully measured" in r["reason"] and "TrueType" in r["reason"] for r in plan["not_labelled"])


def test_new_labels_of_two_connectors_in_one_run_keep_clear_of_each_other(tmp_path):
    """Finding 6."""
    names = ["LNG1", "LNG2", "LNG3", "LNG4"]
    pcb = _board(tmp_path, "b", [_header(), _header("J8", (157, 84, 0), nets=names)])
    both = {k: {**_sch()[k], **_sch(names, ref="J8")[k]} for k in _sch()}
    shapes = _shapes(_plan(pcb, both, ["J*"]))
    assert len(shapes) == 8
    assert all(a.distance(b) >= 0.15 for i, a in enumerate(shapes) for b in shapes[:i])


def test_a_shield_pad_on_the_other_side_only_is_listed(tmp_path):
    """Finding 6."""
    shield = f'(pad "SH" smd rect (at 0 -3) (size 1 1) (layers "B.Cu" "B.Mask") (uuid "{_uid("sh")}"))'
    plan = _plan(_board(tmp_path, "b", [_header(extra=shield)]))
    assert len(plan["labels"]) == 4 and [r["pad"] for r in plan["not_labelled"]] == ["SH"]


def test_a_visible_footprint_text_that_reads_hide_is_an_obstacle(tmp_path):
    """Finding 6."""
    text = (f'(footprint "T:X" (layer "F.Cu") (uuid "{_uid("X1")}") (at 153 88 0) (fp_text user "hide" (at 0 0) (layer "F.SilkS")'
            f' (uuid "{_uid("t")}") (effects (font (size 1 1) (thickness 0.15)))))')
    assert len(cpl._side_view(write_layer.load(_board(tmp_path, "b", [text])), "front", set())["items"]) == 1


@pytest.mark.parametrize("net", ['(net "VBUS")', ""])
def test_a_paste_opening_of_a_pad_needs_no_pin_name_and_is_no_pad_of_its_pin(tmp_path, net):
    """Finding 6. KiCad gives a pad without copper no net, so neither net nor pin name can be asked of it."""
    paste = f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Paste") {net} (uuid "{_uid("paste")}"))'
    pcb = _board(tmp_path, "b", [_header(extra=paste)])
    assert len(_plan(pcb)["labels"]) == 4
    _edit(pcb, lambda root: _fp(root).remove(cpl._kids(_fp(root), "pad")[1]))
    assert "pin 1 has no pad" in _plan(pcb)["refused"][0]["reasons"]


@pytest.mark.parametrize("delta", ["0 0.9", "0 -0.9", "0.9 0"])
def test_a_trapezoid_pad_is_covered_to_its_long_side(tmp_path, delta):
    """Finding 7."""
    size = "9 1" if delta == "0.9 0" else "1 9"
    pad = _foreign_pad(f'trapezoid (at 0 0) (size {size}) (rect_delta {delta}) (layers "F.Cu" "F.Mask")')
    root = write_layer.load(_board(tmp_path, "b", [_header(), pad]))
    raw = cpl._kids(next(f for f in cpl._footprints(root) if str(f.values[0]) == "T:X"), "pad")[0]
    w, h = (float(v) for v in size.split())
    corners = [(151 + x, 87.8 + y) for x, y in cpl.footprint_silk._trapezoid(raw, w / 2, h / 2, "")]
    assert max(abs(x - 151) for x, _ in corners) > w / 2 or max(abs(y - 87.8) for _, y in corners) > h / 2
    polygon = next(g for (_, number), g in cpl._side_view(root, "front", set())["pads"] if number == "")
    assert all(polygon.buffer(1e-6).covers(Point(c)) for c in corners)


# --- delta review 2 ----------------------------------------------------------------------------------------


def _capacitor(x: float, y: float) -> str:
    pads = "".join(f'(pad "{n}" smd rect (at {dx} 0) (size 0.6 0.6) (layers "F.Cu" "F.Mask") (net "{net}") (pinfunction "{n}")'
                   f' (uuid "{_uid(f"C1/{n}")}"))' for n, dx, net in (("1", -0.5, "VBUS"), ("2", 0.5, "GND")))
    return (f'(footprint "T:C" (layer "F.Cu") (uuid "{_uid("C1")}") (at {x} {y} 0) (property "Reference" "C1" (at 0 0 0) (layer "F.Fab")'
            f' (uuid "{_uid("C1/r")}") (effects (font (size 1 1) (thickness 0.15)))) (path "/{_uid("C1/symbol")}") {pads})')


@pytest.mark.parametrize("at", [(140, 95), (150.5, 82)], ids=["far", "beside the label"])
def test_a_part_that_shares_a_pin_name_does_not_hold_the_earlier_labels(tmp_path, at):
    """Finding 1: neither a second set of labels at J9 nor labels of a deleted J9."""
    pcb, both, only_j8 = _relinked(tmp_path)
    _edit(pcb, lambda root: root.append(parse_string(_capacitor(*at))))
    for refs in (["J9"], ["J*"]):
        plan = _plan(pcb, both, refs)
        assert sorted(r["text"] for r in plan["removed"]) == ["D+", "D-", "GND", "VBUS"]
        texts = [r["text"] for r in plan["labels"]]
        assert len(set(texts)) == len(texts) >= 4
    assert _plan(pcb, both, ["J8"])["removed"] == []
    _edit(pcb, lambda root: root.remove(_fp(root)))
    assert len(_plan(pcb, only_j8, ["J8"])["removed"]) == 4


def test_a_twin_connector_in_the_run_does_not_take_the_labels_of_the_other(tmp_path):
    """Finding 1: J8 has the very pins of J9; the labels stand at J9, which only a run for J9 may replace."""
    pcb, both, _ = _relinked(tmp_path)
    _edit(pcb, lambda root: (root.remove(_fp(root, "J8")), root.append(parse_string(_header("J8", (157, 84, 0))))))
    both["pins"]["J8"], both["components"]["J8"] = both["pins"]["J9"], _sch(ref="J8")["components"]["J8"]
    plan = _plan(pcb, both, ["J8"])
    assert plan["removed"] == [] and {r.get("may_belong_to") for r in plan["not_labelled"] if r["reference"] is None} == {"J9"}
    assert len(_plan(pcb, both, ["J9"])["removed"]) == 4


def test_a_pad_on_the_other_side_does_not_part_a_label_from_its_connector(tmp_path):
    """Finding 1: only pads on the label's side count for whose label it is."""
    pcb, both, _ = _relinked(tmp_path)
    under = "".join(f'(pad "" smd rect (at 0 {i * 2.54}) (size 1 1) (layers "B.Cu" "B.Mask") (uuid "{_uid(f"under{i}")}"))' for i in range(4))
    x = _by_pad(_plan(_board(tmp_path, "f", [_header()])))["1"]["at"][0]
    _edit(pcb, lambda root: root.append(parse_string(f'(footprint "T:U" (layer "B.Cu") (uuid "{_uid("U1")}") (at {x} 84 0) {under})')))
    assert _plan(pcb, both, ["J8"])["removed"] == []


def test_the_same_names_on_other_pads_or_far_away_do_not_hold_the_labels(tmp_path):
    """Finding 3: J7 stands where J9 was, with the same nets in reverse order; or with the same pins, out of reach
    or only on the back or turned round in place."""
    def smd_on_the_back(text: str) -> str:
        return text.replace("thru_hole circle", "smd circle").replace(" (drill 1)", "").replace('"*.Cu" "*.Mask"', '"B.Cu" "B.Mask"')

    for i, (at, nets, form) in enumerate((((148, 84, 0), NETS[::-1], str), ((138, 84, 0), NETS, str), ((148, 84, 0), NETS, smd_on_the_back), ((148, 91.62, 180), NETS, str))):
        folder = tmp_path / str(i)
        folder.mkdir()
        pcb, _, only_j8 = _relinked(folder)
        _edit(pcb, lambda root, at=at, nets=nets, form=form: (root.remove(_fp(root)), write_layer.set_number(_fp(root, "J8").find("at"), 0, 200), root.append(parse_string(form(_header("J7", at, nets=nets))))))
        assert len(_plan(pcb, only_j8, ["J8"])["removed"]) == 4


def test_a_paste_opening_on_a_foreign_net_refuses(tmp_path):
    """Finding 3."""
    paste = f'(pad "1" smd rect (at 0 0) (size 1 1) (layers "F.Paste") (net "GND") (uuid "{_uid("paste")}"))'
    assert "without copper is on net 'GND'" in _plan(_board(tmp_path, "b", [_header(extra=paste)]))["refused"][0]["reasons"][0]


def test_a_trapezoid_in_the_padstack_only_is_covered(tmp_path):
    """Finding 3."""
    stack = ('rect (at 0 0) (size 1 9) (layers "F.Cu" "B.Cu" "B.Mask") (padstack (mode front_inner_back)'
             ' (layer "Inner" (shape rect) (size 1 9)) (layer "B.Cu" (shape trapezoid) (size 1 9) (rect_delta 0 0.9)))')
    root = write_layer.load(_board(tmp_path, "b", [_foreign_pad(stack).replace("smd", "thru_hole").replace("(size 1 9) (layers", "(size 1 9) (drill 0.5) (layers")]))
    ((_, polygon),) = cpl._side_view(root, "back", set())["pads"]
    assert polygon.bounds[2] - polygon.bounds[0] >= 1.9 - 1e-6


def test_labels_at_a_covered_connector_are_its_own_also_when_one_is_nearer_to_another_part(tmp_path):
    """Finding 1: C1 has pads 1 and 4 and was moved beside VBUS, but GND still stands at J9."""
    pcb, both, _ = _relinked(tmp_path)
    _edit(pcb, lambda root: (root.remove(_own(root, "D+")), root.remove(_own(root, "D-")),
                             root.append(parse_string(_capacitor(150.5, 82).replace('(pad "2"', '(pad "4"')))))
    held = _plan(pcb, both, ["J8"])
    assert held["removed"] == []
    assert sorted(r["text"] for r in _plan(pcb, both, ["J9"])["removed"]) == ["GND", "VBUS"]


def test_an_earlier_label_that_cannot_be_measured_is_judged_by_its_anchor(tmp_path):
    """Finding 1: a TrueType face without KiCad's stored outline."""
    pcb, both, _ = _relinked(tmp_path)
    root = write_layer.load(pcb)
    for text in ("D+", "D-", "GND"):
        root.remove(_own(root, text))
    _own(root, "VBUS").find("effects").find("font").append(parse_string('(face "Arial")'))
    plan = cpl._plan(root, both, ["J8"], 0.15, 1.0, 0.15)
    assert plan["removed"] == [] and [r["may_belong_to"] for r in plan["not_labelled"] if r["reference"] is None] == ["J9"]


# --- delta review 3 ----------------------------------------------------------------------------------------


def test_a_connector_with_a_new_link_that_moved_away_loses_its_old_labels_in_any_run(tmp_path):
    """Finding 1, as the tool text says: they stand at no pad of theirs any more."""
    pcb, both, _ = _relinked(tmp_path)
    _edit(pcb, lambda root: write_layer.set_number(_fp(root).find("at"), 0, 137))
    plan = _plan(pcb, both, ["J8"])
    assert plan["refused"] == [] and sorted(r["text"] for r in plan["removed"]) == ["D+", "D-", "GND", "VBUS"]


def test_a_leftover_of_another_connector_does_not_count_for_the_set(tmp_path):
    """Finding 2: J9 has no pad 5, but the leftover label for one is of another set."""
    pcb, both, _ = _relinked(tmp_path)
    row = {"text": "OLD", "layer": "F.SilkS", "at": [140.0, 95.0, 0.0], "uuid": cpl._uid("/" + _uid("deleted"), "5")}
    _edit(pcb, lambda root: root.append(cpl._label_node(row, (0.15, 1.0, 0.15))))
    plan = _plan(pcb, both, ["J8"])
    assert [r["text"] for r in plan["removed"]] == ["OLD"]
    assert [r["may_belong_to"] for r in plan["not_labelled"] if r["reference"] is None] == ["J9"] * 4


def test_labels_on_the_back_of_a_connector_with_a_new_link_stay_too(tmp_path):
    """Finding 2."""
    pcb = _board(tmp_path, "b", [_header(side="back"), _header("J8", (157, 84, 0), nets=["LNG1", "LNG2", "LNG3", "LNG4"])])
    _edit(pcb, lambda root: cpl._apply(root, cpl._plan(root, _sch(), ["J9"], 0.15, 1.0, 0.15), (0.15, 1.0, 0.15)))
    _edit(pcb, lambda root: write_layer.set_string(cpl._kids(_fp(root), "path")[0], 0, "/" + _uid("other sheet")))
    plan = _plan(pcb, _sch(["LNG1", "LNG2", "LNG3", "LNG4"], ref="J8"), ["J8"])
    assert plan["removed"] == [] and [r["may_belong_to"] for r in plan["not_labelled"] if r["reference"] is None] == ["J9"] * 4
