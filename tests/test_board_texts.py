"""Issue 694: propose/confirm_board_texts adds, changes, moves and deletes the free texts of a board.

The boards are the simple_led fixture's outline (136..161 x 77.5..97.5) with the items of a test on it. What a text covers is
checked against real plots, and what was written against KiCad's own re-save of the revision.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import board_texts as bt
from boardproof import drawn_text, kicad_cli, raw_geometry, write_layer
from tests.test_connector_pin_labels import _board as _bare_board
from tests.test_silk_overlap import FIXTURE, _uid


def _silk(name: str, x: float, y: float, text: str = "LABEL", layer: str = "F.SilkS", extra: str = "", angle: float = 0, font: str = "") -> str:
    return (f'(gr_text "{text}" (at {x} {y} {angle}) (layer "{layer}") (uuid "{_uid(name)}")'
            f" (effects (font {font} (size 1 1) (thickness 0.15)){extra}))")  # fmt: skip


def _part(ref: str, x: float, y: float, body: str) -> str:
    return (f'(footprint "T:{ref}" (layer "F.Cu") (uuid "{_uid(ref)}") (at {x} {y}) (property "Reference" "{ref}" (at 0 0 0) (layer "F.Fab")'
            f' (uuid "{_uid(ref + "/r")}") (effects (font (size 1 1) (thickness 0.15)))) {body})')  # fmt: skip


def _pad(ref: str, layers: str = '"F.Cu" "F.Mask"') -> str:
    return f'(pad "1" smd rect (at 0 0) (size 2 1) (layers {layers}) (uuid "{_uid(ref + "/p")}"))'


def _board(tmp_path: Path, items: list[str], name: str = "b") -> Path:
    (tmp_path / "p").mkdir(exist_ok=True)
    pcb = _bare_board(tmp_path / "p", name, items)
    root = write_layer.load(pcb)
    root.find_child("layers").append(parse_string('(40 "Dwgs.User" user "User.Drawings")'))
    write_layer.save(root, pcb)
    shutil.copy(FIXTURE.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_pro"))
    return pcb


def _out(pcb: Path, name: str = "out") -> Path:
    return pcb.parent.parent / name


def _propose(pcb: Path, *items: dict, **kw) -> dict:
    return bt.propose_board_texts(pcb, list(items), _out(pcb), **kw)


def _add(text: str, x: float, y: float, layer: str = "F.SilkS", **kw) -> dict:
    return {"action": "add", "text": text, "x": x, "y": y, "layer": layer, **kw}


def _texts(pcb: Path) -> dict[str, str]:
    return {raw_geometry.direct_uuid(c): write_layer.serialise(c, compact=True) for c in write_layer.load(pcb).children if not c.is_atom and c.name == "gr_text"}


def _kinds(entry: dict) -> set[str]:
    return {c["kind"] for c in entry["covers"]}


@pytest.fixture
def no_judge(monkeypatch):
    monkeypatch.setattr(bt, "_judge", lambda *a: {"wrong": [], "drc": {"new": [], "others_new": [], "others_gone": []}})


@pytest.fixture
def no_checks(monkeypatch):
    """KiCad's DRC, reading and plot answer "nothing" at once: for tests of something else."""
    drc = {k: [] for k in ("new", "gone", "on_these_texts", "others_new", "others_gone", "not_compared")}
    monkeypatch.setattr(bt, "_judge", lambda *a: {"wrong": [], "drc": drc})
    monkeypatch.setattr(bt, "_coverage", lambda *a: {})


def _reasons(result: dict) -> str:
    return " | ".join(p["reason"] for p in result["problems"])


# --- the four actions, end to end -------------------------------------------------------------------


