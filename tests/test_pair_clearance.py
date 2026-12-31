"""Which rule holds two nets apart, proven against ``kicad-cli pcb drc`` (GitHub issue 896).

Every unordered pair of five nets of the golden board gets two tracks of its own, 0.01 mm apart, away from
everything else: KiCad's violation for them states the clearance it applies to that pair.
"""

from __future__ import annotations

import copy
import importlib.util
import itertools
import random
import re
from pathlib import Path

import pytest

from boardproof import board_rules, dru, pair_clearance, raw_geometry, write_layer
from boardproof.kicad_cli import run_drc
from tests._kicad_faults import write_unchecked
from tests.test_board_rules import _build, _read_pro, _write_pro

NETS = ["GND", "Net-(D1-K)", "Net-(J2-Pin_2)", "Net-(U1-PA1)", "VCC"]
PAIRS = list(itertools.combinations(NETS, 2))
GND, D1, J2, PA1, VCC = NETS
_UUID = "55555555-0000-4000-8000-{:06d}{:06d}"


def _plant(dest: Path, renamed: dict[str, str] | None = None) -> Path:
    """``renamed``: nets of the board under other names (the planted pairs keep their places)."""
    from kicad_tools.schema import PCB
    from kicad_tools.sexp import SExp

    pcb = _build(dest, tracks=False)
    numbers = {name: number for number, name in raw_geometry.net_table(write_layer.load(pcb)).items()}
    board = PCB.load(pcb)
    for i, pair in enumerate(PAIRS):
        for j, net in enumerate(pair):
            y = 200 + i * 5 + j * 0.26
            seg = SExp.list("segment")
            for node in (SExp.list("start", 130, y), SExp.list("end", 140, y), SExp.list("width", 0.25),
                         SExp.list("layer", "F.Cu"), SExp.list("net", numbers[net]), SExp.list("uuid", _UUID.format(i, j))):
                seg.append(node)
            board._sexp.append(seg)
    write_layer.save_pcb(board, pcb)
    if renamed:
        root = write_layer.load(pcb)

        def walk(node) -> None:
            for child in node.children:
                if child.is_atom:
                    continue
                if child.name == "net":
                    for at, atom in enumerate(child.children):
                        if atom.is_atom and atom.value in renamed:
                            write_layer.set_string(child, at, renamed[atom.value])
                walk(child)

        walk(root)
        write_layer.save(root, pcb)
    return pcb


def _project(pcb: Path, classes: dict[str, tuple[float | None, int]], patterns: list[tuple[str, str]],
             *, default: float = 0.2, minimum: float = 0.0) -> None:
    """``classes``: name -> (clearance, priority); ``patterns``: (class, net)."""
    data = _read_pro(pcb)
    definitions = data["net_settings"]["classes"]
    base = next(c for c in definitions if c["name"] == "Default")
    base["clearance"] = default
    definitions[:] = [base]
    for name, (clearance, priority) in classes.items():
        entry = copy.deepcopy(base)
        entry.update(name=name, priority=priority)
        if clearance is None:
            del entry["clearance"]
        else:
            entry["clearance"] = clearance
        definitions.append(entry)
    data["net_settings"]["netclass_patterns"] = [{"netclass": c, "pattern": n} for c, n in patterns]
    data["board"]["design_settings"]["rules"]["min_clearance"] = minimum
    _write_pro(pcb, data)


def _rule(name: str, mm: float, condition: str | None = None, extra: str = "") -> str:
    lines = f'(rule "{name}"\n' + (f'  (condition "{condition}")\n' if condition else "") + extra
    return lines + f"  (constraint clearance (min {dru.format_mm(mm) if mm else '0mm'})))\n"


def _rules_file(pcb: Path, *rules: str) -> None:
    text = "(version 1)\n" + "".join(rules)
    write_layer.save_bytes(text.encode("utf-8"), pcb.with_suffix(".kicad_dru"), verify=lambda _written: None)


def _measured(pcb: Path) -> dict[tuple[str, str], float]:
    """The clearance KiCad states for each planted pair; 0.0 when it reports no error for it."""
    out = dict.fromkeys(PAIRS, 0.0)
    for violation in run_drc(pcb, refill_zones=False, schematic_parity=False)["violations"]:
        ids = [item.get("uuid", "") for item in violation.get("items", [])]
        if violation["type"] != "clearance" or violation["severity"] != "error" or len(ids) != 2:
            continue
        if not all(i.startswith("55555555") for i in ids) or ids[0][-12:-6] != ids[1][-12:-6]:
            continue
        figure = re.search(r"(\d+[.,]\d+) mm", violation["description"])
        out[PAIRS[int(ids[0][-12:-6])]] = float(figure[1].replace(",", "."))
    return out


