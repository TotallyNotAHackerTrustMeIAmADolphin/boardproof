"""check_passive_distance (src/boardproof/passive_distance.py; GitHub issue 536).

Boards are built on tmp_path through the write layer: the simple_led fixture with its footprints removed, plus
hand-made footprint nodes whose pad places are chosen so each distance is a round number.
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import parse_string

from boardproof import passive_distance as pd
from boardproof import write_layer

FIXTURES = Path(__file__).resolve().parent / "fixtures"
_uid = iter(range(1, 100000))


def uid() -> str:
    return f"00000000-0000-4000-8000-{next(_uid):012d}"


def pad(number: str, x: float, y: float, net: str | None, *, kind: str = "smd", extra: str = "") -> str:
    netted = f'(net "{net}")' if net is not None else ""
    layers = '"F.Cu"' if kind == "smd" else '"*.Cu"'
    drill = "(drill 0.3)" if kind != "smd" else ""
    return (f'(pad "{number}" {kind} rect (at {x} {y}) (size 0.6 0.6) {drill} (layers {layers}) {extra} {netted} '
            f'(uuid "{uid()}"))')


def fp(ref: str, x: float, y: float, *pads: str, angle: float = 0, layer: str = "F.Cu") -> str:
    return (f'(footprint "T:{ref or "none"}" (layer "{layer}") (uuid "{uid()}") (at {x} {y} {angle}) '
            f'(property "Reference" "{ref}" (at 0 0) (layer "F.SilkS") (uuid "{uid()}")) {" ".join(pads)})')


def two(ref: str, x: float, y: float, a: str | None, b: str | None, **kw) -> str:
    """A two-pad passive with pad 1 at the origin of the footprint and pad 2 one mm to its right."""
    return fp(ref, x, y, pad("1", 0, 0, a), pad("2", 1, 0, b), **kw)


def board(tmp_path: Path, *nodes: str, name: str = "board") -> Path:
    dest = tmp_path / name
    dest.mkdir(parents=True)
    for suffix in (".kicad_pcb", ".kicad_pro", ".kicad_prl"):
        shutil.copy(FIXTURES / f"simple_led{suffix}", dest / f"simple_led{suffix}")
    pcb = dest / "simple_led.kicad_pcb"
    root = write_layer.load(pcb)
    for child in [c for c in root.children if c.name == "footprint"]:
        root.remove(child)
    for text in nodes:
        root.append(parse_string(text))
    write_layer.save(root, pcb)
    return pcb


def run(pcb: Path, **kw) -> dict:
    return pd.check_passive_distance(pcb, **kw)


def rows(report: dict) -> dict[str, dict]:
    return {r["reference"]: r for r in report["passives"]}


U1 = fp("U1", 100, 100, pad("1", 0, 0, "FB"), pad("2", 0, 2, "+3V3"), pad("3", 0, 4, "GND"), pad("4", 0, 6, "SDA"))


# --- the measure -----------------------------------------------------------------------------------------------------


def test_a_ground_pad_never_makes_a_far_resistor_look_near(tmp_path: Path) -> None:
    # pad 2 (GND) sits on U1's GND pin, pad 1 (FB) is 30 mm from the FB pin
    r1 = fp("R1", 100, 104, pad("2", 0, 0, "GND"), pad("1", 30, 0, "FB"))
    row = rows(run(board(tmp_path, U1, r1)))["R1"]
    assert row["net"] == "FB" and row["distance_mm"] == pytest.approx(30.2655)


def test_a_rail_pad_never_makes_a_far_signal_pad_look_near(tmp_path: Path) -> None:
    pullup = fp("R2", 100, 102, pad("1", 0, 0, "+3V3"), pad("2", 30, 0, "SDA"))
    row = rows(run(board(tmp_path, U1, pullup)))["R2"]
    assert (row["net"], row["basis"], row["distance_mm"]) == ("SDA", "signal", pytest.approx(30.2655))


# --- what could not be measured is named, and never clean ------------------------------------------------------------


@pytest.mark.parametrize(
    "node, reason",
    [
        (two("R9", 110, 100, "unconnected-(R9-Pad1)", None), "no_net"),
        (two("R9", 110, 100, "GND", "AGND"), "only_ground_nets"),
        (two("R9", 110, 100, "+12V", "GND"), "no_part_pin_on_supply_net"),
    ],
)
def test_an_unmeasurable_passive_is_listed_and_the_result_is_incomplete(tmp_path: Path, node: str, reason: str) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), node))
    assert report["not_measured"] == {"count": 1, "by_reason": {reason: ["R9"]}}
    assert report["status"] == "incomplete" and report["summary"]["coverage_complete"] is False
    assert "R9" not in rows(report)


def test_one_end_without_a_part_pin_is_unmeasured_and_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "ORPHAN")))
    assert rows(report)["R1"]["nets_without_part_pin"] == ["ORPHAN"]
    assert report["partly_measured"] == {"count": 1, "references": ["R1"]}
    assert report["summary"]["coverage_gaps"] == ["partly_measured"] and report["status"] == "incomplete"


def test_duplicate_and_unreferenced_footprints_are_named(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND"), two("R1", 130, 100, "FB", "GND"),
                       two("", 130, 110, "FB", "GND")))
    assert report["not_measured"]["by_reason"] == {"duplicate_reference": ["R1"]}
    assert report["unreferenced_footprints"]["count"] == 1 and report["summary"]["passives_found"] == 1
    assert "unreferenced_footprints" in report["summary"]["coverage_gaps"] and report["status"] == "incomplete"


def test_a_board_with_no_passive_is_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1))
    assert report["status"] == "incomplete" and report["summary"]["coverage_gaps"] == ["nothing_checked"]


# --- selection, order, size ------------------------------------------------------------------------------------------


def test_named_references_and_patterns_and_parts(tmp_path: Path) -> None:
    nodes = (U1, fp("J1", 129, 100, pad("1", 0, 0, "FB")), two("R1", 130, 100, "FB", "GND"),
             two("C1", 103, 102, "+3V3", "GND"))
    pcb = board(tmp_path, *nodes)
    assert list(rows(run(pcb, passives=["R*"]))) == ["R1"]
    assert list(rows(run(pcb, passives=["C1"]))) == ["C1"]
    assert rows(run(pcb))["R1"]["pin"] == "J1.1"
    assert rows(run(pcb, parts=["U*"]))["R1"]["pin"] == "U1.1"
    bad = run(pcb, passives=["C1", "R77"])
    assert bad["classification"]["unknown_patterns"] == ["R77"] and bad["status"] == "incomplete"
    assert run(pcb, parts=["Q*"])["classification"]["unknown_patterns"] == ["Q*"]


@pytest.mark.parametrize("kw", [{"passives": "R1"}])
def test_bad_parameters_are_refused(tmp_path: Path, kw: dict) -> None:
    assert run(board(tmp_path, U1), **kw)["status"] == "error"


def test_a_missing_or_unreadable_board_is_an_error(tmp_path: Path) -> None:
    assert run(tmp_path / "no.kicad_pcb")["status"] == "error"
    refused = run(board(tmp_path, U1).with_suffix(".kicad_pro"))  # JSON, not a board: never read as an empty one
    assert refused["status"] == "error" and "could not read the board" in refused["reason"]


def test_the_check_never_writes(tmp_path: Path) -> None:
    pcb = board(tmp_path, U1, two("R1", 130, 100, "FB", "GND"))
    before = {p.name: p.read_bytes() for p in pcb.parent.iterdir()}
    run(pcb, detail=True)
    assert {p.name: p.read_bytes() for p in pcb.parent.iterdir()} == before


# --- the tool --------------------------------------------------------------------------------------------------------


def test_the_skill_names_the_tool_and_its_limit() -> None:
    skill = " ".join((FIXTURES.parents[1] / ".claude/skills/kicad-pcb/SKILL.md").read_text(encoding="utf-8").split())
    for phrase in ("check_passive_distance", "`not_measured`", "screening figure"):
        assert phrase in skill, phrase


# --- ends that disagree about the bound (review of a290cb3, BLOCKS 1) -----------------------------------------------


@pytest.mark.parametrize("name", ["Earth"])
def test_an_unknown_rail_or_ground_name_never_makes_a_far_passive_read_clean(tmp_path: Path, name: str) -> None:
    u2 = fp("U2", 131, 100, pad("1", 0, 0, name))  # next to R1's second pad; R1's FB pad is 30 mm from U1
    report = run(board(tmp_path, U1, u2, two("R1", 130, 100, "FB", name)))
    assert report["status"] == "incomplete" and report["summary"]["coverage_complete"] is False
    assert report["summary"]["coverage_gaps"] == ["ends_disagree"] and report["summary"]["ends_disagree"] == 1
    assert report["ends_disagree"] == {"count": 1, "references": ["R1"]}
    assert rows(report)["R1"]["farther"] == {"pad": "1", "net": "FB", "pin": "U1.1", "distance_mm": 30.0}


def test_the_cap_never_hides_a_flagged_row(tmp_path: Path) -> None:
    u2 = fp("U2", 100, 100, pad("1", 0, 0, "FB"))
    nodes = [two(f"R{i}", 101 + i * 0.1, 100, "FB", "GND") for i in range(1, 61)]
    report = run(board(tmp_path, U1, u2, *nodes, two("R99", 100, 100, "FB", "ORPHAN")))
    assert report["passives_truncated"] is True and report["passives"][0]["reference"] == "R99"


# --- a caller's rail name that names nothing (BLOCKS 2) --------------------------------------------------------------


def test_a_power_net_that_is_no_net_of_the_board_is_named_and_never_clean(tmp_path: Path) -> None:
    report = run(board(tmp_path, U1, two("R1", 101, 100, "FB", "GND")), power_nets=["FB_TYPO", "+3V3"])
    assert report["classification"]["unknown_power_nets"] == ["FB_TYPO"]
    assert report["summary"]["coverage_gaps"] == ["unknown_power_nets"] and report["status"] == "incomplete"


# --- every connected end not on a net named like ground is compared (delta review 1) ---------------------------------


@pytest.mark.parametrize("name", ["GND-ISO"])
def test_a_far_decoupling_capacitor_on_an_unknown_ground_never_reads_clean(tmp_path: Path, name: str) -> None:
    u2 = fp("U2", 131, 100, pad("1", 0, 0, name))  # next to C1's ground pad; its +3V3 pad is far from U1's supply pin
    report = run(board(tmp_path, U1, u2, two("C1", 130, 100, "+3V3", name)))
    assert report["status"] == "incomplete" and report["ends_disagree"]["references"] == ["C1"]
    assert rows(report)["C1"]["farther"]["net"] == "+3V3"


def test_the_row_distance_of_a_signal_passive_is_never_a_supply_end(tmp_path: Path) -> None:
    row = rows(run(board(tmp_path, U1, fp("R1", 100, 102, pad("1", 0, 0, "+3V3"), pad("2", 30, 0, "SDA"))),
                   detail=True))["R1"]
    assert (row["net"], row["basis"]) == ("SDA", "signal")
    assert [(p["net"], p["distance_mm"]) for p in row["pads"]] == [("+3V3", 0.0), ("SDA", pytest.approx(30.2655))]
