"""Issue 640: board texts that cannot be sized by their characters count as KiCad plots them (``drawn_text``), and neither
``propose_connector_pin_labels`` nor ``propose_reference_text_placement`` gives up a whole silk layer for one of them.

The oracle is pcbnew's own outline of each text (``_pcbnew_drawn_texts.py``).
"""

from __future__ import annotations

from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string
from shapely.geometry import Polygon, box

from boardproof import connector_pin_labels as cpl
from boardproof import drawn_text, gerber_openings, kicad_cli, silk_overlap, write_layer
from boardproof import reference_text_placement as rtp
from tests import _kicad_oracle as oracle
from tests import test_connector_pin_labels as pins
from tests import test_reference_text_placement as refs
from tests.test_silk_overlap import _uid

given = pins.given  # its fixture

FONT = "(font (size 1 1) (thickness 0.15))"
REVISION = "7.3-beta-with-a-long-tail"


def _text(tag: str, content: str, at: tuple, font: str = FONT, layer: str = '"F.SilkS"', more: str = "", justify: str = "") -> str:
    return (f'(gr_text "{content}" (at {at[0]} {at[1]} {at[2] if len(at) > 2 else 0}) (layer {layer}) (uuid "{_uid(tag)}")'
            f" (effects {font} {justify}) {more})")


def _text_box(tag: str, content: str, corner: tuple) -> str:
    x, y = corner
    return (f'(gr_text_box "{content}" (start {x} {y}) (end {x + 8} {y + 3}) (margins 0.5 0.5 0.5 0.5) (layer "F.SilkS") (uuid "{_uid(tag)}")'
            f" (effects {FONT}) (border no) (stroke (width 0.1) (type solid)))")


def _project(pcb: Path) -> Path:
    """A title block and project variables for the board."""
    root = write_layer.load(pcb)
    for old in [c for c in root.children if not c.is_atom and c.name == "title_block"]:
        root.remove(old)
    at = next(i for i, c in enumerate(root.children) if not c.is_atom and c.name == "layers")
    root.children.insert(at, parse_string(f'(title_block (rev "{REVISION}") (comment 1 "made ${{CURRENT_DATE}}"))'))
    write_layer.save(root, pcb)
    write_layer.save_project({"meta": {"version": 3}, "net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]},
                              "text_variables": {"BOARDREV": "X9 of the project", "FILEPATH": "x"}}, pcb.with_suffix(".kicad_pro"))
    return pcb


def _face(name: str) -> str:
    return f'(font (face "{name}") (size 1 1) (thickness 0.15))'


