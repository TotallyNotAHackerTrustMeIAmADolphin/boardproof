"""``mechanical_clearance`` is another name of ``physical_clearance``, ``mechanical_hole_clearance`` of
``physical_hole_clearance``: every reader of custom rules takes both (``dru.same_constraint``; GitHub issue 671)."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from tests.test_alignment_offsets import board, seg, via
from tests.test_pack_board_clearance import REFS, _demo, _tools
from tests.test_pair_clearance_rules import put_rules
from tests.test_track_merge import _board, _seg
from tests.test_track_widening import _propose
from tests.test_track_widening import demo as _demo_without_copper_text

import boardproof
from boardproof import dru, dru_diff, kicad_cli, rule_loosening, track_width_edit

demo = _demo_without_copper_text  # the fixture, under the name the tests ask for
PAIRS = [("physical_clearance", "mechanical_clearance"), ("physical_hole_clearance", "mechanical_hole_clearance")]
SECOND = [second for _first, second in PAIRS]


def rules(*limits: tuple[str, float]) -> str:
    """One rule per (constraint, mm), named r0, r1, ..."""
    return "(version 1)\n" + "".join(f'(rule "r{i}" (constraint {kind} (min {mm}mm)))\n' for i, (kind, mm) in enumerate(limits))


@pytest.mark.parametrize("kind", SECOND)
def test_track_widening_leaves_the_net_not_checked(demo: Path, tmp_path: Path, kind: str) -> None:
    pcb = _board(demo, _seg(1, (1, 1), (5, 1)))
    put_rules(pcb, rules((kind, 0.6)))
    found = _propose(pcb, tmp_path)
    assert found["status"] == "nothing_to_do", found
    assert [(r["reason"], r["rules"]) for r in found["kept"]] == [("not_checked", ["r0"])]


@pytest.mark.parametrize("kind", SECOND)
def test_packing_marks_the_pair_not_checked(kicad_demo, kind: str) -> None:
    out = _tools()["pack_footprints_densely"](str(_demo(kicad_demo, dru_text=rules((kind, 1.5)))), REFS)
    [pair] = out["pairs"]
    assert (out["status"], pair["checked"], pair.get("may_be_overridden_by")) == ("partial", False, ["r0"])


@pytest.mark.parametrize("kind", SECOND)
def test_the_rule_diff_knows_the_direction(kind: str) -> None:
    wide, narrow = rules((kind, 0.5)), rules((kind, 0.2))
    assert [c["loosened"] for c in dru_diff.diff_rules(wide, narrow)["changes"]] == [True]
    assert [c["loosened"] for c in dru_diff.diff_rules(narrow, wide)["changes"]] == [False]
    assert rule_loosening._silent(narrow, wide) and not rule_loosening._silent(wide, narrow)


def both(first: str, second: str) -> str:
    return f'(version 1)\n(rule "both" (constraint {first} (min 0.8mm)) (constraint {second} (min 0.9mm)))\n'


@pytest.mark.parametrize(("first", "second"), PAIRS)
def test_a_rule_with_both_names_is_not_readable(first: str, second: str) -> None:
    for text in (both(first, second), both(second, first)):
        assert [p for p in dru.parse(text)[2] if "two constraints of the type" in p and "ignores the whole file" in p], text
    assert dru.parse(both("physical_clearance", "mechanical_hole_clearance"))[2] == []


@pytest.mark.parametrize(("first", "second"), PAIRS)
def test_packing_moves_nothing_on_a_file_kicad_ignores_for_it(kicad_demo, first: str, second: str) -> None:
    wide = '(rule "wide" (constraint clearance (min 1.5mm)))\n'  # it does not hold: KiCad ignores the whole file
    pcb = _demo(kicad_demo, dru_text=both(first, second) + wide)
    before = pcb.read_bytes()
    out = _tools()["pack_footprints_densely"](str(pcb), REFS)
    assert (out["status"], out.get("code")) == ("incomplete", "board_rules_unreadable"), out
    assert "two constraints of the type" in out["reason"] and pcb.read_bytes() == before


@pytest.mark.parametrize("kind", SECOND)
def test_a_hidden_rule_leaves_a_width_edit_unproven(kind: str) -> None:
    [rule] = dru.parse(f'(version 1)\n(rule "r0" (constraint {kind} (min 0.5mm)) (severity ignore))\n')[0]
    with pytest.raises(track_width_edit._Unresolved, match="hides findings"):
        track_width_edit._check_nothing_hidden([rule])


def test_kicad_takes_the_two_names_as_one_constraint(tmp_path: Path) -> None:
    pcb = board(tmp_path, seg(100, 40, 110, 40, 1), seg(100, 40.85, 110, 40.85, 3),  # 0.6 mm apart
                seg(120, 40, 130, 40, 1), via(125, 41.025, 3))  # 0.75 mm from the track to the hole

    def found(text: str) -> set[tuple[str, str]]:
        put_rules(pcb, text)
        near = [v for v in kicad_cli.run_drc(pcb)["violations"] if any("Track [VCC]" in i["description"] for i in v["items"])]
        return {(v["type"], name) for v in near for name in ("r0", "r1", "r2", "r3") if f"'{name}'" in v["description"]}

    (p, m), (ph, mh) = PAIRS
    # the last matching rule wins, whatever its name: at 0.1 mm it switches the wider one before it off
    assert found(rules((p, 0.1), (m, 0.7), (ph, 0.1), (mh, 1.0))) == {("clearance", "r1"), ("hole_clearance", "r3")}
    assert found(rules((m, 0.1), (p, 0.7), (mh, 0.1), (ph, 1.0))) == {("clearance", "r1"), ("hole_clearance", "r3")}
    assert found(rules((p, 0.7), (m, 0.1), (ph, 1.0), (mh, 0.1))) == set()
    assert found(rules((m, 0.7), (p, 0.1), (mh, 1.0), (ph, 0.1))) == set()
    for first, second in PAIRS:
        assert dru.load_probe(pcb, both(first, second), kicad_cli.run_drc)["loaded"] is False


def names_alone(source: str) -> list[str]:
    """Where a source knows one name of a pair only: a text with one and not the other, or a comparison with the constant of the
    first name that does not go through ``same_constraint``. Limits of the scan: docstrings are not read, and the
    constant imported or assigned under another name is not seen. It does not defend against evasion (a name built from strings,
    ``getattr``)."""
    tree, found = ast.parse(source), []
    docs = {id(n.body[0].value) for n in ast.walk(tree) if isinstance(n, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
            and n.body and isinstance(n.body[0], ast.Expr)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            found += [f"{node.lineno} {name}" for pair in PAIRS for name in pair if name in node.value and not all(n in node.value for n in pair)]
        elif isinstance(node, ast.Compare):
            used = {n.attr if isinstance(n, ast.Attribute) else n.id for n in ast.walk(node) if isinstance(n, ast.Attribute | ast.Name)}
            if used & {"PHYSICAL_CLEARANCE", "KIND"} and "same_constraint" not in used:
                found.append(f"{node.lineno} comparison")
    return found


@pytest.mark.parametrize("line", [*(f'x = "{name}"' for pair in PAIRS for name in pair), "x = c.kind == dru.PHYSICAL_CLEARANCE", "x = c.kind in (KIND,)"])
def test_the_guard_sees_each_name_alone(line: str) -> None:
    assert len(names_alone(line)) == 1


def test_no_module_names_one_of_the_two_alone() -> None:
    assert names_alone('x = "physical_clearance or mechanical_clearance"\ny = dru.same_constraint(c.kind) == KIND') == []
    root = Path(boardproof.__file__).parent
    assert {str(p.relative_to(root)): found for p in sorted(root.rglob("*.py")) if p.name != "dru.py" and (found := names_alone(p.read_text(encoding="utf-8")))} == {}
