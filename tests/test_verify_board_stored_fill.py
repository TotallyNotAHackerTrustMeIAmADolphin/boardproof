"""verify_board reports the STORED fill of the original file (issue 4, comparison in issue 34).

The gate refills every zone in a scratch copy, so its verdict is property A (the DRC passes after a
refill). Property B (the stored fill in the original file is correct) is another fact. The gate
reports the part of B it can read from the raw S-expression: a copper zone with no stored
``filled_polygon`` on an intended layer. It is a note and a ``stored_fill`` field, never a reason,
and it never changes the verdict.

Raw counts of the fixtures, taken from the file text (not through kicad_tools), 2026-11-03:
delivered rung-1 boards ``uw/r1fr/out`` and ``uw/r1krt/out``: 5 ``(zone`` nodes, 4 of them
keepout rule areas and 1 the B.Cu GND pour, 0 ``(filled_polygon``; ``golden_attiny1616_board``: 0
zone nodes; ``zone_obstacle``: 1 zone, 1 ``(filled_polygon``.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import verify_board as gate
from boardproof import write_layer
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
RUNG1 = [FIXTURES / "uw" / "r1fr" / "out", FIXTURES / "uw" / "r1krt" / "out"]
GOLDEN = FIXTURES / "golden_attiny1616_board"
OBSTACLE = FIXTURES / "zone_obstacle"

_CLEAN = {"violations": [], "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


def _drc(path, **_kwargs):
    return dict(_CLEAN)


def _pcb(directory: Path) -> Path:
    return next(directory.glob("*.kicad_pcb"))


def _raw_counts(pcb: Path) -> tuple[int, int]:
    text = pcb.read_text(encoding="utf-8")
    return len(re.findall(r"\(zone(?=\s)", text)), len(re.findall(r"\(filled_polygon", text))


def _copy(directory: Path, tmp_path: Path) -> Path:
    copy_fixture(directory, tmp_path / "board")
    return _pcb(tmp_path / "board")


def _grade(pcb: Path) -> dict:
    return gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", drc=_drc)


def _stored_notes(result: dict) -> list[str]:
    # Issue 56: findings (FAIL) and reasons (INCOMPLETE), no longer notes.
    reasons = [r for r in result["incomplete_reasons"] if r.startswith("stored fill:")]
    return [*result["stored_fill"].get("findings", []), *reasons]


# --- the reproduction: raw counts, and the verdict beside an empty stored fill ----------------


@pytest.mark.parametrize("directory", RUNG1)
def test_delivered_rung1_boards_store_no_fill_in_the_raw_file(directory: Path) -> None:
    zones, fills = _raw_counts(_pcb(directory))
    assert (zones, fills) == (5, 0)  # 4 keepouts and the B.Cu GND pour


def test_golden_has_no_zone_and_zone_obstacle_stores_its_fill() -> None:
    assert _raw_counts(_pcb(GOLDEN)) == (0, 0)
    assert _raw_counts(_pcb(OBSTACLE)) == (1, 1)


@pytest.mark.parametrize("directory", RUNG1)
def test_an_empty_stored_fill_is_a_note_and_a_field(directory: Path, tmp_path: Path) -> None:
    result = _grade(_copy(directory, tmp_path))

    fill = result["stored_fill"]
    assert fill["status"] == "problems"
    assert [(z["net"], z["status"], z["intended_layers"]) for z in fill["zones"]] == [
        ("GND", "none", ["B.Cu"])
    ]
    notes = _stored_notes(result)
    assert len(notes) == 1 and "net GND" in notes[0] and "no stored fill on B.Cu" in notes[0]


@pytest.mark.parametrize("directory", RUNG1)
def test_issue56_an_empty_stored_fill_fails_the_verdict(directory: Path, tmp_path: Path) -> None:
    """F2: the delivered rung-1 boards store no fill, so the verdict is FAIL (was a note)."""
    result = _grade(_copy(directory, tmp_path))
    assert result["verdict"] == "FAIL"
    assert result["stored_fill"]["findings"] == _stored_notes(result)
    assert not [n for n in result["notes"] if n.startswith("stored fill:")]
    assert result["verdict"] != _grade_without_fill_check(_copy(directory, tmp_path / "b"))["verdict"]


def _grade_without_fill_check(pcb: Path) -> dict:
    """The same grade with the stored-fill reader replaced by one that finds nothing to say."""
    original = gate.stored_fill_report
    gate.stored_fill_report = lambda _p: {"scope": gate.STORED_FILL_SCOPE, "status": "present", "zones": [], "problems": []}
    try:
        return _grade(pcb)
    finally:
        gate.stored_fill_report = original


def test_the_scope_text_says_the_stored_fill_is_graded_too(tmp_path: Path) -> None:
    result = _grade(_copy(OBSTACLE, tmp_path))
    scope = " ".join(result["stored_fill"]["scope"].split())
    assert "and the fill stored in the file itself" in scope  # issue 56: it decides the verdict
    assert "kicad-cli refilled every zone in a scratch copy" in scope


# --- the contrast and the boards with nothing to report ----------------------------------------


def test_a_stored_fill_on_the_intended_layer_has_no_note(tmp_path: Path) -> None:
    result = _grade(_copy(OBSTACLE, tmp_path))

    assert result["stored_fill"]["status"] == "present"
    assert result["stored_fill"]["zones"][0]["filled_layers"] == ["F.Cu"]
    assert result["stored_fill"]["findings"] == []
    # no refill supplied here: issue 56 makes that a "could not be compared" reason, not a finding
    assert all("could not be compared" in n for n in _stored_notes(result))


def test_a_board_without_copper_zones_reports_none_and_no_note(tmp_path: Path) -> None:
    result = _grade(_copy(GOLDEN, tmp_path))

    assert result["stored_fill"]["status"] == "no_copper_zones"
    assert _stored_notes(result) == []


def test_keepout_rule_areas_are_not_copper_zones(tmp_path: Path) -> None:
    zones = gate.stored_fill_report(_copy(RUNG1[0], tmp_path))["zones"]
    assert len(zones) == 1  # 5 zone nodes, 4 are keepouts


# --- mutations of the stored fill, made through the write layer on tmp copies ------------------


def _mutate_zone(pcb: Path, change) -> None:
    root = write_layer.load(pcb)
    zone = next(c for c in root.children if c.name == "zone")
    change(zone)
    write_layer.save(root, pcb)


def test_removing_the_stored_fill_turns_the_zone_to_none(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)
    _mutate_zone(pcb, lambda zone: [zone.remove(fp) for fp in zone.find_all("filled_polygon")])
    assert _raw_counts(pcb) == (1, 0)

    result = _grade(pcb)

    assert result["stored_fill"]["zones"][0]["status"] == "none"
    assert len(_stored_notes(result)) == 1


def _make_two_layer(zone) -> None:
    index = list(zone.children).index(zone.find("layer"))
    zone.remove(zone.find("layer"))
    zone.insert(index, parse_string('(layers "F&B.Cu")'))


def test_a_two_layer_zone_needs_a_fill_on_every_intended_layer(tmp_path: Path) -> None:
    """F&B.Cu with fill on F.Cu only is partial: the note names B.Cu."""
    pcb = _copy(OBSTACLE, tmp_path)
    _mutate_zone(pcb, _make_two_layer)

    zone = gate.stored_fill_report(pcb)["zones"][0]

    assert zone["intended_layers"] == ["F.Cu", "B.Cu"]
    assert (zone["status"], zone["missing_layers"]) == ("partial", ["B.Cu"])
    assert "no stored fill on B.Cu" in _stored_notes(_grade(pcb))[0]


def test_a_fill_polygon_without_points_does_not_count(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)

    def hollow(zone) -> None:
        for fp in zone.find_all("filled_polygon"):
            pts = fp.find("pts")
            for xy in list(pts.find_all("xy")):
                pts.remove(xy)

    _mutate_zone(pcb, hollow)

    assert gate.stored_fill_report(pcb)["zones"][0]["status"] == "none"


def test_a_fill_without_a_layer_is_undetermined_never_fine(tmp_path: Path) -> None:
    pcb = _copy(OBSTACLE, tmp_path)

    def anonymous(zone) -> None:
        for fp in zone.find_all("filled_polygon"):
            fp.remove(fp.find("layer"))

    _mutate_zone(pcb, anonymous)
    result = _grade(pcb)

    assert result["stored_fill"]["zones"][0]["status"] == "undetermined"
    assert "could not be determined" in _stored_notes(result)[0]


def test_a_zone_layer_that_is_not_copper_gives_no_intended_layer() -> None:
    """KiCad itself crashes on such a file, so the reader is fed the node directly."""
    zone = parse_string('(zone (net 1) (layer "F.Silkscreen"))')

    assert gate._zone_copper_layers(zone, ["F.Cu", "B.Cu"]) == []


def test_a_wildcard_zone_layer_expands_to_the_board_copper_layers() -> None:
    zone = parse_string('(zone (net 1) (layers "*.Cu"))')

    assert gate._zone_copper_layers(zone, ["F.Cu", "In1.Cu", "B.Cu"]) == ["F.Cu", "In1.Cu", "B.Cu"]


def test_an_unreadable_board_is_reported_as_unreadable_not_fine(tmp_path: Path) -> None:
    report = gate.stored_fill_report(tmp_path / "missing.kicad_pcb")

    assert report["status"] == "unreadable"
    assert report["problems"] and "could not be read" in report["problems"][0]


def test_an_incomplete_result_still_carries_the_stored_fill(tmp_path: Path) -> None:
    def failing(path, **_kwargs):
        raise gate.kicad_cli.KicadCliError("boom")

    pcb = _copy(RUNG1[0], tmp_path)
    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture", drc=failing)

    assert result["verdict"] == "FAIL"  # issue 56: the missing stored fill is a finding
    assert result["stored_fill"]["status"] == "problems"
    assert len(_stored_notes(result)) == 1


# --- real kicad-cli on a delivered board: the verdict beside the empty stored fill -------------


def test_the_real_gate_reports_the_empty_stored_fill_beside_its_verdict(tmp_path: Path) -> None:
    pcb = _copy(RUNG1[0], tmp_path)

    result = gate.verify_board(pcb, parity="not_applicable", parity_reason="fixture")

    assert result["verdict"] in {"PASS", "FAIL", "INCOMPLETE"}
    assert result["stored_fill"]["zones"][0]["status"] == "none"
    assert len(_stored_notes(result)) == 1
    assert _raw_counts(pcb) == (5, 0)  # the gate never wrote the fill into the original


# --- fix round: the description, footprint zones, wording, unexpected shapes -------------------


@pytest.mark.asyncio
async def test_the_tool_description_says_a_pass_is_not_the_stored_fill() -> None:
    from mcp.client.client import Client

    from boardproof.server import build_server

    async with Client(build_server(), mode="auto") as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
    description = " ".join(tools["verify_board"].description.split())

    assert "and the fill stored in the file" in description
    assert "makes the verdict FAIL" in description
    assert "could not be compared" in description and "never PASS" in description
    # Issue 186 review: every summary and zone state is named.
    assert "not_compared when the refill failed or did not run or the fill was unreadable" in description
    assert "matches, stale, none, partial or not_compared" in description


def test_the_docstring_says_a_pass_is_not_the_stored_fill() -> None:
    doc = " ".join((gate.verify_board.__doc__ or "").split())

    assert "the verdict covers both properties" in doc
    assert "could not be compared is an incomplete reason, never a PASS" in doc


def test_a_zone_nested_in_a_footprint_is_examined(tmp_path: Path) -> None:
    pcb = _copy(GOLDEN, tmp_path)
    root = write_layer.load(pcb)
    footprint = next(c for c in root.children if c.name == "footprint")
    footprint.append(parse_string('(zone (net 0) (net_name "") (layer "F.Cu") (uuid "u-nested"))'))
    write_layer.save(root, pcb)

    result = _grade(pcb)

    assert result["stored_fill"]["status"] == "problems"
    assert [z["status"] for z in result["stored_fill"]["zones"]] == ["none"]
    assert len(_stored_notes(result)) == 1


def test_a_nested_zone_with_a_fill_is_present(tmp_path: Path, monkeypatch) -> None:
    root = parse_string(
        '(kicad_pcb (footprint "x" (zone (net_name "N") (layer "F.Cu") (uuid "a")'
        ' (filled_polygon (layer "F.Cu") (pts (xy 0 0) (xy 1 0) (xy 1 1))))))'
    )
    pcb = tmp_path / "n.kicad_pcb"  # never opened: load is replaced
    monkeypatch.setattr(gate.write_layer, "load", lambda _p: root)
    report = gate.stored_fill_report(pcb)
    assert [z["status"] for z in report["zones"]] == ["present"]


def test_a_fill_on_another_layer_is_not_called_outline_only(tmp_path: Path) -> None:
    """F.Cu zone whose only fill is on B.Cu: the note must not say the file holds no fill."""
    pcb = _copy(OBSTACLE, tmp_path)

    def move_fill(zone) -> None:
        for fp in zone.find_all("filled_polygon"):
            write_layer.set_string(fp.find("layer"), 0, "B.Cu")

    _mutate_zone(pcb, move_fill)
    note = _stored_notes(_grade(pcb))[0]

    assert "no stored fill on F.Cu" in note
    assert "outline only" not in note
    assert "B.Cu" in note


def test_a_zone_with_no_fill_anywhere_says_outline_only(tmp_path: Path) -> None:
    note = _stored_notes(_grade(_copy(RUNG1[0], tmp_path)))[0]

    assert "no stored fill on B.Cu" in note and "outline only" in note


def test_an_unexpected_node_shape_is_unreadable_not_an_exception(tmp_path: Path, monkeypatch) -> None:
    def boom(*_a, **_k):
        raise AttributeError("unexpected shape")

    monkeypatch.setattr(gate, "_zone_copper_layers", boom)
    pcb = _copy(OBSTACLE, tmp_path)

    report = gate.stored_fill_report(pcb)
    result = _grade(pcb)

    assert report["status"] == "unreadable" and "could not be read" in report["problems"][0]
    assert result["stored_fill"]["status"] == "unreadable"
    assert len(_stored_notes(result)) == 1


# --- issue 55: nested keepouts and nested multi-layer zones ------------------------------------

_BOARD_LAYERS = (
    '(layers (0 "F.Cu" signal) (1 "In1.Cu" signal) (31 "B.Cu" signal) (44 "Edge.Cuts" user))'
    # a zone's (net N) is named by the net table only (issue 239), so the board declares what its zones use
    ' (net 0 "") (net 1 "GND") (net 2 "B") (net 3 "C")'
)


def _fill(layer: str) -> str:
    return f'(filled_polygon (layer "{layer}") (pts (xy 0 0) (xy 1 0) (xy 1 1)))'


def _report_for(monkeypatch, text: str) -> dict:
    """stored_fill_report on an in-memory board; write_layer.load is replaced, no file is read."""
    root = parse_string(text)
    monkeypatch.setattr(gate.write_layer, "load", lambda _p: root)
    return gate.stored_fill_report(Path("in-memory.kicad_pcb"))


def test_a_keepout_nested_in_a_footprint_is_not_a_copper_zone(monkeypatch) -> None:
    keepout = '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "k") (keepout (tracks not_allowed)))'
    report = _report_for(monkeypatch, f'(kicad_pcb {_BOARD_LAYERS} (footprint "x" {keepout}))')

    assert report["status"] == "no_copper_zones"
    assert report["zones"] == [] and report["problems"] == []


def test_a_nested_keepout_beside_a_nested_copper_zone_reports_only_the_copper(monkeypatch) -> None:
    keepout = '(zone (net 0) (net_name "") (layer "F.Cu") (uuid "k") (keepout (tracks not_allowed)))'
    pour = f'(zone (net 1) (net_name "GND") (layer "F.Cu") (uuid "p") {_fill("F.Cu")})'
    report = _report_for(monkeypatch, f'(kicad_pcb {_BOARD_LAYERS} (footprint "x" {keepout} {pour}))')

    assert [(z["uuid"], z["status"]) for z in report["zones"]] == [("p", "present")]
    assert report["status"] == "present"


def test_a_nested_two_layer_zone_with_one_fill_is_partial(monkeypatch) -> None:
    zone = f'(zone (net 1) (net_name "GND") (layers "F&B.Cu") (uuid "n") {_fill("F.Cu")})'
    report = _report_for(monkeypatch, f'(kicad_pcb {_BOARD_LAYERS} (footprint "x" {zone}))')

    only = report["zones"][0]
    assert only["intended_layers"] == ["F.Cu", "B.Cu"]
    assert (only["status"], only["missing_layers"]) == ("partial", ["B.Cu"])
    assert report["status"] == "problems" and "no stored fill on B.Cu" in report["problems"][0]


def test_a_nested_two_layer_zone_filled_on_both_layers_is_present(monkeypatch) -> None:
    zone = f'(zone (net 1) (net_name "GND") (layers "F&B.Cu") (uuid "n") {_fill("F.Cu")} {_fill("B.Cu")})'
    report = _report_for(monkeypatch, f'(kicad_pcb {_BOARD_LAYERS} (footprint "x" {zone}))')

    assert (report["zones"][0]["status"], report["zones"][0]["filled_layers"]) == ("present", ["B.Cu", "F.Cu"])
    assert report["status"] == "present"


def test_a_nested_wildcard_zone_expands_to_the_board_copper_layers(monkeypatch) -> None:
    zone = f'(zone (net 1) (net_name "GND") (layers "*.Cu") (uuid "w") {_fill("F.Cu")} {_fill("B.Cu")})'
    report = _report_for(monkeypatch, f'(kicad_pcb {_BOARD_LAYERS} (footprint "x" {zone}))')

    only = report["zones"][0]
    assert only["intended_layers"] == ["F.Cu", "In1.Cu", "B.Cu"]
    assert (only["status"], only["missing_layers"]) == ("partial", ["In1.Cu"])


def test_zones_in_every_footprint_are_examined_not_only_the_first(monkeypatch) -> None:
    first = f'(footprint "a" (zone (net 1) (net_name "A") (layer "F.Cu") (uuid "za") {_fill("F.Cu")}))'
    second = '(footprint "b" (zone (net 2) (net_name "B") (layer "F.Cu") (uuid "zb")))'
    board_level = '(zone (net 3) (net_name "C") (layer "B.Cu") (uuid "zc"))'
    report = _report_for(monkeypatch, f"(kicad_pcb {_BOARD_LAYERS} {first} {second} {board_level})")

    assert sorted((z["uuid"], z["status"]) for z in report["zones"]) == [
        ("za", "present"),
        ("zb", "none"),
        ("zc", "none"),
    ]


def test_a_nested_multilayer_zone_through_the_write_layer_on_a_tmp_copy(tmp_path: Path) -> None:
    """The same nested two-layer case on a real file written through the write layer."""
    pcb = _copy(GOLDEN, tmp_path)
    root = write_layer.load(pcb)
    footprint = next(c for c in root.children if c.name == "footprint")
    footprint.append(
        parse_string(f'(zone (net 0) (net_name "") (layers "F&B.Cu") (uuid "u2") {_fill("F.Cu")})')
    )
    write_layer.save(root, pcb)

    result = _grade(pcb)

    assert [(z["status"], z["missing_layers"]) for z in result["stored_fill"]["zones"]] == [("partial", ["B.Cu"])]
    assert len(_stored_notes(result)) == 1


def test_an_unresolvable_zone_net_only_blanks_the_label_and_the_fill_is_still_read(monkeypatch) -> None:
    """Issue 56: the net is the zone's label only; a (net N) no table declares no longer makes the
    whole stored fill unreadable (which, since part A, refused every such board as INCOMPLETE)."""
    zone = f'(zone (net 7) (layer "F.Cu") (uuid "z") {_fill("F.Cu")})'
    report = _report_for(monkeypatch, f'(kicad_pcb (layers (0 "F.Cu" signal)) {zone})')

    assert report["status"] == "present"
    assert report["zones"][0]["net"] == "?" and report["zones"][0]["filled_layers"] == ["F.Cu"]


def test_the_stored_fill_scope_no_longer_says_the_stored_fill_does_not_count() -> None:
    """Issue 56 review: since part A the stored fill decides the verdict, so the scope says so."""
    assert "says nothing about the fill stored" not in gate.STORED_FILL_SCOPE
    assert "does not mean the stored fill is correct" not in gate.STORED_FILL_SCOPE
    assert "never a PASS" in gate.STORED_FILL_SCOPE


def _two_layer(stored: str) -> str:
    return f'(zone (net 1) (layers "F.Cu" "B.Cu") (uuid "z") {stored})'


def _graded_zone(monkeypatch, stored: str, fresh: str) -> tuple[list, list]:
    report = _report_for(monkeypatch, f"(kicad_pcb {_BOARD_LAYERS} {_two_layer(stored)})")
    zone = report["zones"][0]
    zone.update(gate.compare_zone_fill(parse_string(_two_layer(stored)), parse_string(_two_layer(fresh))))
    return gate._stored_fill_verdict(report)


def test_a_side_that_refills_empty_and_is_stored_empty_is_no_finding(monkeypatch) -> None:
    """Issue 56 review: a two-layer zone whose B.Cu side KiCad leaves empty matches its refill."""
    findings, reasons = _graded_zone(monkeypatch, _fill("F.Cu"), _fill("F.Cu"))
    assert findings == [] and reasons == []


def test_a_side_stored_empty_where_the_refill_has_fill_is_still_a_finding(monkeypatch) -> None:
    findings, _ = _graded_zone(monkeypatch, _fill("F.Cu"), _fill("F.Cu") + " " + _fill("B.Cu"))
    assert findings and "B.Cu" in findings[0]


def test_a_refilled_side_of_a_zone_with_an_unknown_layer_name_is_a_finding(monkeypatch) -> None:
    """Issue 909: the zone's status is undetermined, and the refill still proves that KiCad fills B.Cu."""
    zone = f'(zone (net 1) (layers "F.Cu" "X.Cu") (uuid "z") {_fill("F.Cu")})'
    report = _report_for(monkeypatch, f"(kicad_pcb {_BOARD_LAYERS} {zone})")
    [found] = report["zones"]
    both = f'(zone (net 1) (layers "F.Cu" "B.Cu") (uuid "z") {_fill("F.Cu")} {_fill("B.Cu")})'
    found.update(gate.compare_zone_fill(parse_string(zone), parse_string(both)))
    assert (found["status"], found["comparison"]) == ("undetermined", "partial"), found

    findings, reasons = gate._stored_fill_verdict(report)

    assert (len(findings), reasons) == (1, []) and findings[0].startswith("stored fill: zone z (net GND): ") and "B.Cu" in findings[0]


def test_the_stored_fill_scope_names_the_unconfirmed_states() -> None:
    """Issue 186 (former 103, item 2): the scope names none, partial and not_compared and says the
    match statement holds only where the comparison ran."""
    for state in ("none", "partial", "not_compared"):
        assert state in gate.STORED_FILL_SCOPE
    assert "only where the comparison ran" in gate.STORED_FILL_SCOPE


def test_no_refill_gives_not_compared_with_its_own_reason() -> None:
    """Issue 186 (former 103, item 4): the refill-is-None early return is pinned by its reason;
    the broad except would also give not_compared, with another reason."""
    summary = gate.stored_fill_comparison(_pcb(OBSTACLE), gate.stored_fill_report(_pcb(OBSTACLE)), None)
    assert summary["status"] == "not_compared"
    assert summary["reason"] == "no refill was run (none supplied)"


def test_zone_obstacle_reports_its_zone_net() -> None:
    """Issue 186 (former 103, item 5): the stale note once said "net ?" for zone_obstacle; the
    raw net reader (issue 239) now resolves it from the raw (net "GND") token."""
    assert [z["net"] for z in gate.stored_fill_report(_pcb(OBSTACLE))["zones"]] == ["GND"]