def _predicted(pcb: Path) -> dict[tuple[str, str], set[float]]:
    """Every value ``pair_clearance`` holds possible for each planted pair."""
    data = _read_pro(pcb)
    text = pcb.with_suffix(".kicad_dru")
    rules = dru.parse(text.read_text(encoding="utf-8"))[0] if text.is_file() else []
    sides = board_rules._sides(data, set(NETS))
    rules = pair_clearance.read(rules)
    minimum = board_rules._board_minimum(data, {})
    out = {}
    for a, b in PAIRS:
        state = pair_clearance.state(rules, sides[a], sides[b], minimum)
        out[a, b] = {state.resolve(assumed)[0] for assumed in pair_clearance.cases([state])}
    return out


# --- the resolver against KiCad on random rule sets ------------------------------------

_VALUES = [0.1, 0.15, 0.2, 0.3, 0.45, 0.6, 0.8]
_CLASS_NAMES = ["HV", "Sig/1", "A (x)"]


def _wild(rng: random.Random, name: str) -> str:
    """``name`` with a wildcard or two, perhaps in the other case."""
    at = rng.randrange(len(name))
    text = rng.choice([name[:at] + "*", "*" + name[at:], name[:at] + "?" + name[at + 1:], name + "?", name[:at] + "*" + name[at:]])
    return rng.choice([text, text.lower(), text.upper()])


def _random_rule(rng: random.Random, index: int) -> str:
    a, b = rng.choice([*_CLASS_NAMES, "Default"]), rng.choice([*_CLASS_NAMES, "Default"])
    condition = rng.choice([
        dru.pair_condition(a, b),
        f"A.NetClass == '{a.lower()}'",
        f"A.hasNetclass('{a}')",
        f"A.NetName == '{rng.choice(NETS)}'",
        f"A.NetName != '{rng.choice(NETS)}' && B.NetClass != '{b}'",
        f"A.NetClass == '{a}' || B.NetName == '{rng.choice(NETS)}'",
        f"A.Type == 'Track' && A.NetClass == '{a}'",
        f"A.Type == 'Via' && A.NetClass == '{a}'",
        f"A.NetName == '{_wild(rng, rng.choice(NETS))}'",
        f"A.NetName != '{_wild(rng, rng.choice(NETS))}' && B.NetClass == '{_wild(rng, a)}'",
        f"(A.NetClass == '{a}' || B.NetName == '{_wild(rng, rng.choice(NETS))}') && B.NetClass != '{b}'",
        None,
    ])
    severity = rng.choice(["", "", "", "  (severity ignore)\n", "  (severity warning)\n"])
    return _rule(f"r{index}", rng.choice([0.0, *_VALUES]), condition, severity)


@pytest.mark.parametrize("seed", range(24))
def test_the_resolver_agrees_with_kicad_on_random_rule_sets(tmp_path: Path, seed: int) -> None:
    rng = random.Random(seed)
    pcb = _plant(tmp_path / "p")
    classes = {n: (rng.choice([None, *_VALUES]), rng.randrange(3)) for n in _CLASS_NAMES}
    patterns = [(c, n) for n in NETS for c in rng.sample(_CLASS_NAMES, rng.choice([0, 1, 1, 2, 3]))]
    _project(pcb, classes, patterns, default=rng.choice(_VALUES), minimum=rng.choice([0.0, 0.25]))
    _rules_file(pcb, *(_random_rule(rng, i) for i in range(rng.randrange(1, 6))))
    measured, predicted = _measured(pcb), _predicted(pcb)
    wrong = {p: (measured[p], predicted[p]) for p in PAIRS if not any(abs(measured[p] - v) < 1e-6 for v in predicted[p])}
    assert wrong == {}


@pytest.mark.parametrize("pattern", [
    "VCC?", "VC?", "?CC", "v*", "*", "*c", "V??", "V?C*", "net-(?1-k)", "NET-(*", "*-pin_2)", "Net-(D1-K)*",
])
def test_wildcards_in_a_net_name_are_read_as_kicad_reads_them(tmp_path: Path, pattern: str) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {}, [])
    _rules_file(pcb, _rule("wild", 0.6, f"A.NetName == '{pattern}'"))
    measured, predicted = _measured(pcb), _predicted(pcb)
    assert {p: {measured[p]} for p in PAIRS} == predicted