def test_add_change_move_and_delete_write_exactly_the_proposal_as_kicad_reads_it(tmp_path):
    left = "(justify left bottom mirror)"
    pcb = _board(tmp_path, [
        _silk("model", 145, 80, "OLD", "B.SilkS", left, 90), _silk("moved", 150, 85, "${TITLE} v1"), _silk("changed", 140, 90),
        _silk("gone", 155, 95), _silk("stays", 158, 80, "KEEP"),
    ])  # fmt: skip
    source, before = pcb.read_bytes(), _texts(pcb)
    found = _propose(
        pcb, {"action": "add", "text": "NEW ${REVISION}", "x": 148.1234567, "y": 82, "like": _uid("model")},
        {"action": "move", "uuid": _uid("moved"), "x": 151.5, "y": 86.25, "rotation_deg": -45},
        {"action": "change", "uuid": _uid("changed"), "text": "B side", "layer": "B.SilkS", "height_mm": 1.5, "thickness_mm": 0.2, "justify": ["right"]},
        {"action": "delete", "uuid": _uid("gone")},
    )  # fmt: skip
    assert found["status"] == "proposed", found
    assert [t["action"] for t in found["texts"]] == ["add", "move", "change", "delete"]
    assert found["texts"][0]["text_variable"] == found["texts"][1]["text_variable"] == "written as it is, not resolved"
    assert any(n.startswith("mirrored is now true") for n in found["texts"][2]["notes"])
    assert pcb.read_bytes() == source and not _out(pcb).exists()

    done = bt.confirm_board_texts(pcb, found["revision_token"])
    assert done["status"] == "applied", done
    new, after = Path(done["output_pcb"]), found["texts"][0]["uuid"]
    assert pcb.read_bytes() == source
    texts = _texts(new)
    assert set(texts) == (set(before) - {_uid("gone")}) | {after}
    assert texts[_uid("stays")] == before[_uid("stays")] and texts[_uid("model")] == before[_uid("model")]
    assert texts[_uid("moved")] == before[_uid("moved")].replace("(at 150 85 0)", "(at 151.5 86.25 -45)")

    kicad = tmp_path / "read.kicad_pcb"  # the oracle: KiCad's own re-save
    shutil.copy(new, kicad)
    kicad_cli.resave(kicad)
    read = _texts(kicad)
    assert read[after] == (f'(gr_text "NEW ${{REVISION}}" (at 148.123457 82 90) (layer "B.SilkS") (uuid "{after}") '
                           "(effects (font (size 1 1) (thickness 0.15)) (justify left bottom mirror)))")  # fmt: skip
    assert "${TITLE} v1" in read[_uid("moved")] and "(at 151.5 86.25 -45)" in read[_uid("moved")]
    assert '"B side" (at 140 90 0) (layer "B.SilkS")' in read[_uid("changed")]
    assert "(size 1.5 1.5) (thickness 0.2)) (justify right mirror)" in read[_uid("changed")]
    assert bt.confirm_board_texts(pcb, found["revision_token"])["reason"].startswith(bt.checkpoint.NO_PROPOSAL)


def test_the_confirm_refuses_a_board_that_changed(tmp_path, no_checks):
    pcb = _board(tmp_path, [_silk("a", 145, 80), _silk("b", 150, 90)])
    found = _propose(pcb, {"action": "move", "uuid": _uid("a"), "x": 146, "y": 81})
    root = write_layer.load(pcb)
    write_layer.set_number(next(c for c in root.children if not c.is_atom and c.name == "gr_text").find_child("at"), 0, 147)
    write_layer.save(root, pcb)
    refused = bt.confirm_board_texts(pcb, found["revision_token"])
    assert (refused["status"], refused["reason"]) == ("error", bt._DRIFT) and not _out(pcb).exists()


# --- what a text covers, and what the DRC says ------------------------------------------------------


def _at(item: str, x: float, y: float) -> str:
    """``item``, written round (145, 80), at (x, y): moved through the parsed tree."""
    node = parse_string(item)
    for part in node.iter_all() if node.name != "footprint" else [node.find_child("at")]:
        if not part.is_atom and part.name in ("at", "xy", "start", "end"):
            write_layer.set_number(part, 0, part.values[0] + x - 145)
            write_layer.set_number(part, 1, part.values[1] + y - 80)
    return write_layer.serialise(node, compact=True)


