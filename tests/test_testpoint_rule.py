"""The rule that keeps pads of other nets away from test points: ``testpoint_probe_mm`` of propose_board_rules and
confirm_board_rules (src/boardproof/testpoint_rule.py; GitHub issue 667).

Board: ``simple_led`` (Default class 0.2 mm) with test points and pads added through the write layer, as in
``test_testpoint_distance``. The tests named ``kicad`` run the real kicad-cli (10.0.9), the others a stand-in.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from mcp.client.client import Client
from tests._pair_fixture import fake_drc
from tests.test_alignment_offsets import board, seg, tp
from tests.test_pair_clearance_rules import digest, probe_drc, put_rules
from tests.test_testpoint_distance import part

from boardproof import board_rules, dru, dru_diff, kicad_cli, rule_loosening, testpoint_distance, testpoint_rule, track_widening, write_layer
from boardproof import verify_board as gate
from boardproof.server import build_server

OTHER = "Other:Pad"


def no_net(node: str) -> str:
    return re.sub(r'\(net \d "\w+"\)', "", node)


CASES = [
    tp("TP1", 100, 40, lib=OTHER), part("R1", 101.28, 40, 3),  # by its reference, 0.28 mm: fires
    tp("X9", 110, 40), part("R2", 111.28, 40, 3),  # by its library id
    tp("TPX", 120, 40, lib=OTHER), part("R3", 121.28, 40, 3),  # no test point
    tp("TP4", 130, 40), part("R4", 131.6, 40, 3),  # 0.6 mm: far enough
    tp("TP5", 140, 40), part("R5", 141.28, 40, 1),  # the same net
    tp("TP6", 150, 40), seg(151, 38, 151, 42, 3),  # a track at 0.375 mm
    tp("TP7", 160, 40), part("H7", 161.6, 40, 3),  # 0.6 mm, under a hand-written rule of 0.9 mm
    tp("TP8", 170, 40), part("R8", 171.15, 40, 3),  # 0.15 mm: below the class too
    no_net(tp("TP9", 180, 40)), no_net(part("N9", 181.28, 40, 3)),  # two pads without a net are not one net
    tp("TP10", 190, 40), no_net(part("M10", 191.28, 40, 3, layers='"F.Mask"')),  # no copper: KiCad alone counts it
]  # fmt: skip
HAND = ('(version 1)\n# mine\n(rule "mine" (condition "A.Reference == \'H7\'") (constraint physical_clearance (min 0.9mm)))\n'
        '(rule "width" (constraint track_width (min 0.1mm)))\n')
GRADE = {"parity": "not_applicable", "parity_reason": "no schematic in this test"}


def rules_of(pcb: Path) -> str:
    return pcb.with_suffix(".kicad_dru").read_bytes().decode("utf-8")


def change(pcb: Path, out: Path, drc=probe_drc, **request) -> dict:
    proposal = board_rules.propose_board_rules(pcb, output_dir=out, **request)
    assert proposal["status"] == "proposed", proposal
    return board_rules.confirm_board_rules(pcb, proposal["revision_token"], drc=drc, **GRADE)


def clearances(pcb: Path) -> dict[str, list[str]]:
    """Per part beside a test point: what KiCad says about the clearance."""
    found: dict[str, list[str]] = {}
    for v in kicad_cli.run_drc(pcb)["violations"]:
        if v["type"] == "clearance":
            name = " ".join(i["description"] for i in v["items"])
            found.setdefault(next(p for p in ("R1", "R2", "R3", "R4", "R5", "H7", "R8", "N9", "M10", "Track") if p in name), []).append(v["description"])
    return found


@pytest.fixture
def small(tmp_path: Path) -> Path:
    return board(tmp_path, *CASES[:2])


def test_kicad_applies_the_rule_beside_the_class_and_the_other_rules(tmp_path) -> None:
    pcb = board(tmp_path, *CASES)
    put_rules(pcb, HAND)
    before = digest(pcb.parent)
    assert set(clearances(pcb)) == {"H7", "R8"}  # the hand-written rule and the class; nothing holds R1 or R2 away yet
    done = change(pcb, tmp_path / "rev", kicad_cli.run_drc, testpoint_probe_mm=0.5)
    assert done["status"] == "applied" and done["rules_file_loaded_by_kicad"] is True and done["testpoint_probe_written_mm"] == 0.5
    out = Path(done["output_pcb"])
    assert digest(pcb.parent) == before
    assert rules_of(out) == HAND.replace("(version 1)\n", "(version 1)\n" + testpoint_rule.render(0.5))

    found = clearances(out)
    assert set(found) == {"R1", "R2", "H7", "R8", "N9", "M10"}
    assert all("test point probe" in found[p][0] and "0.2800 mm" in found[p][0] for p in ("R1", "R2", "N9", "M10"))
    assert "'mine' clearance 0.9000 mm" in found["H7"][0]  # it stands later and is not lowered to 0.5
    assert len(found["R8"]) == 2 and any("test point probe" not in text for text in found["R8"])  # the class as well
    # the test points of the rule are those of the check
    checked = testpoint_distance.check_testpoint_distances(out)
    assert {r["testpoint"] for r in checked["rows"]} == {"TP1", "X9", "TP4", "TP5", "TP6", "TP7", "TP8", "TP9", "TP10"}
    near = {r["testpoint"] for r in checked["rows"] if any(u["kind"] == "pad" for u in r["under_probe_mm"])}
    assert near == {"TP1", "X9", "TP8", "TP9"}  # the pads the rule reports but for the one without copper


def test_kicad_keeps_the_class_and_the_board_minimum_above_a_smaller_distance(tmp_path) -> None:
    pcb = board(tmp_path, *CASES)
    done = change(pcb, tmp_path / "class", testpoint_probe_mm=0.05)
    assert set(clearances(Path(done["output_pcb"]))) == {"R8"}  # 0.15 mm, class 0.2
    done = change(pcb, tmp_path / "minimum", testpoint_probe_mm=0.05, min_clearance=0.35, allow_incoherent=True)
    assert {"R1", "R2", "R3", "R8"} <= set(clearances(Path(done["output_pcb"])))  # 0.28 mm, board minimum 0.35


def test_a_baseline_from_before_asks_for_a_new_pin_and_calls_nothing_loosened(small, tmp_path) -> None:
    put_rules(small, HAND)
    old = gate.snapshot_rules(small, drc=probe_drc)
    done = change(small, tmp_path / "rev", testpoint_probe_mm=0.5)
    out = Path(done["output_pcb"])
    graded = gate.verify_board(out, baseline=old, drc=fake_drc, **GRADE)
    assert graded["verdict"] == "INCOMPLETE" and any("dru_sha256" in r for r in graded["incomplete_reasons"])
    assert graded["rule_loosening"]["status"] == "none_found"
    [added] = graded["rule_changes"]["changes"]
    assert (added["rule"], added["change"], added["loosened"]) == (testpoint_rule.NAME, "rule_added", False)
    assert not any("loosen" in note for note in graded["notes"])
    again = gate.verify_board(out, baseline=done["baseline"], drc=fake_drc, **GRADE)
    assert not any("dru_sha256" in r for r in again["incomplete_reasons"])


OWN = "(version 1)\n" + testpoint_rule.render(0.5)
LOWER = "(version 1)\n" + testpoint_rule.render(0.4)
FRONT = HAND.replace("(version 1)\n", OWN)
BROKEN = HAND + '(rule "bad" (constraint clearence (min 1mm)))\n'
MECHANICAL = HAND.replace("physical", "mechanical")


@pytest.mark.parametrize(("old", "new", "status"), [
    (None, OWN, "none_found"),
    (HAND, FRONT, "none_found"),
    (LOWER, OWN, "none_found"),
    (OWN, LOWER, "loosened"),
    (OWN, "(version 1)\n", "unproven"),
    (HAND, HAND + testpoint_rule.render(0.5), "unproven"),  # behind a wider rule, which it lowers
    (HAND, FRONT.replace("0.9mm", "0.8mm"), "loosened"),  # something else changed as well
    (HAND, FRONT.replace("# mine\n", "").replace('(rule "width" (constraint track_width (min 0.1mm)))\n', ""), "unproven"),
    (HAND, FRONT.replace("A.Net != B.Net", "A.Net == B.Net"), "unproven"),  # its name and markers, another condition
    (BROKEN, BROKEN.replace("(version 1)\n", OWN), "unproven"),  # KiCad reads neither file
    (HAND, FRONT.replace("(min 0.5mm)", "(min 0.5mm)) (severity ignore"), "unproven"),
])  # fmt: skip
def test_only_the_rule_alone_is_no_loosening(small, tmp_path, old, new, status) -> None:
    if old is not None:
        put_rules(small, old)
    pin = gate.snapshot_rules(small, drc=probe_drc)
    put_rules(small, new)
    found = rule_loosening.diff(pin, gate.snapshot_rules(small, drc=probe_drc), new, current_variables=pin["text_variables"])
    assert found["status"] == status, found["changes"]
    added = [c["loosened"] for c in dru_diff.diff_rules(old, new)["changes"] if c["change"] == "rule_added"]
    assert added == ([False] if status == "none_found" and old != LOWER else [None] * len(added))


def test_removing_and_lowering_are_loosenings_and_removing_restores_the_file(small, tmp_path) -> None:
    put_rules(small, HAND)
    out = Path(change(small, tmp_path / "rev", testpoint_probe_mm=0.5)["output_pcb"])
    for value in (0, 0.4):
        refused = board_rules.propose_board_rules(out, testpoint_probe_mm=value, output_dir=tmp_path / "x")
        assert refused["status"] == "refused" and refused["loosened"][0]["before"] == 0.5 and refused["revision_token"] is None
    assert board_rules.propose_board_rules(out, testpoint_probe_mm=0.5)["status"] == "nothing_to_do"
    assert board_rules.propose_board_rules(small, testpoint_probe_mm=0)["status"] == "nothing_to_do"
    wider = change(out, tmp_path / "wider", testpoint_probe_mm=0.6)
    assert testpoint_rule.read(rules_of(Path(wider["output_pcb"]))).mm == 0.6 and wider["loosened"] == []
    gone = change(out, tmp_path / "gone", testpoint_probe_mm=0, allow_loosen=True)
    assert rules_of(Path(gone["output_pcb"])) == HAND and gone["testpoint_probe_written_mm"] is None


def test_it_stands_beside_the_pair_rules(small, tmp_path) -> None:
    pair = [{"a": "Default", "b": "Default", "clearance": 0.3}]
    both = Path(change(small, tmp_path / "both", testpoint_probe_mm=0.5, pair_clearances=pair)["output_pcb"])
    assert [r.name for r in dru.parse(rules_of(both))[0]] == [testpoint_rule.NAME, dru.pair_name("Default", "Default")]
    less = change(both, tmp_path / "less", testpoint_probe_mm=0, allow_loosen=True)
    assert [r.name for r in dru.parse(rules_of(Path(less["output_pcb"])))[0]] == [dru.pair_name("Default", "Default")]
    other = change(both, tmp_path / "other", pair_clearances=[{**pair[0], "clearance": 0.4}])
    assert testpoint_rule.read(rules_of(Path(other["output_pcb"]))).mm == 0.5


@pytest.mark.parametrize("hand", [HAND, MECHANICAL], ids=["physical", "mechanical"])
def test_what_the_proposal_says(small, tmp_path, hand) -> None:
    put_rules(small, hand)
    proposal = board_rules.propose_board_rules(small, testpoint_probe_mm=0.5, output_dir=tmp_path / "rev")
    told = proposal["testpoint_probe"]
    assert (told["before_mm"], told["after_mm"], told["testpoints_found"]) == (None, 0.5, 1) and "pin_rule_baseline" in told["pin_again"]
    assert proposal["loosened"] == [] and any("['mine'] of the same type" in w for w in proposal["warnings"])
    bare = board(tmp_path / "bare", part("R1", 100, 40, 3))
    assert any("no test point" in w for w in board_rules.propose_board_rules(bare, testpoint_probe_mm=0.5)["warnings"])


@pytest.mark.parametrize("value", [-0.1, float("nan"), True, "0.5", 0.12345, 101])
def test_a_distance_that_cannot_be_written_is_an_error(small, value) -> None:
    result = board_rules.propose_board_rules(small, testpoint_probe_mm=value)
    assert result["status"] == "error" and "testpoint_probe_mm" in result["reason"]


@pytest.mark.parametrize(("text", "reason"), [
    (OWN.replace("TP3*", "TP*"), "changed by hand"),
    (OWN + testpoint_rule.END + "\n", "do not pair up"),
    (OWN.replace("(version 1)\n", "(version 1)\n# x\r"), "changed by hand"),  # KiCad's comment runs on over the begin line
    (HAND + testpoint_rule.render(0.5), "stands after"),
    (MECHANICAL + testpoint_rule.render(0.5), "stands after"),
    ('(rule "a" (constraint track_width (min 0.1mm)))\n(version 1)\n', "before the (version N) line"),
    ('(version 1) (rule "a"\n (constraint track_width (min 0.1mm)))\n', "(version N) and nothing else"),
])  # fmt: skip
def test_a_file_it_cannot_place_the_rule_in_is_left_alone(small, text, reason) -> None:
    put_rules(small, text)
    before = digest(small.parent)
    result = board_rules.propose_board_rules(small, testpoint_probe_mm=0.6)
    assert result["status"] == "error" and reason in result["reason"] and digest(small.parent) == before


def test_line_ends_and_a_version_line_without_one() -> None:
    crlf = testpoint_rule.with_distance(HAND.replace("\n", "\r\n"), 0.5)
    assert crlf == FRONT.replace("\n", "\r\n") and testpoint_rule.with_distance(crlf, 0) == HAND.replace("\n", "\r\n")
    assert testpoint_rule.with_distance("(version 1)", 0.5) == OWN
    assert dru.parse(OWN)[2] == []


@pytest.mark.parametrize(("old", "new", "what"), [
    ("(min 0.5mm)", "(min 0.4mm)", "test point rule"),
    ("0.9mm", "0.8mm", "outside the managed block"),
])  # fmt: skip
def test_a_corrupted_write_is_not_verified_and_leaves_nothing(small, tmp_path, monkeypatch, old, new, what) -> None:
    put_rules(small, HAND)
    proposal = board_rules.propose_board_rules(small, testpoint_probe_mm=0.5, output_dir=tmp_path / "rev")
    save = write_layer.save_bytes
    monkeypatch.setattr(write_layer, "save_bytes", lambda data, path, **k: save(data.replace(old.encode(), new.encode()), path, **k))
    result = board_rules.confirm_board_rules(small, proposal["revision_token"], drc=probe_drc, **GRADE)
    assert result["status"] != "applied" and "write_not_verified" in str(result) and what in str(result)
    assert not (tmp_path / "rev").exists()


def test_kicad_and_the_reader_are_asked_about_the_file_with_the_rule(small, tmp_path, monkeypatch) -> None:
    asked = []

    def drc(path, **kwargs):
        asked.append(rules_of(Path(path)))
        return probe_drc(path, **kwargs)

    assert change(small, tmp_path / "rev", drc, testpoint_probe_mm=0.5)["rules_file_loaded_by_kicad"] is True
    assert any("boardproof_probe" in text and text.startswith(OWN) for text in asked)
    # a board without track, via or hole, on which KiCad cannot be asked: the reader's defects stand
    monkeypatch.setattr(testpoint_rule, "CONDITION", "====")
    monkeypatch.setattr(dru, "load_probe", lambda *_a, **_k: {"loaded": None, "reason": "nothing to fire on"})
    proposal = board_rules.propose_board_rules(small, testpoint_probe_mm=0.5, output_dir=tmp_path / "bad")
    result = board_rules.confirm_board_rules(small, proposal["revision_token"], drc=probe_drc, **GRADE)
    assert "write_not_verified" in str(result) and "defects" in str(result) and not (tmp_path / "bad").exists()


def test_a_file_kicad_does_not_load_is_not_written(tmp_path) -> None:
    small_with_track = board(tmp_path / "t", *CASES[:2], seg(120, 40, 125, 40, 3))
    put_rules(small_with_track, HAND + '(rule "bad" (constraint clearence (min 1mm)))\n')
    proposal = board_rules.propose_board_rules(small_with_track, testpoint_probe_mm=0.5, output_dir=tmp_path / "rev")
    result = board_rules.confirm_board_rules(small_with_track, proposal["revision_token"], drc=probe_drc, **GRADE)
    assert result["status"] != "applied" and "does not load" in str(result) and not (tmp_path / "rev").exists()


def test_track_widening_leaves_out_this_rule_only(small) -> None:
    put_rules(small, FRONT)
    assert [r.name for r in track_widening._rule_blocks(small)[0]] == ["mine", "width"]
    for old, new in ((" && A.Type == 'Pad'", ""), ("(min 0.5mm))", "(min 0.5mm)) (layer outer)")):  # the same name, another rule
        put_rules(small, FRONT.replace(old, new))
        assert [r.name for r in track_widening._rule_blocks(small)[0]] == [testpoint_rule.NAME, "mine", "width"]


@pytest.mark.asyncio
async def test_the_tool_passes_the_distance_on(small) -> None:
    async with Client(build_server(), mode="auto") as client:
        answer = await client.call_tool("propose_board_rules", {"pcb_path": str(small), "testpoint_probe_mm": 0.5})
    assert '"after_mm":0.5' in answer.content[0].text.replace(" ", "")