# --- the named cases through propose and confirm ----------------------------------------


def _named(entries: list[dict], nets: list[str] = NETS) -> set[tuple[str, str]]:
    """The planted pairs that a list of entries names."""
    out = set()
    for entry in entries:
        apart = [set(p) for p in entry.get("except_pairs", [])]
        for x, y in itertools.product(entry["nets_a"], entry["nets_b"]):
            if x != y and x in nets and y in nets and {x, y} not in apart:
                out.add(tuple(sorted((x, y), key=nets.index)))
    return out


def _unsure(result: dict) -> set[tuple[str, str]]:
    return _named(result["not_worked_out"])


def _pair_entries(result: dict) -> list[dict]:
    return [e for e in result["loosened"] if e.get("kind") == "net_pair"]


def _run(pcb: Path, tmp_path: Path, name: str, **spec) -> tuple[dict, dict, set]:
    """Propose and confirm with ``allow_loosen``, then ask KiCad: ``(proposal, applied, pairs that got smaller)``.
    Every pair KiCad shows as smaller is named in ``loosened``, and no other; without the flag they refuse."""
    before = _measured(pcb)
    proposal = board_rules.propose_board_rules(pcb, output_dir=tmp_path / name, allow_loosen=True, **spec)
    assert proposal["status"] == "proposed", proposal
    applied = board_rules.confirm_board_rules(pcb, proposal["revision_token"], parity="required", drc=run_drc)
    assert applied["status"] == "applied", applied
    after = _measured(Path(applied["output_pcb"]))
    smaller = {p for p in PAIRS if after[p] < before[p] - 1e-6}
    for result in (proposal, applied):
        assert _named(_pair_entries(result)) == smaller, (smaller, _pair_entries(result))
        for entry in _pair_entries(result):
            for pair in _named([entry]):
                assert (entry["before"], entry["after"]) == pytest.approx((before[pair], after[pair])), pair
    if smaller:
        refused = board_rules.propose_board_rules(pcb, output_dir=tmp_path / f"{name}_no", **spec)
        assert refused["status"] == "refused", refused
    for result in (proposal, applied):
        for entry in result["below_requested"]:
            for pair in _named([entry]):
                assert after[pair] < entry["asked"], (entry, after[pair])
    return proposal, applied, smaller


def test_a_class_raised_over_an_older_pair_rule_names_the_pairs_it_does_not_reach(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("older", 0.3, dru.pair_condition("Default", "HV")))
    proposal, _applied, smaller = _run(pcb, tmp_path, "r", netclasses=[{"name": "HV", "clearance": 3.0}])
    assert smaller == set()
    short = proposal["below_requested"]
    assert _named(short) == {(n, VCC) for n in NETS[:-1]}
    assert {(e["after"], e["wins"], e["asked_by"]) for e in short} == {(0.3, "rule 'older'", "netclass HV")}
    assert any("below_requested" in w for w in proposal["warnings"])
    assert not any("on top of" in w for w in proposal["warnings"])


def test_a_second_pair_rule_on_a_net_in_two_classes_is_a_loosening(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0), "ZZ": (0.2, 1)}, [("HV", VCC), ("ZZ", VCC)])
    first = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "one", pair_clearances=[{"a": "HV", "b": "Default", "clearance": 3.0}])
    one = board_rules.confirm_board_rules(pcb, first["revision_token"], parity="required", drc=run_drc)
    _proposal, _applied, smaller = _run(
        Path(one["output_pcb"]), tmp_path, "two", pair_clearances=[{"a": "ZZ", "b": "Default", "clearance": 0.3}]
    )
    assert smaller == {(n, VCC) for n in NETS[:-1]}


def test_two_pair_rules_of_one_request_say_which_of_them_wins(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0), "ZZ": (0.2, 1)}, [("HV", VCC), ("ZZ", VCC)])
    proposal, _applied, _smaller = _run(pcb, tmp_path, "r", pair_clearances=[
        {"a": "HV", "b": "Default", "clearance": 3.0}, {"a": "ZZ", "b": "Default", "clearance": 0.3}])
    short = [e for e in proposal["below_requested"] if e["asked"] == 3.0]
    assert _named(short) == {(n, VCC) for n in NETS[:-1]}
    assert {e["wins"] for e in short} == {f"rule '{dru.pair_name('Default', 'ZZ')}'"}