# each stands alone in its 60 mm cell; pcbnew gives its true bounds
SURE = {
    "title block": lambda x, y: _text("title block", "REV ${REVISION}", (x, y)),
    "project": lambda x, y: _text("project", "${BOARDREV}", (x, y, 30)),
    "reference form": lambda x, y: _text("reference form", "%R of %V", (x, y)),
    "truetype": lambda x, y: _text("truetype", "MMWW", (x, y), _face("DejaVu Sans")),
    "knockout": lambda x, y: _text("knockout", "REV ${REVISION}", (x, y), layer='"F.SilkS" knockout'),
    "no size": lambda x, y: _text("no size", "REV A", (x, y), "(font (thickness 0.15))"),
    "no font": lambda x, y: _text("no font", "REV A", (x, y), ""),
    "justified": lambda x, y: _text("justified", "${REVISION}", (x, y, 90), justify="(justify left top)"),
    "back": lambda x, y: _text("back", "${REVISION}", (x, y), layer='"B.SilkS"', justify="(justify left mirror)"),
    "tabs": lambda x, y: _text("tabs", "A\\tB\\tC\\tD\\tE", (x, y)),
    "separator": lambda x, y: _text("separator", "AAAAAAAA\u2028BBBBBBBB", (x, y)),
    "accents": lambda x, y: _text("accents", "ÅÄÖÜẤ", (x, y)),
    "bold face": lambda x, y: _text("bold face", "MMWWiill", (x, y), _face("DejaVu Sans").replace("(size", "(bold yes) (size")),
    "overflowing box": lambda x, y: _text_box("overflowing box", "REV A long text that does not fit in the box at all, never ever", (x - 4, y - 1.5)),
}
# name: (the text, a word of the reason)
UNSURE = {
    "date": (lambda x, y: _text("date", "${CURRENT_DATE}", (x, y)), "CURRENT_DATE"),
    "open": (lambda x, y: _text("open", "${NOPE}", (x, y, 90)), "NOPE"),
    "nested": (lambda x, y: _text("nested", "${COMMENT1}", (x, y)), "COMMENT1"),
    "expression": (lambda x, y: _text("expression", "@{1/3}", (x, y)), "expression"),
    "no such face": (lambda x, y: _text("no such face", "LOGO", (x, y), _face("No Such Face")), "No Such Face"),
    "made-up style": (lambda x, y: _text("made-up style", "LOGO", (x, y), _face("DejaVu Sans").replace("(size", "(italic yes) (bold yes) (size")), "in its style"),
    "built-in": (lambda x, y: _text("built-in", "${FILEPATH}", (x, y)), "FILEPATH"),
}
UNBOUNDED = {"box date": _text_box("box date", "${CURRENT_DATE}", (200, 400)), "words": _text("words", '@{\\"a\\"}', (0, 400)),
             "marker": _text("marker", "${DRC_ERROR x}", (60, 400))}


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    """(cells, what ``measure`` says, pcbnew's bounds) of one board with every form."""
    cells = {name: (60.0 * (i % 5), 60.0 * (i // 5)) for i, name in enumerate([*SURE, *UNSURE])}
    folder = tmp_path_factory.mktemp("texts")
    items = [make(*cells[name]) for name, make in {**SURE, **{k: v[0] for k, v in UNSURE.items()}}.items()]
    pcb = _project(pins._board(folder, "b", [*items, *UNBOUNDED.values()]))
    root = write_layer.load(pcb)
    nodes = [c for c in root.children if not c.is_atom and drawn_text.needs_plot(c)]
    assert len(nodes) == len(cells) + len(UNBOUNDED)
    drawn = oracle._run_pcbnew_script(oracle.kicad_python(), Path(__file__).with_name("_pcbnew_drawn_texts.py"), [pcb], folder)
    return cells, drawn_text.measure(root, pcb, nodes), {k: [v / 1e6 for v in b] for k, b in drawn.items()}


def test_the_area_is_what_kicad_draws(measured):
    cells, found, drawn = measured
    for name in SURE:
        x, y = cells[name]
        area = found.areas["B.SilkS" if name == "back" else "F.SilkS"].intersection(box(x - 30, y - 30, x + 30, y + 30))
        assert area.bounds == pytest.approx(drawn[_uid(name)], abs=0.02), name


def test_a_text_of_uncertain_length_has_its_line_and_its_reason(measured):
    cells, found, _ = measured
    lines = {str(u["node"].find_child("uuid").values[0]): u for u in found.unsure}
    assert set(lines) == {_uid(n) for n in UNSURE}
    for name, (_, word) in UNSURE.items():
        (x, y), line = cells[name], lines[_uid(name)]
        assert word in line["reason"], line["reason"]
        far, near = ((0, 500), (3, 0)) if name == "open" else ((500, 0), (0, 3))
        assert line["geom"].covers(box(x - 0.5, y - 0.5, x + 0.5, y + 0.5).union(box(x + far[0], y + far[1], x + far[0] + 0.1, y + far[1] + 0.1)))
        assert not line["geom"].intersects(box(x + near[0], y + near[1], x + near[0] + 1, y + near[1] + 1))


def test_a_text_without_a_bound_has_no_area(measured):
    _, found, _ = measured
    assert {str(u["node"].find_child("uuid").values[0]) for u in found.unmeasured} == {_uid(n) for n in UNBOUNDED}


def _measure(pcb: Path) -> drawn_text.Drawn:
    root = write_layer.load(pcb)
    return drawn_text.measure(root, pcb, [c for c in root.children if not c.is_atom and drawn_text.needs_plot(c)])


def test_a_substitute_kicad_reports_counts_whatever_fontconfig_says(tmp_path, monkeypatch):
    monkeypatch.setattr(drawn_text, "_not_proven", lambda node: "")
    [entry] = _measure(pins._board(tmp_path, "b", [_text("t", "A", (150, 90), _face("No Such Face"))])).unsure
    assert "substitute" in entry["reason"]


def test_a_face_is_not_proven_without_fontconfig(monkeypatch):
    node = parse_string(_text("t", "A", (150, 90), _face("DejaVu Sans")))
    assert drawn_text._not_proven(node) == ""
    monkeypatch.setattr(drawn_text.shutil, "which", lambda name: None)
    assert "the installed fonts cannot be read here" in drawn_text._not_proven(node)


def test_a_project_value_kicad_does_not_draw_is_not_believed(tmp_path, monkeypatch):
    """The control plot: KiCad fills in its own value although this module's list does not name the variable."""
    monkeypatch.setattr(drawn_text, "_ONE_LINE", set())
    pcb = pins._board(tmp_path, "b", [_text("t", "${FILEPATH}", (150, 90)), _text("ok", "${BOARDREV}", (150, 95))])
    write_layer.save_project({"meta": {"version": 3}, "text_variables": {"FILEPATH": "x", "BOARDREV": "X9"}}, pcb.with_suffix(".kicad_pro"))
    found = _measure(pcb)
    assert found.unsure == [] and ["FILEPATH" in u["reason"] for u in found.unmeasured] == [True]


def test_a_variable_is_measured_on_a_board_without_paste_layers(tmp_path):
    pcb = _project(pins._board(tmp_path, "b", [_text("t", "${REVISION}", (150, 90))]))
    root = write_layer.load(pcb)
    table = root.find_child("layers")
    for row in [r for r in table.children if not r.is_atom and str(r.values[0]).endswith(".Paste")]:
        table.remove(row)
    write_layer.save(root, pcb)
    found = _measure(pcb)
    assert found.unsure == found.unmeasured == [] and found.areas["F.SilkS"].bounds[2] > 158


def test_a_project_value_for_a_name_kicad_fills_in_itself_is_never_known(tmp_path):
    """The control cannot tell them apart on the day the project's date is today's."""
    pcb = tmp_path / "b.kicad_pcb"
    write_layer.save_project({"text_variables": {n: "x" for n in (*sorted(drawn_text._ONE_LINE), "MINE", "TITLE")}}, pcb.with_suffix(".kicad_pro"))
    known = drawn_text._known_values(parse_string('(kicad_pcb (title_block (title "T")))'), pcb)
    assert "CURRENT_DATE" not in known and "VCSHASH" not in known
    assert [known[n] for n in ("MINE", "TITLE", "FILENAME", "PROJECTNAME")] == ["x", "T", "b.kicad_pcb", "b"]


def test_the_lines_of_an_uncertain_text_are_counted_or_it_has_no_bound():
    def more(text: str, note: str = "one line", **known: str) -> int:
        root = parse_string(f'(kicad_pcb (footprint "T:X" (property "Reference" "J9") (property "Note" "{note}")))')
        return drawn_text._more_lines(text, root, known, {n for n, v in known.items() if "${" not in v})

    assert more("${J9:Note}") == more("${NOPE}") == more("${CURRENT_DATE}", "a\\nb") == 0
    assert more("${CURRENT_DATE} ${A}", A="x\ny\nz") == 2
    for text, note, known in (("${J9:Note}", "a\\nb", {}), ("${NOPE}", "@{1}", {}), ("${B}", "", {"A": "x\ny", "B": "${A}"})):
        with pytest.raises(ValueError, match="more than one line"):
            more(text, note, **known)
    high = [drawn_text._line(parse_string(_text("t", "A", (0, 0))), n).bounds[3] for n in (0, 2)]
    assert high[1] - high[0] == pytest.approx(3.4)


def test_an_old_lock_is_not_the_text():
    node = parse_string(f'(gr_text locked "${{NOPE}}" (at 0 0) (layer "F.SilkS") (effects {FONT}))')
    assert drawn_text.content(node) == "${NOPE}" and drawn_text.needs_plot(node)
    assert not drawn_text.needs_plot(parse_string(_text("p", "REV A", (0, 0))))


def test_a_plot_without_the_text_leaves_its_line_uncertain(tmp_path, monkeypatch):
    pcb = pins._board(tmp_path, "b", [_text("t", "A", (150, 90), _face("DejaVu Sans"))])
    monkeypatch.setattr(gerber_openings, "parse", lambda text: Polygon())
    found = _measure(pcb)
    assert ["shows nothing" in u["reason"] for u in found.unsure] == [True]


def test_an_expression_is_not_sized_by_its_characters():
    node = parse_string(f'(fp_text user "@{{1/3}}" (at 0 0 0) (layer "F.SilkS") (effects {FONT}))')
    with pytest.raises(ValueError, match="does not expand"):
        silk_overlap._text_outline(node, "R1")


# --- connector pin labels ------------------------------------------------------------------------------


def _plan(pcb: Path) -> dict:
    return cpl._plan(write_layer.load(pcb), pins._sch(), ["J9"], 0.15, 1.0, 0.15, pcb)


def _shapes(plan: dict) -> list:
    return [cpl._text_polygon(r["text"], tuple(r["at"]), 1.0, 0.15) for r in plan["labels"]]


def test_a_board_text_with_a_variable_no_longer_blocks_the_pin_labels(tmp_path, given):
    """The reported case, from the proposal to the written board."""
    pcb = _project(pins._board(tmp_path, "b", [pins._header(), _text("rev", "REV ${REVISION}", (147, 94.5))]))
    given(pins._sch())
    before = {f.name: f.read_bytes() for f in tmp_path.iterdir()}
    assert pins._propose(pcb)["status"] == "proposed" and {f.name: f.read_bytes() for f in tmp_path.iterdir()} == before
    done, written = pins._apply(pcb)
    assert len(done["labels"]) == 4 and done["not_labelled"] == []
    drawn = oracle._run_pcbnew_script(oracle.kicad_python(), Path(__file__).with_name("_pcbnew_drawn_texts.py"), [written], tmp_path)
    text = box(*(v / 1e6 for v in drawn[_uid("rev")]))
    assert text.bounds[2] - text.bounds[0] > 20 and all(s.distance(text) >= 0.15 - 1e-3 for s in _shapes(done))


def test_a_label_keeps_clear_of_text_that_overflows_its_box(tmp_path):
    """The frame is 3 mm high, the text KiCad draws in it about 12 mm."""
    pcb = pins._board(tmp_path, "b", [pins._header(), _text_box("tb", "REV A long text that does not fit in the box at all, never ever", (151, 86))])
    drawn = oracle._run_pcbnew_script(oracle.kicad_python(), Path(__file__).with_name("_pcbnew_drawn_texts.py"), [pcb], tmp_path)
    text = box(*(v / 1e6 for v in drawn[_uid("tb")]))
    plan = _plan(pcb)
    assert text.bounds[3] - text.bounds[1] > 10 and len(plan["labels"]) == 4
    assert all(s.distance(text) >= 0.15 - 1e-3 for s in _shapes(plan))


@pytest.mark.parametrize("content", ["${CURRENT_DATE}", "@{1/3}"])
def test_only_the_labels_in_the_line_of_an_uncertain_text_are_refused(tmp_path, content):
    pcb = pins._board(tmp_path, "b", [pins._header(), _text("date", content, (157, 86.54), "(font (size 0.5 0.5) (thickness 0.1))")])
    plan = _plan(pcb)
    assert sorted(r["pad"] for r in plan["labels"]) == ["1", "3", "4"]
    [left] = plan["not_labelled"]
    assert left["pad"] == "2" and content in left["reason"], left
    assert all(not s.intersects(box(136, 86, 161, 87)) for s in _shapes(plan))


def test_a_label_in_the_line_of_an_uncertain_text_stays(tmp_path):
    """Also a wrong one: nothing is known about its place, so it is neither moved nor removed."""
    pcb = pins._board(tmp_path, "b", [pins._header()])
    root = write_layer.load(pcb)
    cpl._apply(root, _plan(pcb), (0.15, 1.0, 0.15))
    label = next(n for n in cpl._owned(root).values() if cpl._label_text(n) == "D+")
    write_layer.set_string(label, 0, "OLD")
    y = float(label.find_child("at").values[1])
    root.append(parse_string(_text("date", "${CURRENT_DATE}", (157, y), "(font (size 0.5 0.5) (thickness 0.1))")))
    write_layer.save(root, pcb)
    plan = _plan(pcb)
    assert plan["removed"] == [] and "2" not in {r["pad"] for r in plan["labels"]}
    [why] = [r["reason"] for r in plan["not_labelled"] if r["pad"] == "2"]
    assert "stays, unchecked" in why and "'OLD'" in why and "CURRENT_DATE" in why


def _with_labels(tmp_path: Path, change) -> Path:
    pcb = pins._board(tmp_path, "b", [pins._header()])
    root = write_layer.load(pcb)
    cpl._apply(root, _plan(pcb), (0.15, 1.0, 0.15))
    change(root, {cpl._label_text(n): n for n in cpl._owned(root).values()})
    write_layer.save(root, pcb)
    return pcb


def test_a_label_is_not_removed_when_only_a_far_uncertain_line_takes_its_room(tmp_path):
    """The line lies more than 8 mm from the pad, but a long label reaches it."""
    def change(root, labels):
        write_layer.set_string(pins._pad(root, "2").find_child("pinfunction"), 0, "LONGNAME2")  # its label needs a new place
        root.append(parse_string(pins._block(137, 79, 146, 96)))
        root.append(parse_string(_text("date", "${CURRENT_DATE}", (158.8, 80, 90), "(font (size 0.5 0.5) (thickness 0.1))")))

    pcb = _with_labels(tmp_path, change)
    plan = cpl._plan(write_layer.load(pcb), pins._sch(names=["Pin_1", "LONGNAME2", "Pin_3", "Pin_4"]), ["J9"], 0.15, 1.0, 0.15, pcb)
    [why] = [r["reason"] for r in plan["not_labelled"] if r.get("pad") == "2"]
    assert plan["removed"] == [] and "stays, unchecked" in why and "CURRENT_DATE" in why


def test_a_label_that_stays_is_an_obstacle_and_the_reason_names_the_line_only_when_it_takes_the_room(tmp_path):
    """Pin 2's label stands beside pad 1, whose label is gone. With room but for the line it stays, and pad 1's keeps clear of
    it; with a name that fits nowhere it goes, as without the line."""
    def board(name: str, text: str, date: bool) -> dict:
        def change(root, labels):
            write_layer.set_string(pins._pad(root, "2").find_child("pinfunction"), 0, text)
            root.remove(labels["VBUS"])
            write_layer.set_number(labels["D+"].find_child("at"), 0, 151.305)
            write_layer.set_number(labels["D+"].find_child("at"), 1, 84.0)
            root.append(parse_string(pins._block(137, 79, 146, 96)))
            if date:
                root.append(parse_string(_text("date", "${CURRENT_DATE}", (158.8, 80, 90), "(font (size 0.5 0.5) (thickness 0.1))")))

        folder = tmp_path / name
        folder.mkdir()
        pcb = _with_labels(folder, change)
        return cpl._plan(write_layer.load(pcb), pins._sch(names=["Pin_1", text, "Pin_3", "Pin_4"]), ["J9"], 0.15, 1.0, 0.15, pcb)

    stays = cpl._text_polygon("D+", (151.305, 84.0, 0.0), 1.0, 0.15)
    plan = board("room", "LONGNAME2", True)
    [why] = [r["reason"] for r in plan["not_labelled"] if r.get("pad") == "2"]
    assert plan["removed"] == [] and "stays, unchecked" in why and "CURRENT_DATE" in why
    assert all(s.distance(stays) >= 0.15 for s in _shapes(plan))
    for date in (True, False):
        plan = board(f"none{date}", "LONGNAMETHATNEVERFITS", date)
        [why] = [r["reason"] for r in plan["not_labelled"] if r.get("pad") == "2"]
        assert [r["text"] for r in plan["removed"]] == ["D+"] and why.endswith("next to the pad on F.SilkS")


def _stands_at(label, x: float, y: float) -> None:
    write_layer.set_number(label.find_child("at"), 0, x)
    write_layer.set_number(label.find_child("at"), 1, y)


_DATE = "(font (size 0.5 0.5) (thickness 0.1))"


def test_a_label_with_a_new_text_keeps_clear_of_a_later_pins_label_that_stays(tmp_path):
    """Pin 1's label would fit its longer text at its old place, but for pin 2's, which stays."""
    def change(root, labels):
        write_layer.set_string(labels["VBUS"], 0, "V")
        _stands_at(labels["VBUS"], 153.0, 84.0)
        _stands_at(labels["D+"], 155.4, 84.0)
        for number, name in (("1", "VBUSX"), ("2", "LONGNAME2")):
            write_layer.set_string(pins._pad(root, number).find_child("pinfunction"), 0, name)
        root.append(parse_string(pins._block(137, 79, 146, 96)))
        root.append(parse_string(_text("date", "${CURRENT_DATE}", (158.8, 80, 90), _DATE)))

    pcb = _with_labels(tmp_path, change)
    plan = cpl._plan(write_layer.load(pcb), pins._sch(names=["VBUSX", "LONGNAME2", "Pin_3", "Pin_4"]), ["J9"], 0.15, 1.0, 0.15, pcb)
    assert plan["removed"] == [] and "2" in {r.get("pad") for r in plan["not_labelled"]}
    stays = cpl._text_polygon("D+", (155.4, 84.0, 0.0), 1.0, 0.15)
    assert all(s.distance(stays) >= 0.15 for s in _shapes(plan))


def _beside_a_line(tmp_path: Path, names: list[str], change) -> dict:
    """The plan of J9 with labels, silk to its left and a line of uncertain length 10.8 mm to its right."""
    def all_changes(root, labels):
        for i, name in enumerate(names):
            write_layer.set_string(pins._pad(root, str(i + 1)).find_child("pinfunction"), 0, name)
        root.append(parse_string(pins._block(137, 79, 146, 96)))
        root.append(parse_string(_text("date", "${CURRENT_DATE}", (158.8, 80, 90), _DATE)))
        change(root, labels)

    pcb = _with_labels(tmp_path, all_changes)
    return cpl._plan(write_layer.load(pcb), pins._sch(names=names), ["J9"], 0.15, 1.0, 0.15, pcb)


@pytest.mark.parametrize("in_line", [False, True])
def test_a_label_that_is_right_keeps_its_place_beside_one_that_stays(tmp_path, in_line):
    """The other one stays for want of room, or because it stands in the line; its pin comes before or after."""
    def change(root, labels):
        if in_line:
            write_layer.set_string(labels["VBUS"], 0, "WIDEWIDEWIDE")
            _stands_at(labels["VBUS"], 156.5, 86.54)
        else:
            _stands_at(labels["D+"], 154.0, 84.0)

    plan = _beside_a_line(tmp_path, ["Pin_1", "Pin_2" if in_line else "LONGNAME2", "Pin_3", "Pin_4"], change)
    assert plan["removed"] == [] and [r["pad"] for r in plan["not_labelled"]] == ["1" if in_line else "2"]
    assert [r["action"] for r in plan["labels"]] == ["kept"] * 3


def test_a_label_with_a_new_text_keeps_clear_of_a_later_one_that_stands_in_the_line(tmp_path):
    """Pin 1's longer text would fit at its old place but for pin 2's label, which stands in the line and stays."""
    def change(root, labels):
        write_layer.set_string(labels["VBUS"], 0, "V")
        _stands_at(labels["VBUS"], 152.6, 84.0)
        _stands_at(labels["D+"], 156.5, 84.0)
        write_layer.set_string(labels["D+"], 0, "OLDOLD")

    plan = _beside_a_line(tmp_path, ["VBUSX", "Pin_2", "Pin_3", "Pin_4"], change)
    assert plan["removed"] == [] and "stands in the line" in next(r["reason"] for r in plan["not_labelled"] if r["pad"] == "2")
    stays = cpl._text_polygon("OLDOLD", (156.5, 84.0, 0.0), 1.0, 0.15)
    assert all(s.distance(stays) >= 0.15 for s in _shapes(plan))


def test_a_label_whose_only_room_is_where_it_stands_is_not_removed_because_of_a_line(tmp_path):
    """The reviewer's board: pin 1's new name fits only where its label was moved by hand, and pin 2's, in the line, touches it there."""
    def change(root, labels):
        write_layer.set_string(labels["VBUS"], 0, "AB")
        _stands_at(labels["VBUS"], 151.9, 81.2)
        _stands_at(labels["D+"], 157.4, 81.2)
        root.append(parse_string(pins._block(153, 83.4, 156, 84.6)))

    plan = _beside_a_line(tmp_path, ["LONGNAME1", "Pin_2", "Pin_3", "Pin_4"], change)
    [why] = [r["reason"] for r in plan["not_labelled"] if r["pad"] == "1"]
    assert plan["removed"] == [] and "stays, unchecked" in why and "CURRENT_DATE" in why


def test_a_label_that_moves_away_leaves_its_place_to_another_pin(tmp_path):
    def change(root, labels):
        _stands_at(labels["VBUS"], 152.2, 86.54)  # in the row of pin 2, the only place for its long name
        root.remove(labels["D+"])

    plan = _beside_a_line(tmp_path, ["Pin_1", "MIDDLE", "Pin_3", "Pin_4"], change)
    assert plan["not_labelled"] == [] and {r["pad"]: r["action"] for r in plan["labels"]} == {"1": "updated", "2": "new", "3": "kept", "4": "kept"}


def test_a_place_that_a_locked_label_takes_is_no_room(tmp_path):
    def change(root, labels):
        _stands_at(labels["D+"], 151.3, 81.5)
        _stands_at(labels["D-"], 152.0, 86.54)
        labels["D-"].append(parse_string("(locked yes)"))

    plan = _beside_a_line(tmp_path, ["Pin_1", "LONGNAME2", "Pin_3", "Pin_4"], change)
    [why] = [r["reason"] for r in plan["not_labelled"] if r["pad"] == "2"]
    assert [r["text"] for r in plan["removed"]] == ["D+"] and why.endswith("next to the pad on F.SilkS")


def test_the_reason_does_not_claim_that_a_far_line_moved_the_other_labels(tmp_path):
    """The label of J8 takes the only place of pin 2's long name, with or without the text at the lower edge."""
    root = write_layer.load(pins._board(tmp_path, "b", [pins._header(at=(139, 84, 0)), pins._header("J8", (154.6, 86.54, 0), nets=["SIGN"])]))
    cpl._apply(root, cpl._plan(root, pins._sch(), ["J9"], 0.15, 1.0, 0.15), (0.15, 1.0, 0.15))
    write_layer.set_string(pins._pad(root, "2").find_child("pinfunction"), 0, "LONGNAME2")
    for x0, y0, x1, y1 in ((151, 79, 160, 84.6), (151, 88.5, 160, 96)):
        root.append(parse_string(pins._block(x0, y0, x1, y1)))
    root.append(parse_string(_text("date", "${CURRENT_DATE}", (150, 99.3), "(font (size 0.2 0.2) (thickness 0.05))")))
    pcb = tmp_path / "c.kicad_pcb"
    write_layer.save(root, pcb)
    names = ["Pin_1", "LONGNAME2", "Pin_3", "Pin_4"]
    sch = {k: {**pins._sch(names=names)[k], **pins._sch(["SIGN"], ref="J8")[k]} for k in pins._sch()}
    plan = cpl._plan(write_layer.load(pcb), sch, ["J*"], 0.15, 1.0, 0.15, pcb)
    [why] = [r["reason"] for r in plan["not_labelled"]]
    assert "other labels take it" in why and "may limit" in why and "not free" not in why


def test_the_plan_of_the_written_board_changes_nothing(tmp_path):
    """Two lines push the label of J8 to where the long name of J9's pin 2 would go; that pin's label stays in both plans."""
    names = ["Pin_1", "LONGNAME2", "Pin_3", "Pin_4"]
    sch = {k: {**pins._sch(names=names)[k], **pins._sch(["SIGN"], ref="J8")[k]} for k in pins._sch()}
    folder = tmp_path / "in"
    folder.mkdir()
    pcb = pins._board(folder, "b", [pins._header(at=(139, 84, 0)), pins._header("J8", (153.7, 86.54, 0), nets=["SIGN"])])
    root = write_layer.load(pcb)
    cpl._apply(root, cpl._plan(root, pins._sch(), ["J9"], 0.15, 1.0, 0.15, pcb), (0.15, 1.0, 0.15))
    write_layer.set_string(pins._pad(root, "2").find_child("pinfunction"), 0, "LONGNAME2")
    for x0, y0, x1, y1 in ((151, 79, 157, 84.6), (151, 88.5, 157, 96)):
        root.append(parse_string(pins._block(x0, y0, x1, y1)))
    for i, x in enumerate((146.2, 157.9)):
        root.append(parse_string(_text(f"date{i}", "${CURRENT_DATE}", (x, 80, 90), "(font (size 0.2 0.2) (thickness 0.05))")))
    write_layer.save(root, pcb)
    first = cpl._plan(write_layer.load(pcb), sch, ["J*"], 0.15, 1.0, 0.15, pcb)
    root = write_layer.load(pcb)
    cpl._apply(root, first, (0.15, 1.0, 0.15))
    write_layer.save(root, pcb)
    again = cpl._plan(write_layer.load(pcb), sch, ["J*"], 0.15, 1.0, 0.15, pcb)
    assert "SIGN" in [r["text"] for r in first["labels"]] and first["removed"] == [], first
    assert "2" in [r.get("pad") for r in first["not_labelled"] if r["reference"] == "J9"]
    assert not cpl._changes(again), again


def test_a_locked_label_in_a_face_that_is_not_installed_blocks_its_side(tmp_path):
    def change(root, labels):
        labels["VBUS"].find_child("effects").find_child("font").append(parse_string('(face "No Such Face")'))
        labels["VBUS"].append(parse_string("(locked yes)"))
        root.remove(labels["D+"])

    plan = _plan(_with_labels(tmp_path, change))
    assert plan["labels"] == [] and all("not fully measured" in r["reason"] for r in plan["not_labelled"])


def test_a_side_whose_text_kicad_cannot_plot_stays_refused(tmp_path, monkeypatch):
    def fail(*args):
        raise kicad_cli.KicadCliError("no plot")

    monkeypatch.setattr(kicad_cli, "export_gerber_layers", fail)
    plan = _plan(pins._board(tmp_path, "b", [pins._header(), _text("rev", "${REVISION}", (157, 95))]))
    assert plan["labels"] == [] and len(plan["not_labelled"]) == 4
    assert "not fully measured" in plan["not_labelled"][0]["reason"] and "no plot" in plan["not_labelled"][0]["reason"]


# --- reference text --------------------------------------------------------------------------------------


def test_a_reference_text_keeps_clear_of_a_plotted_text_and_of_an_uncertain_line(tmp_path):
    pcb = _project(refs._board(tmp_path, "b", [
        refs._fp("R9", (148, 90, 0)), refs._fp("R8", (141, 82, 0), text_at=(0, 2)),
        _text("rev", "${REVISION}", (148, 88)), _text("date", "${CURRENT_DATE}", (157, 84), "(font (size 0.5 0.5) (thickness 0.1))")]))
    result = rtp.propose_reference_text_placement(pcb, ["R9", "R8"], output_dir=refs._out(tmp_path))
    assert [m["reference"] for m in result["moved"]] == ["R9"], result
    [stays] = result["not_placed"]
    assert stays["reference"] == "R8" and "CURRENT_DATE" in stays["reason"]
    assert [(n["uuid"], n["layer"]) for n in result["not_measured"]] == [(_uid("date"), "F.SilkS")]
    x, y = result["moved"][0]["after"]
    moved = box(148 + x - 0.95, 90 + y - 0.7, 148 + x + 0.95, 90 + y + 0.7)
    root = write_layer.load(pcb)
    text = drawn_text.measure(root, pcb, [c for c in root.children if not c.is_atom and c.name == "gr_text" and drawn_text.content(c) == "${REVISION}"])
    assert moved.distance(text.areas["F.SilkS"]) >= 0.1 and not moved.intersects(box(136, 83.5, 161, 84.5))


def test_a_text_box_of_uncertain_length_refuses_every_reference_text_of_its_layer(tmp_path):
    pcb = refs._board(tmp_path, "b", [refs._fp("R9", (148, 90, 0)), _text_box("tb", "${CURRENT_DATE}", (137, 93))])
    result = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=refs._out(tmp_path))
    assert result["moved"] == [] and [n["reference"] for n in result["not_placed"]] == ["R9"]
    assert "F.SilkS is not fully measured" in result["not_placed"][0]["reason"] and "CURRENT_DATE" in result["not_placed"][0]["reason"]


def test_no_reference_text_is_moved_into_the_line_of_an_uncertain_text(tmp_path):
    line = box(136, 86.8, 161, 88.2)
    for name, more in (("free", []), ("date", [_text("date", "${CURRENT_DATE}", (158, 87.5), "(font (size 0.3 0.3) (thickness 0.05))")])):
        pcb = refs._board(tmp_path, name, [refs._fp("R9", (148, 90, 0)), *more])
        [move] = rtp.propose_reference_text_placement(pcb, ["R9"], output_dir=refs._out(tmp_path))["moved"]
        x, y = move["after"]
        assert box(147.1 + x, 89.4 + y, 148.9 + x, 90.6 + y).intersects(line) == (name == "free"), move