_OVER = {
    "silkscreen": f'(gr_line (start 143 80) (end 147 80) (stroke (width 0.1) (type solid)) (layer "F.SilkS") (uuid "{_uid("line")}"))',
    "unnamed": f'(dimension (type aligned) (layer "F.SilkS") (uuid "{_uid("dim")}") (pts (xy 143 80) (xy 147 80)) (height 0)'
               ' (format (prefix "") (suffix "") (units 3) (units_format 1) (precision 4)) (style (thickness 0.1) (arrow_length 1) (text_position_mode 0)'
               ' (extension_height 0.5) (extension_offset 0.5) keep_text_aligned) (gr_text "4 mm" (at 145 79 0) (layer "F.SilkS")'
               f' (uuid "{_uid("dim/t")}") (effects (font (size 1 1) (thickness 0.15)))))',
    "variable": _silk("var", 145, 80, "${PROJECTNAME}"),
    "opening": '(via (at 145 80) (size 1.2) (drill 0.5) (layers "F.Cu" "B.Cu") (tenting (front no) (back no)) (net "GND") '
               f'(uuid "{_uid("via")}"))',
    "pad": _part("U1", 145, 80, _pad("U1")),
    "covered pad": _part("U2", 145, 80, _pad("U2", '"F.Cu"')),
    "courtyard": _part("U3", 145, 80, '(fp_rect (start -3 -2) (end 3 2) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") '
                                      f'(uuid "{_uid("yard")}"))'),
}  # fmt: skip


def test_the_proposal_lists_what_each_text_covers_by_name(tmp_path):
    spots = {"silkscreen": (142, 80), "unnamed": (142, 85), "variable": (152, 80), "opening": (142, 90), "pad": (150, 90), "covered pad": (150, 95), "courtyard": (156, 85)}
    pcb = _board(tmp_path, [_at(_OVER[case], *spot) for case, spot in spots.items()])
    found = _propose(pcb, *(_add("LB", *spot) for spot in spots.values()), _add("AB", 136, 94), _add("AB", 120, 80), _add("CD", 136, 95),
                     _add("AB", 150, 90, "B.SilkS"), _add("AB", 150, 90, "Dwgs.User"),
                     _add("LLLLLLLL", 147, 95, rotation_deg=90, justify=["left"]), _add("LLLL", 157, 93, rotation_deg=45))  # fmt: skip
    assert found["status"] == "proposed", found
    got = dict(zip([*spots, "edge", "outside", "second", "back", "user", "up", "turned"], found["texts"], strict=True))

    assert [(c["kind"], c["uuid"]) for c in got["silkscreen"]["covers"]] == [("silkscreen", _uid("line"))]
    assert [(c["kind"], c["text"]) for c in got["variable"]["covers"]] == [("silkscreen", "${PROJECTNAME}")]
    assert [(c["kind"], c["uuid"]) for c in got["opening"]["covers"]] == [("mask_opening", _uid("via"))]
    assert [(c["kind"], c["reference"], c["pad"]) for c in got["pad"]["covers"]] == [("mask_opening", "U1", "1"), ("pad", "U1", "1")]
    assert [(c["kind"], c["reference"]) for c in got["covered pad"]["covers"]] == [("pad", "U2")]
    assert [(c["kind"], c["reference"]) for c in got["courtyard"]["covers"]] == [("courtyard", "U3")]
    # drawn by KiCad, not measured here: listed without a name, and named as not checked
    assert [(c["kind"], c["item"]) for c in got["unnamed"]["covers"]] == [("silkscreen", None)] and "dimension" in got["unnamed"]["not_checked"][0]
    assert got["edge"]["covers"][0]["text"] == "CD" and got["second"]["covers"][0]["text"] == "AB"
    assert got["edge"]["covers"][1:] == [{"kind": "board_edge", "layer": "Edge.Cuts", "outside": "partly"}]
    assert got["outside"]["covers"] == [{"kind": "board_edge", "layer": "Edge.Cuts", "outside": "wholly"}]
    assert got["outside"]["uuid"] not in str(found["drc"]["on_these_texts"])  # the DRC is silent there
    assert got["back"]["covers"] == [] and got["back"]["after"]["mirrored"] is True
    assert _kinds(got["user"]) == {"mask_opening", "pad", "silkscreen"}  # a layer without a side: both sides, the texts of the call too

    # the box is turned with the text and follows its anchor
    (x0, x1), (y0, y1) = [(min(p[k] for p in got["up"]["box"]), max(p[k] for p in got["up"]["box"])) for k in (0, 1)]
    assert 146 < x0 < x1 < 148 and y1 == pytest.approx(95, abs=0.3) and y0 < 90  # reads upwards from its anchor
    (ax, ay), (bx, by), (cx, cy) = got["turned"]["box"][:3]
    short, long = sorted((((ax - bx) ** 2 + (ay - by) ** 2) ** 0.5, ((bx - cx) ** 2 + (by - cy) ** 2) ** 0.5))
    assert long > 2.5 and short < 1.3