def test_a_net_in_three_classes(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0), "Mid": (0.45, 1), "Low": (0.3, 2)}, [("HV", VCC), ("Mid", VCC), ("Low", VCC), ("Mid", GND)])
    _rules_file(pcb, _rule("hand", 0.8, dru.pair_condition("Low", "Default")))
    _proposal, _applied, smaller = _run(pcb, tmp_path, "r", pair_clearances=[{"a": "Mid", "b": "Default", "clearance": 0.15}])
    # the managed block now wins over the hand-written rule before it: both nets of class Mid get closer to the rest
    assert smaller == {tuple(sorted((n, x), key=NETS.index)) for x in (GND, VCC) for n in (D1, J2, PA1)}
    pcb2 = _plant(tmp_path / "q")
    _project(pcb2, {"HV": (0.6, 0), "Mid": (0.45, 1), "Low": (0.3, 2)}, [("HV", VCC), ("Mid", VCC), ("Low", VCC)])
    _rules_file(pcb2, _rule("hand", 0.8, dru.pair_condition("Low", "Default")))
    _proposal, _applied, smaller = _run(pcb2, tmp_path, "s", pair_clearances=[{"a": "HV", "b": "Default", "clearance": 0.15}])
    assert smaller == {(n, VCC) for n in NETS[:-1]}


def test_a_hand_written_rule_after_the_managed_block_wins(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0)}, [("HV", VCC)])
    block = dru.render_block({("Default", "HV"): 0.45})
    _rules_file(pcb, block, _rule("late", 0.3, "A.NetName == 'VCC'"))
    proposal, _applied, smaller = _run(pcb, tmp_path, "r", pair_clearances=[{"a": "HV", "b": "Default", "clearance": 0.8}])
    assert smaller == set()
    assert _named(proposal["below_requested"]) == {(n, VCC) for n in NETS[:-1]}
    assert {e["wins"] for e in proposal["below_requested"]} == {"rule 'late'"}


def test_class_names_with_special_characters(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    odd, other = "HV/1 (mains) [x]{y}|#.", "Ü && ~z"
    _project(pcb, {odd: (0.25, 0), other: (0.2, 1)}, [(odd, VCC), (other, VCC)])
    _rules_file(pcb, _rule("hand", 0.8, dru.pair_condition(odd, "Default")))
    _proposal, _applied, smaller = _run(pcb, tmp_path, "r", pair_clearances=[{"a": other, "b": "Default", "clearance": 0.3}])
    assert smaller == {(n, VCC) for n in NETS[:-1]}


def test_a_net_moved_to_another_class_takes_other_rules(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 1), "New": (0.3, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("wide", 0.8, dru.pair_condition("HV", "Default")), _rule("narrow", 0.1, "A.NetClass == 'New'"))
    _proposal, _applied, smaller = _run(pcb, tmp_path, "r", netclasses=[{"name": "New", "priority": 0, "nets": [VCC]}])
    assert smaller == {(n, VCC) for n in NETS[:-1]}


def test_a_raised_board_minimum_under_a_rule_is_named(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {}, [])
    _rules_file(pcb, _rule("small", 0.15, "A.NetName == 'VCC'"))
    proposal, _applied, smaller = _run(pcb, tmp_path, "r", min_clearance=0.6)
    assert smaller == set()
    assert _named(proposal["below_requested"]) == {(n, VCC) for n in NETS[:-1]}


def test_a_rule_that_cannot_be_evaluated_is_counted_both_ways(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    # KiCad applies it to tracks; the reader of conditions does not say so for a pair of nets
    _rules_file(pcb, _rule("tracks", 0.1, "A.Type == 'Track' && A.NetName == 'VCC'"))
    assert set(_measured(pcb)[p] for p in PAIRS if VCC in p) == {0.1}
    proposal = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", netclasses=[{"name": "HV", "clearance": 0.8}])
    assert proposal["status"] == "proposed", proposal  # the same rule before and after: nothing gets smaller
    assert {tuple(e["unproven_rules"]) for e in proposal["below_requested"]} == {("rule 'tracks'",)}
    assert {e["certain"] for e in proposal["below_requested"]} == {False}
    assert proposal["not_worked_out"] == []
    lower = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "s", netclasses=[{"name": "HV", "clearance": 0.3}])
    assert lower["status"] == "refused" and _pair_entries(lower) == [], lower  # may apply: not claimed as smaller
    assert _unsure(lower) == {(n, VCC) for n in NETS[:-1]}


def test_a_pair_rule_for_a_class_without_nets_warns(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"Empty": (0.25, 0)}, [])
    proposal = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", pair_clearances=[{"a": "Empty", "b": "Default", "clearance": 0.6}])
    assert proposal["status"] == "proposed", proposal
    assert any("no net of the board is in net class(es) ['Empty']" in w for w in proposal["warnings"]), proposal["warnings"]


