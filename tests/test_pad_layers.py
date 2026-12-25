"""Which copper layers a pad is on: one rule in ``raw_geometry``, and every reader follows it (issue 617).

The oracle is KiCad's own ``pcbnew`` (``_pcbnew_pad_layers.py``): a plated ``thru_hole`` pad is on every copper layer of the
board whatever its ``(layers ...)`` says, any other pad only on those it names.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from boardproof import (
    board_window, changed_copper, connector_pin_labels, copper_edge, copper_path_check, footprint_silk, isolation, measured_clearance, pin_pad_check,
    placement_anchor, pour_step, raw_geometry, reference_text_placement, rung_backends, schematic_import, schematic_parity, thermal_via_pad, track_jogs,
    write_layer,
)  # fmt: skip
from tests._table import pick
from tests import test_connector_pin_labels as labels
from tests import test_courtyard_pad_forms as forms
from tests import test_custom_pad_box as box
from tests.test_placement_hull_padstack import CUSTOM, FIB, WIDE_BACK, _inner

INNER = (["4", "'In1.Cu", "signal", "'PWR"], ["6", "'In2.Cu", "signal"])  # In1.Cu has the user name PWR
STACK = {2: ["F.Cu", "B.Cu"], 4: ["F.Cu", "In1.Cu", "In2.Cu", "B.Cu"]}
KINDS = ("thru_hole", "np_thru_hole", "smd", "connect")
NAMES = {
    "front": ["F.Cu"], "back": ["B.Cu"], "both": ["F.Cu", "B.Cu"], "F&B": ["F&B.Cu"], "one inner": ["In1.Cu"], "front and inner": ["F.Cu", "In1.Cu"],
    "inner layers": ["In1.Cu", "In2.Cu"], "all": ["*.Cu"], "masks": ["*.Mask"], "front mask": ["F.Mask"], "front and masks": ["F.Cu", "*.Mask"],
    "paste": ["F.Paste"], "empty": [], "absent": None, "not on the board": ["In7.Cu"], "front and not on the board": ["F.Cu", "In7.Cu"],
    "all inner": ["*In.Cu"], "front and a user name": ["F.Cu", "PWR"],
    "old inner name": ["Inner14.Cu"], "second old inner name": ["Inner13.Cu"], "front and an old inner name": ["F.Cu", "Inner14.Cu"],
    "front and an old name not on the board": ["F.Cu", "Inner1.Cu"], "no name of KiCad": ["F.Cu", "Foo.Cu"],
}  # fmt: skip
STACKS = {
    "": [], "front_inner_back": [["padstack", FIB, _inner("Inner", 1, 1), WIDE_BACK]], "custom": [["padstack", CUSTOM, WIDE_BACK]],
}  # fmt: skip
RINGS = {
    "": [], "removed": [["remove_unused_layers", "yes"]], "ends kept": [["remove_unused_layers", "yes"], ["keep_end_layers", "yes"]],
    "zones kept": [["remove_unused_layers", "yes"], ["keep_end_layers", "no"], ["zone_layer_connections", "'B.Cu", "'In1.Cu"]],
}  # fmt: skip


def _pad(kind, names, *more, drill=True):
    return ["pad", "'1", kind, "rect", ["at", 0, 0], ["size", 1.5, 1.5], *([["drill", 0.4]] if drill and "hole" in kind else []),
            *([["layers", *(f"'{n}" for n in names)]] if names is not None else []), *more]  # fmt: skip


FORMS = {(k, n, s, r): _pad(k, NAMES[n], *RINGS[r], *STACKS[s]) for k in KINDS for n in NAMES for s in STACKS for r in RINGS}
FORMS |= {("thru_hole", n, "no drill", ""): _pad("thru_hole", NAMES[n], drill=False) for n in ("front", "front mask")}


def _resolved(form, layers: int) -> bool:
    """Whether the file says for the form where it has copper: a plated pad always, another one when all its layers are on the board."""
    given = NAMES[form[1]]
    known = {*STACK[layers], "*.Cu", "F&B.Cu", "*.Mask", "F.Mask", "F.Paste"}
    return form[0] == "thru_hole" or bool(given) and set(given) <= known


def _save(path: Path, chosen: dict, layers: int) -> Path:
    placed = [box._placed("/".join(form), pad, at=(20 * (i % 40), 10 * (i // 40))) for i, (form, pad) in enumerate(chosen.items())]
    write_layer.save(box._board(*placed, edge=(-50, -50, 1000, 400), inner=INNER if layers == 4 else ()), path)
    return path


class _Boards:
    def __init__(self, tmp: Path, layers: int) -> None:
        self.layers = STACK[layers]
        self.path = _save(tmp / "all.kicad_pcb", FORMS, layers)
        script = Path(__file__).with_name("_pcbnew_pad_layers.py")
        found = forms._kicad_oracle._run_pcbnew_script(forms._kicad_python(), script, [self.path], tmp)
        self.kicad = {form: found["/".join(form)] for form in FORMS}
        self.root = write_layer.load(self.path)
        self.pads = {tuple(f.reference.split("/")): f.pads[0] for f in raw_geometry.read_footprints(self.root)}
        self.nodes = {tuple(raw_geometry.reference_of(n).split("/")): n.find("pad") for n in self.root.children if n.name == "footprint"}
        # the readers that take or refuse a whole board: no form they refuse, a hole without a drill or with a padstack but no plating
        self.clean = {form: pad for form, pad in FORMS.items() if _resolved(form, layers) and form[2] != "no drill" and (form[0] != "np_thru_hole" or not form[2])}
        self.clean_path = _save(tmp / "clean.kicad_pcb", self.clean, layers)
        self.clean_root = write_layer.load(self.clean_path)


@pytest.fixture(scope="module", params=[2, 4])
def boards(tmp_path_factory, request):
    return _Boards(tmp_path_factory.mktemp("pad_layers"), request.param)


def test_kicad_puts_a_plated_pad_on_every_copper_layer_whatever_its_layers_say(boards) -> None:
    for (kind, *_), kicad in boards.kicad.items():
        if kind == "thru_hole":
            assert kicad["on"] == boards.layers and kicad["copper"] and kicad["number"]


def test_the_rule_is_the_one_of_kicad(boards) -> None:
    refused = 0
    for form, kicad in boards.kicad.items():
        pad, node = boards.pads[form], boards.nodes[form]
        assert raw_geometry.is_on_copper(node) is kicad["copper"], form
        maybe = {name for name in boards.layers if pad.may_be_on(name)}
        if form[0] != "thru_hole" and any(n.startswith(("Inner", "Foo")) for n in NAMES[form[1]] or []):  # refused, not guessed
            assert maybe == set(boards.layers), form
            with pytest.raises(raw_geometry.RawGeometryError, match="not known"):
                raw_geometry.node_copper_layers(node, boards.layers)
        elif NAMES[form[1]] is not None or form[0] == "thru_hole":
            assert maybe == raw_geometry.node_copper_layers(node, boards.layers) == set(kicad["on"]), form
        else:  # what KiCad takes for a pad without (layers ...) is not read: it may be anywhere
            assert maybe == set(boards.layers) >= set(kicad["on"]), form
            with pytest.raises(raw_geometry.RawGeometryError, match="without \\(layers"):
                raw_geometry.node_copper_layers(node, boards.layers)
        try:
            assert pad._on_copper("pad") == set(kicad["on"]), form
        except raw_geometry.RawGeometryError:
            refused += 1
            assert form[0] != "thru_hole" and not _resolved(form, len(boards.layers)), form
    assert refused


def test_a_pad_is_flashed_where_kicad_flashes_it_or_not_known(boards) -> None:
    for form, kicad in boards.kicad.items():
        pad = boards.pads[form]
        for layer in boards.layers:
            covered = raw_geometry.pad_covers(pad, layer, (pad.at_mm[0] + 0.4, pad.at_mm[1] + 0.4))
            assert covered in ((True, None) if layer in kicad["flashed"] else (False, None)), (form, layer)
            if form[0] == "thru_hole" and layer in kicad["flashed"]:
                assert covered is True or form[2] == "custom" and layer == "B.Cu", (form, layer)
                assert pad.copper_on(layer).size_mm == ((4, 1) if layer == "B.Cu" and form[2] in STACKS and form[2] else (1, 1) if form[2] == "front_inner_back" and layer != "F.Cu" else (1.5, 1.5))


# --- the readers with a look of their own at the layers of a pad -------------------------------------------------------


def _by_ref(pairs) -> dict:
    out: dict = {}
    for ref, layers in pairs:
        out.setdefault(tuple(ref.split("/")), set()).update(layers)
    return out


def _window(b):
    return _by_ref((i["row"]["reference"], i["layers"]) for i in board_window._items(b.clean_root) if i["row"]["kind"] == "pad")


def _changed(b):
    return _by_ref((i.owner.removesuffix(" pad 1"), [s[0] for s in i.shapes]) for i in changed_copper._read_items(b.clean_root, [])[0].values() if i.kind == "pad")


def _isolation(b):
    return _by_ref((p["reference"], p["layers"]) for p in isolation._Copper(b.clean_root).pads)


def _pour(b):
    return _by_ref((r["ref"], r["layers"]) for r in pour_step._pad_records(b.clean_root, b.layers))


def _neck(b):
    return _by_ref((p.ref, p.layers) for p in rung_backends._neck_pads(b.clean_root, b.layers))


def _edge(b):
    whole = [i for i in copper_edge._copper(b.clean_root) if i["kind"] == "pad"]
    return _by_ref((i["footprint"], [i["layer"]]) for i in whole)


def _jogs(b):
    return _by_ref((f.reference, [la for la in b.layers if track_jogs._pad_distance(f.pads[0], la, f.at_mm, f.at_mm) is not None])
                   for f in raw_geometry.read_footprints(b.clean_root))


def _import(b):
    return _by_ref((f.reference, [la for la in b.layers if schematic_import._pad_gap(f.pads[0], la, f.at_mm) != float("inf")]) for f in raw_geometry.read_footprints(b.clean_root))


@pytest.mark.parametrize("reader", [_window, _changed, _isolation, _pour, _neck, _edge, _jogs, _import])
def test_a_reader_has_the_pad_on_the_layers_kicad_has_it_on(boards, reader) -> None:
    found = reader(boards)
    assert set(found) <= set(boards.clean)
    for form in boards.clean:
        assert found.get(form, set()) == set(boards.kicad[form]["on"]), form


def test_a_path_is_drawn_through_every_layer_a_plated_pad_is_flashed_on(boards) -> None:
    for form, kicad in boards.kicad.items():
        if form[0] != "thru_hole":
            continue
        drawn = []
        for layer in boards.layers:
            try:
                drawn.append(copper_path_check.pad_items(boards.pads[form], layer)[1] and layer)
            except raw_geometry.RawGeometryError:
                continue
        assert drawn == kicad["flashed"], form


SIDES = {"front": "F", "back": "B"}


@pytest.mark.parametrize("side", pick(SIDES, 1))
def test_silk_and_labels_keep_clear_of_the_pad_on_each_side_it_is_on(boards, side: str) -> None:
    """Copper or a mask opening of that side, whatever the name it is written with."""
    copper, silk = f"{SIDES[side]}.Cu", f"{SIDES[side]}.SilkS"
    numbers = {i: number for (i, number), _ in connector_pin_labels._side_view(boards.root, next(
        k for k, v in connector_pin_labels._LAYERS.items() if v[1] == copper), set())["pads"]}
    setup, table = boards.root.find_child("setup"), raw_geometry.board_copper_layers(boards.root)
    fps = [n for n in boards.root.children if n.name == "footprint"]
    for index, (form, kicad) in enumerate(boards.kicad.items()):
        names, on = NAMES[form[1]], copper in kicad["on"]
        opened = bool(names) and bool({"*.Mask", f"{SIDES[side]}.Mask"} & set(names))
        unknown = form[0] != "thru_hole" and (names is None or any(n.startswith(("Inner", "Foo")) for n in names))
        geoms = reference_text_placement._pad_geoms(fps[index], raw_geometry.at_of(fps[index], "f"), table, silk, setup)
        assert bool(geoms) is (on or opened or unknown), form
        assert numbers.get(index, "") == ("1" if on or unknown else ""), form
        assert index in numbers or not (on or opened or unknown), form
        if form[2] in ("", "no drill"):  # the silk check does not measure a padstack
            assert footprint_silk._Pad(boards.nodes[form], 0.0).on_side(silk) is (on or opened or unknown or not names), form


def test_a_silk_line_over_a_plated_or_two_sided_pad_is_found_on_the_back() -> None:
    def line(pad):
        shape = ["fp_line", ["start", -3, 0], ["end", 3, 0], ["stroke", ["width", 0.12], ["type", "solid"]], ["layer", "'B.SilkS"]]
        return footprint_silk.check(forms._node(["footprint", "'F", ["layer", "'F.Cu"], pad, shape]), 0.15, None, None)["findings"]

    assert line(_pad("thru_hole", ["F.Cu", "F.Mask"])) and line(_pad("smd", ["F&B.Cu"])) and line(_pad("smd", ["F&B.Mask"]))
    assert not line(_pad("smd", ["F.Cu", "F.Mask"])) and not line(_pad("np_thru_hole", ["F.Cu"]))


def test_the_pin_readers_count_the_pads_kicad_numbers(boards) -> None:
    for form, kicad in boards.kicad.items():
        node, plain = boards.nodes[form], form[0] != "np_thru_hole"
        assert schematic_parity._copper(node) is kicad["number"], form
        assert pin_pad_check._is_copper(node) is schematic_import._copper_pad(node) is (plain and kicad["copper"]), form
        assert schematic_import._pad_pin_values(node, ("function", "type")) == ("function" if kicad["copper"] else "", "type"), form


def test_a_connector_pin_whose_plated_pad_names_a_mask_only_is_compared_as_a_pin(tmp_path) -> None:
    pcb = labels._board(tmp_path, "b", [labels._header().replace('"*.Cu" "*.Mask"', '"F.Mask"')])
    assert len(labels._plan(pcb)["labels"]) == 4
    labels._edit(pcb, labels._break_net)
    assert any("pad 2 is on net 'GND', the schematic says" in why for why in labels._plan(pcb)["refused"][0]["reasons"])


def test_a_measured_plated_pad_is_not_said_to_be_on_one_layer(boards) -> None:
    index = measured_clearance._item_index(boards.path)
    for form, pad in boards.pads.items():
        (entry,) = index[measured_clearance._at_key(pad.at_mm)]
        names = NAMES[form[1]] or []
        assert entry["layers"] == (["*.Cu"] if form[0] == "thru_hole" else names), form
        item = measured_clearance._item({"uuid": "", "pos": dict(zip("xy", pad.at_mm, strict=True))}, index)
        assert item["layers"] == [n for n in entry["layers"] if n.endswith(".Cu")], form


@pytest.mark.parametrize("kind", KINDS)
def test_a_hole_with_a_mask_layer_only_is_no_solder_window(kind: str) -> None:
    for names, window in ((["F.Mask"], True), (["F.Mask", "F.Paste"], True), (["F.Cu", "F.Mask"], False), ([], False)):
        node = forms._node(_pad(kind, names))
        assert thermal_via_pad._aperture_only(node) is (window and "hole" not in kind), names


def test_only_the_names_of_kicad_count_as_copper_for_kicad(boards) -> None:
    """The reader of raw nodes counts any name that ends in .Cu: never fewer pads than KiCad."""
    odd = forms._node(_pad("smd", ["Foo.Cu"]))
    assert raw_geometry.is_on_copper(odd)
    assert all(raw_geometry.is_on_copper(boards.nodes[f]) or not k["copper"] for f, k in boards.kicad.items())
    assert boards.kicad["smd", "old inner name", "", ""]["on"] == (["In1.Cu"] if len(boards.layers) == 4 else [])


def test_a_plated_pad_is_on_both_sides_of_the_placement_hull(boards) -> None:
    for form, pad in boards.pads.items():
        if form[0] == "thru_hole":
            assert placement_anchor._pad_sides(pad, "front") == {"front", "back"}


# --- the number of layers is the board's ---------------------------------------------------------------------------------


@pytest.mark.parametrize("copper", [None, ()])
def test_without_a_layer_table_the_layers_of_a_pad_are_not_known(copper) -> None:
    def read(kind, names):
        return raw_geometry.read_pad(forms._node(_pad(kind, names)), (0.0, 0.0), 0.0, "F", copper)

    for pad in (read("thru_hole", ["F.Mask"]), read("thru_hole", ["*.Cu"]), read("smd", ["*.Cu"]), read("np_thru_hole", ["F&B.Cu"]), read("smd", None)):
        with pytest.raises(raw_geometry.RawGeometryError):
            pad._on_copper("pad")
        assert raw_geometry.pad_covers(pad, "F.Cu", (0.4, 0.4)) is None
    assert read("smd", ["F.Mask"])._on_copper("pad") == set()


def test_a_neck_is_not_judged_beside_a_pad_without_layers(tmp_path) -> None:
    path = _save(tmp_path / "b.kicad_pcb", {("smd", "absent", "", ""): _pad("smd", None)}, 2)
    with pytest.raises(rung_backends.UnderWidthCheckError, match="pad 1 of smd/absent// ?.*without \\(layers"):
        rung_backends._neck_pads(write_layer.load(path), STACK[2])


def test_a_keepout_over_a_pad_with_an_old_inner_name_is_reported(tmp_path) -> None:
    """KiCad reads Inner14.Cu as In1.Cu: the pour step and the neck judgement refuse it, the others count it."""
    path = _save(tmp_path / "b.kicad_pcb", {("smd", "old", "", ""): _pad("smd", ["F.Cu", "Inner14.Cu"])}, 4)
    root = write_layer.load(path)
    spec = {"name": "K", "polygon": [(0.3, 0.3), (0.6, 0.3), (0.6, 0.6), (0.3, 0.6)], "layers": ["In1.Cu"],
            "rules": {**dict.fromkeys(isolation.RULES, "allowed"), "pads": "not_allowed"}}  # fmt: skip
    assert [c["kind"] for c in isolation._keepout_conflicts(spec, isolation._Copper(root))] == ["pad"]
    (item,) = [i for i in changed_copper._read_items(root, [])[0].values() if i.kind == "pad"]
    assert "In1.Cu" in {s[0] for s in item.shapes}
    with pytest.raises(raw_geometry.RawGeometryError):
        pour_step._pad_records(root, STACK[4])
    with pytest.raises(rung_backends.UnderWidthCheckError):
        rung_backends._neck_pads(root, STACK[4])


def test_the_window_query_and_the_keepout_tool_name_the_pad(tmp_path) -> None:
    """Through the tools' own functions: a plated pad with ``(layers "F.Cu")`` and an inner window or keepout."""
    path = _save(tmp_path / "b.kicad_pcb", {("thru_hole", "front", "", ""): _pad("thru_hole", ["F.Cu"])}, 4)
    window = {"layers": ["In2.Cu"], "x_min": 0.3, "y_min": 0.3, "x_max": 0.6, "y_max": 0.6}
    (found,) = board_window.query_board_window(path, [window])["windows"]
    assert [i["layers"] for i in found["items"]] == [sorted(STACK[4])]
    spec = {"name": "K", "polygon": [(0.3, 0.3), (0.6, 0.3), (0.6, 0.6), (0.3, 0.6)], "layers": ["B.Cu"],
            "rules": {**dict.fromkeys(isolation.RULES, "allowed"), "pads": "not_allowed"}}  # fmt: skip
    assert [c["kind"] for c in isolation._keepout_conflicts(spec, isolation._Copper(write_layer.load(path)))] == ["pad"]