def test_what_cannot_be_read_is_not_checked_never_free(tmp_path, monkeypatch):
    pcb = _board(tmp_path, [_OVER["silkscreen"], _silk("date", 140, 85, "${CURRENT_DATE}")])
    in_line, dated = _propose(pcb, _add("LABEL", 155, 85), _add("${CURRENT_DATE}", 145, 92))["texts"]
    assert in_line["covers"] == [] and "length can differ on another machine" in in_line["not_checked"][0]
    assert "is listed as KiCad draws it here" in dated["not_checked"][0]

    monkeypatch.setattr(bt, "_judge", lambda *a: {"wrong": [], "drc": {"new": [], "others_new": [], "others_gone": []}})
    monkeypatch.setattr(bt.gerber_openings, "read_openings", lambda *a: (_ for _ in ()).throw(kicad_cli.KicadCliError("no plot")))
    monkeypatch.setattr(bt.copper_edge, "_board_area", lambda root: (_ for _ in ()).throw(ValueError("open")))
    blind = _propose(pcb, _add("LABEL", 145, 80))["texts"][0]
    assert _kinds(blind) == {"silkscreen"}  # from the file alone
    assert [n.split(":")[0] for n in blind["not_checked"]] == ["silkscreen on F.SilkS", "mask_opening on F.Mask", "board edge"]
    monkeypatch.setattr(bt.drawn_text, "measure", lambda root, pcb, nodes: drawn_text.Drawn(unmeasured=[{"node": n, "reason": "no plot"} for n in nodes]))
    unknown = _propose(pcb, _add("LABEL", 145, 80))["texts"][0]
    assert unknown["covers"] == [] and "nothing under this text was checked" in unknown["not_checked"][0]


def test_the_drc_is_shown_before_and_after(tmp_path):
    pcb = _board(tmp_path, [_silk("a", 145, 80), _silk("b", 146, 80), _silk("c", 150, 90)])
    drc = _propose(pcb, {"action": "move", "uuid": _uid("a"), "x": 151, "y": 90})["drc"]
    assert drc["before"]["silk_overlap"] == drc["after"]["silk_overlap"] == 1
    assert [{i["uuid"] for i in f["items"]} for f in drc["new"]] == [{_uid("a"), _uid("c")}] == [{i["uuid"] for i in f["items"]} for f in drc["on_these_texts"]]
    assert [{i["uuid"] for i in f["items"]} for f in drc["gone"]] == [{_uid("a"), _uid("b")}]
    assert [n.split(":")[0] for n in drc["not_compared"]] == ["unconnected_items"]