def test_a_rules_file_with_a_defect_is_judged_without_its_rules_too(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("masks", 0.1, "A.NetName == 'VCC'"), "(rule broken (constraint no_such_type (min 1mm)))\n")
    assert set(_measured(pcb)[p] for p in PAIRS if VCC in p) == {0.6}  # KiCad drops the whole file
    lower = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", netclasses=[{"name": "HV", "clearance": 0.3}])
    assert lower["status"] == "refused" and _pair_entries(lower) == [], lower
    assert _unsure(lower) == {(n, VCC) for n in NETS[:-1]}
    assert any("not read, so what it holds apart" in w for w in lower["warnings"])


# --- what the first review found ---------------------------------------------------------

_MOVE = [{"name": "New", "priority": 0, "nets": [VCC]}]


def _refused(pcb: Path, tmp_path: Path, **spec) -> dict:
    result = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "rev", **spec)
    assert result["status"] == "refused", result
    return result


@pytest.mark.parametrize("condition", ["A.Net_Class == 'HV'", "A.Type == 'Track' && A.NetName == 'VCC'"])
def test_an_unsure_rule_is_not_the_same_after_a_net_changed_class(tmp_path: Path, condition: str) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 1), "New": (0.25, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("unsure", 0.8, condition))
    assert _unsure(_refused(pcb, tmp_path, netclasses=_MOVE)) >= {(n, VCC) for n in NETS[:-1]}


def test_a_text_variable_in_the_rules_file_leaves_every_changed_pair_open(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0)}, [("HV", VCC)])
    data = _read_pro(pcb)
    data["text_variables"] = {"MYNET": VCC}
    _write_pro(pcb, data)
    _rules_file(pcb, _rule("wide", 3.0, "A.NetName == '${MYNET}'"))
    assert {_measured(pcb)[p] for p in PAIRS if VCC in p} == {3.0}
    result = _refused(pcb, tmp_path, pair_clearances=[{"a": "HV", "b": "Default", "clearance": 0.3}])
    assert _unsure(result) >= {(n, VCC) for n in NETS[:-1]} and _pair_entries(result) == []


@pytest.mark.parametrize("net", [GND, VCC])
def test_below_requested_does_not_depend_on_which_net_was_named(tmp_path: Path, net: str) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.8, 0)}, [("HV", GND), ("HV", VCC)])
    _rules_file(pcb, _rule("low", 0.3, dru.pair_condition("HV", "Default")))
    result = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", netclasses=[{"name": "HV", "nets": [net], "track_width": 0.4}])
    assert _named(result["below_requested"]) == {tuple(sorted((net, n), key=NETS.index)) for n in (D1, J2, PA1)}


def test_a_rule_of_some_layers_may_apply(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("inner", 0.1, "A.NetName == 'VCC'", '  (layer "B.Cu")\n'))
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.3}])
    assert _pair_entries(result) == [] and _unsure(result) == {(n, VCC) for n in NETS[:-1]}


def test_more_rules_than_can_be_walked_are_not_worked_out(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, *(_rule(f"t{i}", 0.1 + i / 100, f"A.Type == 'Track' && A.Width > {i}mm") for i in range(12)))
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.3}])
    assert _unsure(result) >= {(n, VCC) for n in NETS[:-1]}
    raised = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "up", netclasses=[{"name": "HV", "clearance": 0.8}])
    assert raised["status"] == "proposed" and raised["not_worked_out"] == [], raised  # the same rules over a higher value


def test_a_clearance_of_its_own_on_a_footprint_is_warned_about(tmp_path: Path) -> None:
    from kicad_tools.sexp import SExp

    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.25, 0)}, [("HV", VCC)])
    root = write_layer.load(pcb)
    footprint = next(c for c in root.children if not c.is_atom and c.name == "footprint")
    footprint.append(SExp.list("clearance", 0.1))
    write_layer.save(root, pcb)
    result = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", netclasses=[{"name": "HV", "clearance": 0.6}])
    assert any("clearance setting of their own" in w for w in result["warnings"]), result["warnings"]


