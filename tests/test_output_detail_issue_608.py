"""Short default answers of get_properties, delete_symbols, set_symbol_flags and replace_symbols (GitHub issue 608)."""

from __future__ import annotations

from boardproof import output_detail, sheet_editing
from tests import test_check_symbol_fields as _check
from tests import test_replace_symbols as _replace

root, tools, _template, project = _check.root, _check.tools, _check._template, _check.project
sheet = _replace.sheet


def test_long_lists_are_cut_and_detail_lists_all(project, tools, monkeypatch) -> None:
    monkeypatch.setattr(output_detail, "LIMIT", 1)
    assert "Nothing is truncated" not in tools["get_properties"].__doc__
    assert "counted in skipped_counts" in tools["check_symbol_fields"](str(project))["skipped_note"]
    short = tools["get_properties"](str(project))
    assert short["symbols_truncated"] and sum(len(e["symbols"]) for e in short["sheets"]) == 1 and "detail=true" in short["detail_note"]
    assert sum(len(e["symbols"]) for e in tools["get_properties"](str(project), detail=True)["sheets"]) == short["returned"] > 1
    flags = tools["set_symbol_flags"](str(project), [{"reference": "R1", "dnp": True}, {"reference": "R34", "dnp": True}], dry_run=True)
    assert len(flags["would_update"]) == 1 and flags["would_update_count"] == 2 and flags["would_update_by_action"] == {"changed": 2}
    gone = tools["delete_symbols"](str(project), [{"references": ["R1", "R34"]}], dry_run=True, allow_connectivity_change=True)
    assert len(gone["would_delete"]) == 1 and gone["would_delete_count"] == 2
    swap = [{"reference": "R1", "lib_id": "Device:R_US"}, {"reference": "R34", "lib_id": "Device:R_US"}]
    out = tools["replace_symbols"](str(project), swap, dry_run=True)
    assert out["ok"], out
    (row,) = out["would_replace"]
    assert "pins" not in row and row["pins_count"] == 2 and row["pin_map_count"] == 2 and out["would_replace_count"] == 2


def test_a_connectivity_change_keeps_the_pins_of_the_replaced_parts_and_counts_the_rest() -> None:
    result = {"connectivity": {"changes": {"count": 1, "items": [{"type": "split", "net": "GND", "pins": ["R1.2", "C1.1", "C2.1", "R11.2"], "now_on": ["GND", "X"]}]}}}
    sheet_editing._short_replace(result, "replaced", {"R1"})
    (change,) = result["connectivity"]["changes"]["items"]
    assert change == {"type": "split", "net": "GND", "pins": ["R1.2"], "other_pins_count": 3, "now_on": ["GND", "X"]}
    assert "3 pins" in result["detail_note"]


def test_a_refused_swap_keeps_its_own_pins_and_the_pin_that_lost_its_net(sheet) -> None:
    swap = [{"reference": "R1", "lib_id": "parts:Shifted"}]
    short, full = (_replace._replace(sheet, swap, detail=d)["connectivity"]["changes"]["items"] for d in (False, True))

    def listed(items):
        return [(c["type"], c.get("pins", [])) for c in items]

    orphaned = [pins for kind, pins in listed(full) if kind == "orphaned"]
    assert orphaned and [pins for kind, pins in listed(short) if kind == "orphaned"] == orphaned, short
    assert any(p.startswith("R1.") for _, pins in listed(short) for p in pins), short


def test_only_pins_that_stayed_together_are_cut() -> None:
    before = {"GND": frozenset({("C1", "1"), ("C2", "1"), ("C3", "1"), ("R1", "2")}), "SIG": frozenset({("U1", "1"), ("U2", "1")})}
    after = {"GND": frozenset({("C1", "1"), ("C2", "1")}), "X": frozenset({("C3", "1"), ("R1", "2")}), "A": frozenset({("U1", "1")})}
    assert sheet_editing._moved_pins(before, after) == {"C3.1", "R1.2", "U2.1"}
    after = {"GND": frozenset({("C1", "1")}), "N": frozenset({("C2", "1"), ("C3", "1"), ("R1", "2")})}
    assert sheet_editing._moved_pins({"GND": before["GND"]}, after) == {"C2.1", "C3.1", "R1.2"}
    after = {"GND": frozenset({("C1", "1"), ("C2", "1"), ("R1", "2")}), "X": frozenset({("C3", "1")})}
    assert sheet_editing._moved_pins({"GND": before["GND"]}, after) == {"C3.1"}


def test_delete_labels_answers_short(project, tools, monkeypatch) -> None:
    monkeypatch.setattr(output_detail, "LIMIT", 0)
    out = tools["delete_labels"](str(project.parent / "connectors.kicad_sch"), [{"pattern": "*"}], root_sch=str(project), dry_run=True, allow_connectivity_change=True)
    assert out["would_delete"] == [] and out["would_delete_count"] > 0 and "detail=true" in out["detail_note"], out


def test_a_refusal_keeps_the_replaced_parts_pins_also_when_they_did_not_move(sheet, monkeypatch) -> None:
    monkeypatch.setattr(sheet_editing, "_moved_pins", lambda before, after: set())
    out = _replace._replace(sheet, [{"reference": "R1", "lib_id": "parts:Shifted"}], detail=False)
    pins = [p for c in out["connectivity"]["changes"]["items"] if c["type"] == "split" for p in c["pins"]]
    assert pins and all(p.startswith("R1.") for p in pins) and "stayed together" in out.get("detail_note", ""), out


def test_a_refusal_keeps_a_moved_pin_of_another_part(sheet, monkeypatch) -> None:
    monkeypatch.setattr(sheet_editing, "_moved_pins", lambda before, after: {"R2.2"})
    out = _replace._replace(sheet, [{"reference": "R1", "lib_id": "parts:Shifted"}], detail=False)
    pins = [p for c in out["connectivity"]["changes"]["items"] if c["type"] == "split" for p in c["pins"]]
    assert "R2.2" in pins, out