def test_the_confirm_takes_the_shown_findings_and_no_more():
    def f(kind: str, *uids: str) -> dict:
        return {"type": kind, "severity": "error", "items": [{"uuid": u} for u in uids]}

    def run(new=(), others=(), gone=()) -> dict:
        return {"new": list(new), "others_new": list(others), "others_gone": list(gone)}

    a, b, edge = f("silk_overlap", "t", "a"), f("silk_overlap", "t", "b"), f("copper_edge_clearance", "p", "q")
    assert bt._more(run([a]), run([a])) == [] and bt._more(run([a, b]), run([a])) == [b] and bt._more(run([a, a]), run([a])) == [a]
    assert bt._more(run(others=[edge], gone=[f("copper_edge_clearance", "p", "r")]), run()) == []  # another partner, not another fault
    assert bt._more(run(others=[edge]), run()) == [edge] and bt._more(run(others=[edge]), run(others=[edge])) == []


def _report(found: list[dict]) -> dict:
    return {"violations": found, "unconnected_items": [], "ignored_checks": []}


def test_a_drc_that_did_not_run_or_was_cut_off_is_never_clean(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_coverage", lambda *a: {})
    monkeypatch.setattr(bt, "_misread", lambda *a: [])
    monkeypatch.setattr(bt, "_as_read", lambda path: {})
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    ask = {"action": "move", "uuid": _uid("a"), "x": 151, "y": 90}
    for bad in (lambda p: (_ for _ in ()).throw(kicad_cli.KicadCliError("crashed")), *(lambda p, gone=gone: {k: v for k, v in _report([]).items() if k != gone} for gone in _report([]))):
        monkeypatch.setattr(kicad_cli, "run_drc", bad)
        broken = _propose(pcb, ask)
        assert broken["status"] == "incomplete" and "revision_token" not in broken, broken
    one = {"type": "silk_overlap", "severity": "warning", "description": "x", "items": [{"uuid": _uid("z"), "description": "z", "pos": {"x": 1, "y": 1}}]}
    monkeypatch.setattr(kicad_cli, "run_drc", lambda p: _report([one] * 199))
    cut = _propose(pcb, ask)
    assert cut["status"] == "proposed" and cut["drc"]["not_compared"][0].startswith("silk_overlap: KiCad stops listing at 199")
    monkeypatch.setattr(kicad_cli, "run_drc", lambda p: _report([{**one, "type": "clearance", "severity": "error"}] * 499))
    assert _propose(pcb, ask)["status"] == "incomplete"


# --- refusals ---------------------------------------------------------------------------------------


def test_every_impossible_item_is_named_and_refuses_the_call(tmp_path, no_checks):
    pcb = _board(tmp_path, [
        _silk("ok", 145, 80), _silk("copper", 150, 80, layer="F.Cu"), _silk("locked", 150, 85).replace("(uuid", "(locked yes) (uuid"),
        _silk("member", 150, 90), f'(group "G" (uuid "{_uid("g")}") (members "{_uid("member")}"))', _part("U1", 140, 90, ""),
        _silk("twin", 155, 90), _silk("twin", 155, 95),
    ])  # fmt: skip
    ok = _uid("ok")
    items = {
        "is a copper layer": [_add("X", 150, 90, "F.Cu"), {"action": "change", "uuid": ok, "layer": "B.Cu"},
                              *({"action": a, "uuid": _uid("copper"), **more} for a, more in (("move", {"x": 1, "y": 1}), ("delete", {}), ("change", {"layer": "F.SilkS"}))),
                              {"action": "add", "text": "X", "x": 150, "y": 90, "like": _uid("copper")}],
        "part of the board outline": [_add("X", 150, 90, "Edge.Cuts")],
        "has no layer": [_add("X", 150, 90, "F.Silkscreen")],
        "is locked": [{"action": "move", "uuid": _uid("locked"), "x": 1, "y": 1}, {"action": "delete", "uuid": _uid("locked")}],
        "member of the group 'G'": [{"action": "delete", "uuid": _uid("member")}],
        "not a free text": [{"action": "delete", "uuid": _uid("U1/r")}],
        "no item of the board": [{"action": "delete", "uuid": _uid("nobody")}],
        "several items": [{"action": "delete", "uuid": _uid("twin")}],
        "needs a layer": [{"action": "add", "text": "X", "x": 1, "y": 1}],
        "name it so": [{"action": "delete", "uuid": ok.upper()}],
        "within 1500 mm": [_add("X", 2147, 1)],
        "visible character": [_add(" \n", 1, 1)],
        "finite number": [_add("X", float("nan"), 1), _add("X", True, 1)],
        "does not take size": [_add("X", 1, 1, size=2), _add("X", 1, 1, size=None)],
        "unknown key 'heigth_mm' (did you mean 'height_mm'?)": [_add("X", 1, 1, heigth_mm=2), {"action": "change", "uuid": ok, "heigth_mm": None}],
        "(it takes uuid); unknown key 'txt'": [{"action": "delete", "uuid": ok, "txt": "X"}],
        "does not take like": [{"action": "change", "uuid": ok, "like": ok}],
        "0.001 to 250": [_add("X", 1, 1, height_mm=251)],
        "above 0": [_add("X", 1, 1, thickness_mm=0)],
        "justify must be": [_add("X", 1, 1, justify=["left", "right"]), _add("X", 1, 1, justify=["mirror"])],
        "action must be": [{"action": "flip", "uuid": ok}],
        "nothing to change": [{"action": "change", "uuid": ok}],
        "named twice": [{"action": "move", "uuid": ok, "x": 1, "y": 1}, {"action": "delete", "uuid": ok}],
    }  # fmt: skip
    asked = [(why, item) for why, group in items.items() for item in group]
    refused = _propose(pcb, *(item for _, item in asked))
    assert refused["status"] == "refused" and refused["revision_token"] is None
    got = {p["index"]: p["reason"] for p in refused["problems"]}
    assert {i: why for i, (why, _) in enumerate(asked) if why not in got.get(i, "")} == {}
    assert [r for r in got.values() if "'txt'" in r][0].endswith("unknown key 'txt'")  # text is no key of delete, so it is not suggested
    grouped = _propose(pcb, {"action": "move", "uuid": _uid("member"), "x": 151, "y": 91})
    assert grouped["status"] == "proposed" and grouped["texts"][0]["in_group"] == "G"


def test_words_kicad_would_rewrite_are_refused(tmp_path):
    refused = _propose(_board(tmp_path, []), _add("%R", 145, 80))
    assert refused["status"] == "refused" and "KiCad reads text as '${REFERENCE}', not '%R'" in _reasons(refused)


# --- the self-check fires ---------------------------------------------------------------------------


def _first(root, name: str):
    return next(c for c in root.children if not c.is_atom and c.name == name)


@pytest.mark.parametrize(("spoil", "reason"), [
    (lambda root: write_layer.set_number(_first(root, "gr_rect").find_child("end"), 0, 162), "something other than the named texts changed"),
    (lambda root: root.remove(_first(root, "gr_text")), "a text is not as proposed"),
    (lambda root: write_layer.set_number(_first(root, "gr_text").find_child("at"), 0, 151.1), "a text is not as proposed"),
])  # fmt: skip
def test_a_corrupted_write_is_not_verified(tmp_path, monkeypatch, no_checks, spoil, reason):
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    found = _propose(pcb, {"action": "move", "uuid": _uid("a"), "x": 151, "y": 90})

    real = bt._write

    def write(src, entry, tmp):
        state = real(src, entry, tmp)
        root = write_layer.load(state["pcb"])
        spoil(root)
        write_layer.save(root, state["pcb"])
        return state

    monkeypatch.setattr(bt, "_write", write)
    done = bt.confirm_board_texts(pcb, found["revision_token"])
    assert done["ok"] is False and done["code"] == "write_not_verified" and reason in done["reason"], done
    assert not _out(pcb).exists()


def test_a_reading_of_kicad_or_a_finding_beyond_the_proposal_refuses(tmp_path, monkeypatch):
    monkeypatch.setattr(bt, "_coverage", lambda *a: {})
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    found = _propose(pcb, {"action": "move", "uuid": _uid("a"), "x": 151, "y": 90})
    real_drc = kicad_cli.run_drc
    state = {**found["texts"][0]["after"]}
    for key, value in (("x", 151.001), ("rotation_deg", 180.0), ("layer", "B.SilkS"), ("mirrored", True), ("justify", ["left"]), ("text", "LABEL2")):
        def read(path, key=key, value=value):
            return {_uid("a"): {**state, key: value} if _out(pcb).name in str(path) else found["texts"][0]["before"]}

        monkeypatch.setattr(bt, "_as_read", read)
        monkeypatch.setattr(kicad_cli, "run_drc", lambda path: _report([]))
        done = bt.confirm_board_texts(pcb, found["revision_token"])
        assert done["code"] == "write_not_verified" and "KiCad reads a text otherwise" in done["reason"], (key, done)
    monkeypatch.setattr(bt, "_as_read", lambda path: {_uid("a"): state if _out(pcb).name in str(path) else found["texts"][0]["before"]})
    more = {"type": "silk_overlap", "severity": "warning", "description": "made up", "items": [{"uuid": _uid("a"), "description": "a", "pos": {"x": 1, "y": 1}}]}
    monkeypatch.setattr(kicad_cli, "run_drc", lambda path: _report([more] if _out(pcb).name in str(path) else []))
    done = bt.confirm_board_texts(pcb, found["revision_token"])
    assert done["code"] == "write_not_verified" and "that the proposal did not show" in done["reason"]
    monkeypatch.setattr(kicad_cli, "run_drc", real_drc)
    assert bt.confirm_board_texts(pcb, found["revision_token"])["status"] == "applied"  # the token is still good


def test_the_stored_outline_of_a_truetype_text_moves_with_it_and_goes_with_new_words(tmp_path):
    cache = "(render_cache \"LABEL\" 0 (polygon (pts (xy 144 79.5) (xy 146 79.5) (xy 146 80.5))))"
    pcb = _board(tmp_path, [_silk("a", 145, 80, font='(face "DejaVu Sans")')[:-1] + cache + ")"])
    root = write_layer.load(pcb)
    moved, _ = bt._plan(root, [{"action": "move", "uuid": _uid("a"), "x": 146.5, "y": 81}])
    assert "(pts (xy 145.5 80.5) (xy 147.5 80.5) (xy 147.5 81.5))" in bt._text(moved[0]["node"])
    said, _ = bt._plan(root, [{"action": "change", "uuid": _uid("a"), "text": "NEW"}])
    assert "render_cache" not in bt._text(said[0]["node"]) and "outline" in bt._notes(said[0])[0]


def test_texts_no_edit_can_be_sure_of_are_refused():
    """Forms KiCad does not write or load, so planned on a parsed tree and never saved."""
    def why(text: str) -> str:
        return bt._plan(write_layer.parse_string(f"(kicad_pcb {text})"), [{"action": "delete", "uuid": _uid("a")}])[1][0]["reason"]

    plain = _silk("a", 145, 80)
    assert "is hidden" in why(plain[:-2] + " (hide yes)))")
    assert "not stored in the form" in why(plain.replace("(uuid", "(tstamp"))
    assert "one position, one layer" in why(plain.replace("(at 145 80 0)", "(at 145 80 0) (at 1 1 0)"))


@pytest.mark.parametrize(("pad", "spot"), [
    ('"" np_thru_hole circle (at 0 0) (size 1 1) (drill 3)', (1.1, 0)),
    ('"1" thru_hole circle (at 0 0 90) (size 1.6 1.6) (drill oval 1 3)', (1.1, 0)),
    ('"1" thru_hole rect (at 0 0) (size 1 1) (drill 1 (offset 2.5 0))', (0, 0)),
    ('"1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (backdrill (size 3) (layers "F.Cu" "B.Cu"))', (1.1, 0)),
    ('"1" thru_hole circle (at 0 0) (size 1 1) (drill 0.5) (front_post_machining counterbore (size 3) (depth 0.5))', (1.1, 0)),
])  # fmt: skip
def test_the_hole_of_a_pad_counts_also_where_it_has_no_copper(pad, spot):
    from shapely.geometry import Point

    part = _part("H1", 145, 80, f'(pad {pad} (layers "*.Cu") (uuid "{_uid("h")}"))')
    side = bt._Side(write_layer.parse_string(f"(kicad_pcb {part})"), Path("none.kicad_pcb"), "front", {})
    found, unsure = side.covered(Point(145 + spot[0], 80 + spot[1]).buffer(0.1))
    assert _kinds({"covers": found}) == {"pad"}
    assert [n.split(":")[1].strip() for n in unsure] == ["the board's layer table has no such layer"] * 2


def test_a_pad_or_a_courtyard_that_cannot_be_measured_is_named():
    from shapely.geometry import Point

    part = _part("U1", 145, 80, _pad("U1").replace("(size 2 1)", "") + f'(fp_text user "X" (at 0 0) (layer "F.CrtYd") (uuid "{_uid("t")}"))')
    side = bt._Side(write_layer.parse_string(f"(kicad_pcb {part})"), Path("none.kicad_pcb"), "front", {})
    said = " | ".join(side.covered(Point(145, 80).buffer(1))[1])
    assert "pad '1' of U1 cannot be measured" in said and "courtyard of U1 on F.CrtYd cannot be measured" in said


def test_a_board_text_that_may_have_any_size_is_named(tmp_path, no_judge):
    box = (f'(gr_text_box "${{CURRENT_DATE}} box" (start 140 90) (end 146 94) (layer "F.SilkS") (uuid "{_uid("box")}")'
           " (effects (font (size 1 1) (thickness 0.15))) (border no))")  # fmt: skip
    seen = _propose(_board(tmp_path, [box]), _add("AB", 155, 80))["texts"][0]
    assert seen["covers"] == [] and "whose area is not known and that may reach here" in seen["not_checked"][0] and _uid("box") in seen["not_checked"][0]


def test_a_text_of_the_call_without_a_known_area_is_named_beside_the_others(tmp_path, monkeypatch, no_judge):
    pcb, real = _board(tmp_path, []), bt._drawn
    monkeypatch.setattr(bt, "_drawn", lambda root, file, node: (None, ["no area"]) if drawn_text.content(node) == "LOST" else real(root, file, node))
    seen = _propose(pcb, _add("SEEN", 145, 80), _add("LOST", 150, 90))["texts"][0]
    assert len(seen["not_checked"]) == 1 and seen["not_checked"][0].endswith("of this call is not known")


def test_kicad_reading_a_deleted_text_or_missing_a_written_one_is_a_misreading():
    state = {"text": "A", "x": 1.0}
    gone = {"uuid": "g", "asked": None, "before": state}
    new = {"uuid": "n", "asked": state, "before": None}
    assert bt._misread([gone, new], {"g": state}, {"n": state}) == []
    assert [(w["uuid"], w["actual"]) for w in bt._misread([gone, new], {"g": state}, {"g": state})] == [("g", "present"), ("n", "absent")]


def test_a_project_that_changes_under_the_call_is_refused(tmp_path, monkeypatch, no_checks):
    pcb = _board(tmp_path, [_silk("a", 145, 80)])
    ask = {"action": "move", "uuid": _uid("a"), "x": 151, "y": 90}
    found = _propose(pcb, ask)
    entry, _ = bt._PENDING.claim(found["revision_token"], pcb, drift_reason="")
    entry["ops"][0]["source"] = entry["ops"][0]["source"].replace("LABEL", "OTHER")  # as if the board changed after the token was checked
    stale = bt.confirm_board_texts(pcb, found["revision_token"])
    assert stale["stale"] is True and stale["reason"] == bt._DRIFT and not _out(pcb).exists()

    judge = bt._judge

    def meddle(*a):
        root = write_layer.load(pcb)
        write_layer.set_number(_first(root, "gr_text").find_child("at"), 0, 146)
        write_layer.save(root, pcb)
        return judge(*a)

    monkeypatch.setattr(bt, "_judge", meddle)
    moved = _propose(pcb, ask)
    assert moved["status"] == "incomplete" and "changed while the proposal was made" in moved["reason"] and "revision_token" not in moved