# --- differential pairs (issue 890's rule, in the comparison) ------------------------------

_DIFF = {GND: "/D_P", D1: "/D_N"}
_DIFF_NETS = [_DIFF.get(n, n) for n in NETS]


def _diff_project(pcb: Path, classes: dict[str, tuple[float, float]], member: str) -> None:
    """``classes``: name -> (clearance, pair gap); both nets of the pair are in ``member``."""
    _project(pcb, {n: (c, i) for i, (n, (c, _gap)) in enumerate(classes.items())}, [(member, "/D_P"), (member, "/D_N")])
    data = _read_pro(pcb)
    for entry in data["net_settings"]["classes"]:
        if entry["name"] in classes:
            entry["diff_pair_gap"] = classes[entry["name"]][1]
    _write_pro(pcb, data)


def _diff_measured(pcb: Path) -> dict:
    return {(_DIFF.get(a, a), _DIFF.get(b, b)): value for (a, b), value in _measured(pcb).items()}


@pytest.mark.parametrize("rule_mm", [None, 0.6, 0.05])
def test_a_differential_pair_is_held_by_its_gap_unless_a_rule_matches(tmp_path: Path, rule_mm: float | None) -> None:
    pcb = _plant(tmp_path / "p", _DIFF)
    _diff_project(pcb, {"HV": (0.5, 0.15)}, "HV")
    if rule_mm:
        _rules_file(pcb, _rule("pair", rule_mm, "A.NetName == '/D_P'"))
    data = _read_pro(pcb)
    rules = pair_clearance.read(dru.parse(pcb.with_suffix(".kicad_dru").read_text())[0]) if rule_mm else []
    sides = board_rules._sides(data, set(_DIFF_NETS))
    state = pair_clearance.state(rules, sides["/D_P"], sides["/D_N"], 0.0)
    assert state.resolve(set())[0] == _diff_measured(pcb)["/D_P", "/D_N"] == (rule_mm or 0.15)


def test_a_pair_moved_to_a_class_with_a_smaller_gap_is_a_loosening(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p", _DIFF)
    _diff_project(pcb, {"Wide": (0.5, 0.5), "Narrow": (0.5, 0.1)}, "Wide")
    result = _refused(pcb, tmp_path, netclasses=[{"name": "Narrow", "priority": 0, "nets": ["/D_P", "/D_N"]}])
    assert _named(_pair_entries(result), _DIFF_NETS) == {("/D_P", "/D_N")}
    assert [(e["before"], e["after"]) for e in _pair_entries(result)] == [(0.5, 0.1)]


def test_a_class_raised_does_not_reach_the_pair_gap(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p", _DIFF)
    _diff_project(pcb, {"HV": (0.5, 0.25)}, "HV")
    proposal = board_rules.propose_board_rules(pcb, output_dir=tmp_path / "r", netclasses=[{"name": "HV", "clearance": 3.0}])
    assert proposal["status"] == "proposed", proposal
    pair = [e for e in proposal["below_requested"] if ("/D_P", "/D_N") in _named([e], _DIFF_NETS)]
    assert [(e["after"], e["wins"], e["certain"]) for e in pair] == [(0.25, "differential pair gap", True)]
    assert ("/D_P", "/D_N") in _diff_measured(pcb) and _diff_measured(pcb)["/D_P", "/D_N"] == 0.25


def test_a_net_class_in_the_board_file_leaves_every_change_open(tmp_path: Path) -> None:
    from kicad_tools.sexp import SExp

    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    root = write_layer.load(pcb)
    root.append(SExp.list("net_class", "Default"))
    write_unchecked(root, pcb)  # an old board's node, which kicad-cli does not load in this board's format
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.3}])
    assert _pair_entries(result) == [] and _unsure(result) >= {(n, VCC) for n in NETS[:-1]}


@pytest.mark.parametrize("tail", [" # trailing words\n", "# comment\r(rule x (constraint clearance (min 1mm)))\n"])
def test_a_file_kicad_may_read_differently_proves_nothing(tmp_path: Path, tail: str) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"Top": (0.2, 0), "HV": (0.6, 1)}, [("Top", GND), ("HV", GND), ("HV", VCC)])
    # every condition here is certain: only the file as a whole is in doubt
    _rules_file(pcb, _rule("a", 0.1, "A.NetName == 'VCC'").rstrip("\n") + tail)
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.8}])
    assert _pair_entries(result) == [] and _unsure(result) >= {(n, VCC) for n in NETS[:-1]}
    assert result["below_requested"] and {e["certain"] for e in result["below_requested"]} == {False}


# a third net of the same class that sorts before the two of the pair: it stands for their group
_TRIO = {GND: "/D_P", D1: "/D_N", J2: "/A"}
_TRIO_NETS = [_TRIO.get(n, n) for n in NETS]


@pytest.mark.parametrize("narrow, pairs", [
    ((0.5, 0.1), {("/D_P", "/D_N")}),  # only the pair's gap falls
    ((0.3, 0.15), {("/D_P", "/A"), ("/D_N", "/A")}),  # only the clearance falls: the pair stays at its gap
])
def test_a_pair_among_other_nets_of_its_class_is_judged_alone(tmp_path: Path, narrow: tuple, pairs: set) -> None:
    pcb = _plant(tmp_path / "p", _TRIO)
    wide = (0.5, 0.5) if narrow[0] == 0.5 else (0.5, 0.15)
    _diff_project(pcb, {"Wide": wide, "Narrow": narrow}, "Wide")
    data = _read_pro(pcb)
    data["net_settings"]["netclass_patterns"].append({"netclass": "Wide", "pattern": "/A"})
    _write_pro(pcb, data)
    result = _refused(pcb, tmp_path, netclasses=[{"name": "Narrow", "priority": 0, "nets": ["/D_P", "/D_N", "/A"]}])
    trio = {"/A", "/D_P", "/D_N"}
    assert {p for p in _named(_pair_entries(result), _TRIO_NETS) if set(p) <= trio} == pairs
    if ("/D_P", "/D_N") not in pairs:
        assert ["/D_N", "/D_P"] in [p for e in _pair_entries(result) for p in e.get("except_pairs", [])]


@pytest.mark.parametrize("profile", [False, True])
def test_a_pair_whose_gap_is_not_decided_is_never_called_smaller(tmp_path: Path, profile: bool) -> None:
    pcb = _plant(tmp_path / "p", _DIFF)
    _project(pcb, {"X": (0.5, 0), "Y": (0.5, 1), "Z": (0.3 if profile else 0.5, 2)}, [("X", "/D_P"), ("Y", "/D_N")])
    data = _read_pro(pcb)
    for entry in data["net_settings"]["classes"]:
        # two different gaps, or one gap and a tuning profile
        entry["diff_pair_gap"] = 0.15 if profile or entry["name"] == "Z" else {"X": 0.1, "Y": 0.2}.get(entry["name"], 0.25)
        if profile and entry["name"] in ("X", "Y", "Z"):
            entry["tuning_profile"] = "fast"
    _write_pro(pcb, data)
    if profile:
        spec = [{"name": "X", "clearance": 0.3}, {"name": "Y", "clearance": 0.3}]
    else:
        spec = [{"name": "Z", "priority": 0, "nets": ["/D_P", "/D_N"]}]
    result = _refused(pcb, tmp_path, netclasses=spec)
    pair = ("/D_P", "/D_N")
    assert pair not in _named(_pair_entries(result), _DIFF_NETS)
    assert pair in _named(result["not_worked_out"], _DIFF_NETS)


# --- what a smaller pair follows from (the rung-1 driver approves loosenings one by one) -------


def _driver():
    spec = importlib.util.spec_from_file_location("rung1_driver", Path(__file__).parents[1] / "evals/rung1/build_rung1_layout.py")
    driver = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(driver)
    return driver


def _driver_keys(entries: list[dict]) -> set[tuple]:
    driver = _driver()
    return {driver._loosened_key(e) for e in entries}


_LOWERED = {"where": "netclass:Default", "key": "clearance", "before": 0.2, "after": 0.127}
_FOLLOWER = {"kind": "net_pair", "before": 0.2, "after": 0.127, "before_source": "net class Default",
             "after_source": "net class Default"}


@pytest.mark.parametrize("change, follows", [
    ({}, True),
    ({"after": 0.15}, True),  # another class holds it, above the lowered value
    ({"classes_changed": True}, False),
    ({"after_source": "rule 'x'"}, False),
    ({"after_source": "differential pair gap"}, False),
    ({"before_source": "rule 'x'"}, False),
    ({"after": 0.1}, False),  # ends below the value that was lowered
    ({"before": 0.3}, False),
])
def test_only_a_pair_that_follows_the_lowering_names_it(change: dict, follows: bool) -> None:
    assert board_rules._follows_from({**_FOLLOWER, **change}, [_LOWERED]) == (_LOWERED if follows else None)


def test_the_driver_passes_the_flag_for_approved_loosenings_only() -> None:
    probe = {"status": "refused", "loosened": [_LOWERED, {**_FOLLOWER, "follows_from": _LOWERED}]}
    flag = _driver()._flag_is_approved
    assert flag(probe)
    assert not flag({**probe, "not_worked_out": [{"kind": "net_pair"}]})
    assert not flag({**probe, "loosened": [*probe["loosened"], {**_FOLLOWER, "where": "net_pair:x", "key": "clearance"}]})
    assert not flag({**probe, "incoherent": [{}]})


@pytest.mark.parametrize("request_, rule", [
    ([{"name": "Default", "clearance": 0.127}, {"name": "Low", "priority": 0, "nets": [VCC]}], None),  # moved too
    ([{"name": "Default", "clearance": 0.127}], _rule("own", 0.1, "A.Type == 'Track'")),
])
def test_a_lowered_value_does_not_cover_what_else_makes_a_pair_smaller(tmp_path: Path, request_: list, rule: str | None) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 1), "Low": (0.1, 2)}, [("HV", VCC)])
    if rule:
        _rules_file(pcb, rule)
    result = _refused(pcb, tmp_path, netclasses=request_)
    assert not _driver()._flag_is_approved({**result, "loosened": [_LOWERED, *_pair_entries(result)]}), result["loosened"]


def test_a_defect_beside_a_part_kicad_may_read_differently_proves_nothing(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("a", 0.1, "A.NetName == 'VCC'").rstrip("\n") + " # trailing\n",
                '(rule "broken" (constraint clearance (min 0.5)))\n')
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.8}])
    assert _pair_entries(result) == [] and _unsure(result) >= {(n, VCC) for n in NETS[:-1]}


def test_a_pair_that_follows_a_lowered_value_is_that_loosening_and_no_other(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("own", 0.5, "A.NetName == 'GND' && B.NetName == 'Net-(D1-K)'"))
    result = _refused(pcb, tmp_path, netclasses=[{"name": "Default", "clearance": 0.127}])
    lowered = ("netclass:Default", "clearance", 0.2, 0.127)
    assert _pair_entries(result) and _driver_keys(result["loosened"]) == {lowered}


@pytest.mark.parametrize("request_", [
    {"netclasses": [{"name": "Low", "nets": [VCC]}]},  # the net changes its class
    {"pair_clearances": [{"a": "HV", "b": "Default", "clearance": 0.15}]},  # a rule takes over
])
def test_a_pair_that_gets_smaller_for_another_reason_is_not_covered_by_it(tmp_path: Path, request_: dict) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0), "Low": (0.15, 1)}, [("HV", VCC)])
    if "netclasses" in request_:
        request_ = {"netclasses": [{"name": "Low", "priority": 0, "nets": [VCC]}]}
        _project(pcb, {"HV": (0.6, 1), "Low": (0.15, 0)}, [("HV", VCC)])
    result = _refused(pcb, tmp_path, **request_)
    assert _pair_entries(result) and not any("follows_from" in e for e in _pair_entries(result))
    assert {k[0].split(":")[0] for k in _driver_keys(_pair_entries(result))} == {"net_pair"}


def test_a_file_kicad_drops_whole_holds_nothing_before_or_after(tmp_path: Path) -> None:
    pcb = _plant(tmp_path / "p")
    _project(pcb, {"HV": (0.6, 0)}, [("HV", VCC)])
    _rules_file(pcb, _rule("masks", 0.1, "A.NetName == 'VCC'"), '(rule "broken" (constraint clearance (min 0.5)))\n')
    assert {_measured(pcb)[p] for p in PAIRS if VCC in p} == {0.6}
    result = _refused(pcb, tmp_path, netclasses=[{"name": "HV", "clearance": 0.3}])
    assert _named(_pair_entries(result)) == {(n, VCC) for n in NETS[:-1]} and result["not_worked_out"] == []
    assert any("KiCad drops the whole rules file" in w and "without a unit" in w for w in result["warnings"]), result["warnings"]
