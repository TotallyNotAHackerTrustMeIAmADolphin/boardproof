"""Every registered tool that takes an object refuses a key it does not know, by name (issue 638).

``add_traces`` once dropped ``width`` (it reads ``width_mm``) and answered ``complete``. This file calls every tool
that has a parameter that is an object or a list of objects once, through the MCP client, with one key misspelt: the
first key of the first object in the tool's example that is not in ``FREE``. The tool must refuse, name the key, offer
the close match, and leave every file as it was.

* A new tool with such a parameter turns ``test_every_tool_that_takes_an_object_has_an_example`` red until it has an
  entry in ``EXAMPLES`` here; then the guard judges it.
* ``FREE`` lists the objects whose keys are the caller's own names (net names, references) or that are the result of
  another tool handed back, each with the reason. The guard cannot judge those by a made-up key.

What the guard does not see, because it makes one call per tool: the tool's other keys, a second object parameter of
the same tool (``slots`` beside ``keepouts``), an object nested in the first one (``pins`` of a sheet symbol, ``rect`` of
a keepout), another kind of the same list, and several unknown keys at once (``tests/test_spec_check.py`` has those for
the shared check). An unknown argument beside the parameters is ``tests/test_unknown_arguments.py`` (issue 645). ``ELSEWHERE``
below has single cases of these. The examples still hold these objects, so that ``FREE`` is whole and a wider run needs only another selection in ``JUDGED``.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from mcp.client.client import Client

from boardproof.argument_hints import _resolve
from boardproof.server import build_server
from boardproof.toolsets import project
from tests._fixture_copy import copy_fixture

FIXTURES = Path(__file__).parent / "fixtures"
PCB, SCH, HERE = "{pcb}", "{sch}", "{dir}"
R1 = [{"references": ["R1"]}]
BOX = {"x1": 45.72, "y1": 43.18, "x2": 55.88, "y2": 58.42}
PAGE = {"x_min": 0, "y_min": 0, "x_max": 300, "y_max": 300}
RECT = {"x": 101, "y": 101, "width": 1, "height": 1}
PART = {"manufacturer": "a", "mpn": "b", "provider": "lcsc"}

# One or more example calls per tool; together they hold every object the tool takes.
EXAMPLES: dict[str, list[dict[str, Any]]] = {
    # copper, outline, footprints
    "add_traces": [{"pcb_path": PCB, "specs": [{"start": [5, 5], "end": [8, 5], "width_mm": 0.4, "layer": "B.Cu", "net": "GND"}]}],
    "place_footprints": [{"pcb_path": PCB, "specs": [{"reference": "R1", "x": 3.0, "y": 4.0, "rotation": 0, "side": "front", "layer": "F.Cu"}]}],
    "place_footprints_at_edge": [{"pcb_path": PCB, "specs": [{"reference": "J1", "edge": "left", "offset_mm": 1.0, "along_mm": 5}]}],
    "propose_board_outline": [{"pcb_path": PCB, "outline": {"x": 100, "y": 60, "width": 100, "height": 80, "corner_radius": 1},
                               "mounting_holes": [{"reference": "H1", "x": 105, "y": 65, "keepout_radius_mm": 3, "footprint": "MountingHole:MountingHole_3.2mm_M3"}]}],
    "propose_board_rules": [
        {"pcb_path": PCB, "netclasses": [{"name": "Power", "clearance": 0.3, "track_width": 0.5, "priority": 1, "nets": ["GND"]}],
         "pair_clearances": [{"a": "Default", "b": "Default", "clearance": 1.0}]},
        {"pcb_path": PCB, "min_clearance": 0.3, "remove_pair_clearances": [{"a": "Default", "b": "Default"}]}],
    "propose_keepouts_and_slots": [{"pcb_path": PCB, "keepouts": [{"name": "k", "rect": RECT, "layers": "all", "rules": {"tracks": "not_allowed"}}],
                                    "slots": [{"x1": 101, "y1": 101, "x2": 102, "y2": 101, "width_mm": 1, "ends": "round"}]}],
    "propose_zone_outline_edits": [{"pcb_path": "{zones}", "edits": [{"uuid": "{zone}", "add_rect": RECT}]},
                                   {"pcb_path": "{zones}", "edits": [{"uuid": "{zone}", "cut_rect": RECT}]},
                                   {"pcb_path": "{zones}", "edits": [{"uuid": "{zone}", "cut_circle": {"x": 101, "y": 101, "radius": 0.5}}]},
                                   {"pcb_path": "{zones}", "edits": [{"uuid": "{zone}", "add_circle": {"x": 101, "y": 101, "radius": 0.5}}]},
                                   {"pcb_path": "{zones}", "edits": [{"uuid": "{zone}", "move_corners": [{"from": [101, 101], "to": [102, 102]}]}]}],
    "report_zone_corners": [{"pcb_path": PCB, "moved": [{"reference": "R1", "x": 1, "y": 2, "rotation": 90}]}],
    "propose_add_or_merge_zones": [
        {"pcb_path": PCB, "add": [{"name": "n", "net": "GND", "layers": ["B.Cu"], "outline": [[101, 101], [105, 101], [105, 105]], "priority": 1, "settings_from": "x", "clearance": 0.3,
                                   "min_width": 0.25, "pad_connection": "thermal", "thermal_gap": 0.3, "thermal_bridge_width": 0.5}]},
        {"pcb_path": PCB, "merge": [{"zones": ["x", "y"], "settings_from": "x"}]}],
    "propose_guided_route": [{"pcb_path": PCB, "routes": [{"net": "GND", "start": "R1.1", "end": "R2.1", "waypoints": [[5, 5]], "layers": ["F.Cu"], "width_mm": 0.25, "start_direction": "E"}]}],
    "propose_via_grid": [{"pcb_path": PCB, "grids": [{"zone": "x", "pitch": 2, "size": 0.6, "drill": 0.3, "pad_distance": 0.3, "outside_fill": True},
                                                     {"outline": [[101, 101], [105, 101], [105, 105]], "net": "GND", "pitch": 2, "size": 0.6, "drill": 0.3, "pad_distance": 0.3}]}],
    "confirm_zone_outline_edits": [{"pcb_path": PCB, "revision_token": "x", "width_paths": {"nets": ["GND"], "pads": ["J1.2", "D1.1"]}}],
    "confirm_testpoint_placement": [{"pcb_path": PCB, "revision_token": "x", "width_paths": {"nets": ["GND"], "pads": ["J1.2", "D1.1"]}}],
    "propose_board_texts": [
        {"pcb_path": PCB, "items": [{"action": "add", "text": "REV A", "x": 105, "y": 65, "layer": "F.SilkS", "height_mm": 1, "width_mm": 1, "thickness_mm": 0.15,
                                     "rotation_deg": 0, "justify": ["left"], "mirrored": False}]},
        {"pcb_path": PCB, "items": [{"action": "add", "text": "REV A", "x": 105, "y": 65, "like": "x"}]},
        {"pcb_path": PCB, "items": [{"action": "change", "uuid": "x", "text": "REV B"}, {"action": "move", "uuid": "x", "x": 105, "y": 65, "rotation_deg": 0},
                                    {"action": "delete", "uuid": "x"}]}],
    "propose_connector_pin_labels": [{"pcb_path": PCB, "pin_map": [{"reference": "J1", "pin": "1", "label": "A", "net": "GND", "through": "R1"}]}],
    "propose_board_title_block": [
        {"pcb_path": PCB, "fields": {"title": "T", "date": "d", "rev": "1", "company": "c", "comments": {"1": "x"}}}],
    "propose_track_window_clear": [{"pcb_path": PCB, "windows": [{"net": "GND", "layer": "F.Cu", **PAGE, "expected": 1}]}],
    "propose_track_end_moves": [{"pcb_path": PCB, "moves": [{"net": "GND", "layer": "F.Cu", "from": [1, 1], "to": [2, 2], "follow": False, "expected": 1}]}],
    "propose_track_width_edits": [{"pcb_path": PCB, "edits": [{"width_mm": 0.5, "uuids": ["x"], "below_class_width": True}, {"width_mm": 0.5, "net": "GND", "layer": "F.Cu", "x_min": 0,
                                                              "y_min": 0, "x_max": 9, "y_max": 9, "expected": 1}]}],
    "propose_via_edits": [{"pcb_path": PCB, "edits": [{"action": "add", "at": [1, 1], "net": "GND", "size_mm": 0.6, "drill_mm": 0.3, "layers": ["F.Cu", "B.Cu"]},
                                                      {"action": "move", "uuid": "x", "to": [2, 2]}]}],
    "propose_bundle_pitch": [{"pcb_path": PCB, "bundles": [{"layer": "F.Cu", "nets": ["GND", "VCC"], "member": [[1, 1], [2, 2]], "pitch_mm": 0.5}]}],
    "propose_remove_graphic_items": [{"pcb_path": PCB, "filters": [{"layer": "Edge.Cuts", "shape": "gr_line"}]}],
    "propose_thermal_via_pads": [{"pcb_path": PCB, "pads": [{"footprint": "X", "pad": "1", "drill_mm": 0.2, "diameter_mm": 0.45, "pitch_mm": 1.0}]}],
    "propose_library_pad_sizes": [{"pcb_path": PCB, "pads": [{"footprint": "X", "pad": "1", "size_mm": [1, 2], "drill_mm": 0.5, "at_mm": [0, 0]}]}],
    "propose_library_model_paths": [{"pcb_path": PCB, "models": [{"footprint": "X", "path": "a.step", "model": "b.step", "index": 1, "remove": False}]}],
    "propose_adopt_parts": [{"pcb_path": PCB, "license": "CC0", "parts": [{"lcsc_id": "C1", "symbol_path": HERE, "footprint_dir": HERE, "model_3d_dir": HERE}]}],
    "propose_pour_step": [{"pcb_path": PCB, "pours": {"GND": "B.Cu"}}],
    "confirm_pour_step": [{"pcb_path": PCB, "revision_token": "x", "parity": "required", "baseline": {}}],
    "propose_via_reduction": [{"pcb_path": PCB, "nets": ["GND"], "parity": "required", "baseline": {}}],
    "copilot_propose_moves": [{"moves": [{"reference": "C1", "x_mm": 1, "y_mm": 1, "rotation_degrees": 0}]}],
    "copilot_add_tracks": [{"tracks": [{"start_mm": [1, 1], "end_mm": [2, 2], "width_mm": 0.25, "layer": "F.Cu", "net": "GND"}]}],
    "copilot_move_symbols": [{"moves": [{"reference": "R1", "x_mm": 1, "y_mm": 1, "rotation_deg": 0, "mirror": "none"}]}],
    # libraries
    "derive_symbols": [{"project_dir": HERE, "symbols": [{"lib_id": "Device:R", "name": "R_3", "stacked_pins": {"1": ["3"]}}]}],
    "generate_footprint": [{"package_type": "chip", "output_path": "{dir}/x.pretty/R.kicad_mod", "params": {"size": "0402"}}],
    # schematic
    "add_symbols": [{"sch_path": SCH, "specs": [{"lib_id": "Device:R", "x": 76.2, "y": 101.6, "ref": "R9", "dnp": False, "properties": {"MPN": {"value": "a", "hidden": True}}}]}],
    "add_wires": [{"sch_path": SCH, "specs": [{"p1": [20.32, 30.48], "p2": [30.48, 40.64], "route": "orthogonal", "snap": True, "first": "horizontal"}]}],
    "add_labels": [{"sch_path": SCH, "specs": [{"kind": "global", "x": 25.4, "y": 20.32, "text": "G1", "shape": "input"}]},
                   {"sch_path": SCH, "specs": [{"kind": "power", "x": 25.4, "y": 20.32, "text": "power:GND"}]},
                   {"sch_path": SCH, "specs": [{"kind": "no_connect", "x": 25.4, "y": 20.32}]}],
    "assign_footprints": [{"sch_path": SCH, "mapping": {"R1": "Resistor_SMD:R_0603_1608Metric"}}],
    "create_sheets": [{"root_sch": SCH, "specs": [{"file": "more.kicad_sch", "title": "T"}]}],
    "add_sheet_symbols": [{"parent_sch": SCH, "specs": [{"file": "free.kicad_sch", "name": "Free", "x": 101.6, "y": 101.6, "pins": [{"name": "A", "direction": "input"}]}]}],
    "add_sheet_pins": [{"parent_sch": SCH, "specs": [{"sheet": "Sensors", "pins": [{"name": "B", "direction": "input"}]}]}],
    "remove_sheet_pins": [{"parent_sch": SCH, "specs": [{"sheet": "Sensors", "pins": ["SER"]}]}],
    "move_sheet_pins": [{"parent_sch": SCH, "specs": [{"sheet": "Sensors", "pins": [{"name": "SER", "side": "right"}]}]}],
    "move_sheet_symbols": [{"parent_sch": SCH, "moves": [{"sheet": "Sensors", "to": [127, 63.5], "width": 40.64}]}],
    "rename_sheet": [{"parent_sch": SCH, "renames": [{"sheet": "Sensors", "new": "S2"}]}],
    "delete_symbols": [{"sch_path": SCH, "selectors": R1}],
    "delete_wires": [{"sch_path": SCH, "selectors": [{"region": [0, 0, 40, 40]}]}],
    "delete_labels": [{"sch_path": SCH, "selectors": [{"texts": ["LBL"], "kind": "label"}]}],
    "delete_junctions": [{"sch_path": SCH, "selectors": [{"region": [0, 0, 40, 40]}]}],
    "add_no_connects": [{"sch_path": SCH, "selectors": [{"references": ["R1"], "pins": ["1"]}]}],
    "delete_no_connects": [{"sch_path": SCH, "selectors": [{"region": [0, 0, 40, 40]}]}],
    "move_symbols": [{"sch_path": SCH, "moves": [{"references": ["R1"], "offset": [0, 25.4]}]}],
    "move_labels": [{"sch_path": SCH, "moves": [{"texts": ["LBL"], "offset": [0, 2.54], "angle": 180}]},
                    {"sch_path": SCH, "moves": [{"texts": ["LBL"], "offset": [0, 2.54]}]}],
    "move_nets_to_pins": [{"sch_path": SCH, "items": [{"reference": "R1", "nets": {"LBL": {"pin": "1", "from_pin": "2"}}}]}],
    "set_text": [{"sch_path": SCH, "items": [{"kind": "label", "old_text": "LBL", "text": "LBL2"}]}],
    "set_title_block": [{"sch_path": SCH, "items": [{"title": "T", "comments": {"1": "x"}}]}],
    "set_paper": [{"sch_path": SCH, "items": [{"size": "A3", "portrait": False}]}],
    "add_text": [{"sch_path": SCH, "items": [{"x": 20, "y": 100, "text": "hi", "size": 1.27}]}],
    "move_text": [{"sch_path": SCH, "moves": [{"texts": ["NOTE"], "offset": [0, 5.08], "rotation": 90}]},
                  {"sch_path": SCH, "moves": [{"texts": ["NOTE"], "offset": [0, 5.08]}]}],
    "delete_text": [{"sch_path": SCH, "selectors": [{"texts": ["NOTE"], "kind": "text"}]}],
    "replicate_group": [{"sch_path": SCH, "region": BOX, "copies": 1, "pitch": {"dx": 25.4, "dy": 0}}],
    "set_property_positions": [{"sch_path": SCH, "items": [{"references": ["R1"], "properties": {"Reference": {"offset": [5.08, 0], "justify": "left"}}}]},
                               {"sch_path": SCH, "arrange": {"selector": {"references": ["R1"]}, "gap": 1}}],
    "align_items": [{"sch_path": SCH, "groups": [{"kind": "symbol", "references": ["R1", "R2"], "edge": "top", "reference": "first"}]}],
    "distribute_items": [{"sch_path": SCH, "groups": [{"kind": "symbol", "references": ["R1", "R2", "R3"], "axis": "x", "spacing": "gaps"}]}],
    "rotate_items": [{"sch_path": SCH, "items": [{"references": ["R1"], "by": 180}]}],
    "mirror_items": [{"sch_path": SCH, "items": [{"references": ["R1"], "axis": "x"}]}],
    "replace_symbols": [{"sch_path": SCH, "replacements": [{"reference": "R1", "lib_id": "Device:C", "pin_map": {"1": "1"}, "library_fields": True}]}],
    "set_properties": [{"sch_path": SCH, "items": [{"reference": "R1", "set": {"MPN": {"value": "x", "hidden": True}}}]},
                       {"sch_path": SCH, "items": [{"reference": "R1", "set": {"Reference": {"hidden": True}}}]}],
    "set_symbol_flags": [{"sch_path": SCH, "items": [{"reference": "R1", "dnp": True}]}],
    "rename_net": [{"sch_path": SCH, "renames": [{"old": "/LBL", "new": "L2"}]}],
    "rename_ref": [{"sch_path": SCH, "renames": [{"old": "R1", "new": "R7"}]}],
    "connect_pins": [{"sch_path": SCH, "connections": [{"from": {"ref": "R1", "pin": "1", "unit": 1}, "to": {"ref": "R2", "pin": "1"}, "net_label": "N1", "stub": True}]}],
    "propose_move_region": [{"sch_path": SCH, "offset": {"dx": 0, "dy": 25.4}, "region": BOX}],
    "propose_label_stubs": [{"sch_path": SCH, "selectors": [{"texts": ["LBL"]}]}],
    "propose_assembly_variants": [{"sch_path": SCH, "variants": [{"name": "V", "description": "d", "symbols": [{"reference": "R1", "dnp": True, "fields": {"Value": "2k"}}]}]}],
    "check_schematic_style": [{"sch_path": SCH, "thresholds": {"max_note_lines": 5}}],
    # reading tools
    "query_board_window": [{"pcb_path": PCB, "windows": [{"layers": ["F.Cu"], **PAGE}]}],
    "score_part_rotations": [{"pcb_path": PCB, "parts": ["R1"], "placements": [{"name": "a", "moves": [{"reference": "J1", "x": 5, "y": 5, "rotation": 90}]}]}],
    "pcb_validate_proposed_placements": [{"pcb_path": PCB, "placements": {"R1": [5, 5, 0]}}],
    "report_measured_clearances": [{"pcb_path": PCB, "pairs": [{"a": "Default", "b": "Default", "expect_mm": 0.2}]}],
    "report_copper_resistance": [{"pcb_path": PCB, "paths": [{"net": "GND", "source": ["J1.2"], "sink": ["D1.1"], "current_a": 1}], "copper_um": {"F.Cu": 35, "B.Cu": 35}}],
    "report_copper_width": [{"pcb_path": PCB, "nets": ["GND"], "cuts": [{"net": "GND", "source": ["J1.2"], "sink": ["D1.1"]}]}],
    "find_default_class_power_nets": [{"pcb_path": PCB, "patterns": {"supply": ["VCC"]}}],
    "check_changed_copper": [{"pcb_path": PCB, "confirm_result": {}}],
    "compare_drc_results": [{"baseline": {}, "current": {}}],
    "compare_spice_netlist": [{"sch_path": SCH, "spice_netlist": "{cir}", "mapping": {"names": {"R1": "R1"}, "pin_map": {"R1": {"1": "1", "2": "2"}}}}],
    "check_net_voltage_limits": [{"sch_path": SCH, "nets": [{"net": "/LBL", "max_v": 5, "min_v": 0, "voltage_only": False}],
                                  "limits": [{"reference": "R1", "pins": ["1"], "max_v": 5, "min_v": 0, "against": "ground", "kind": "pulse", "source": "p. 1"}],
                                  "differences": [{"net": "/LBL", "against_net": "/B", "max_v": 5, "min_v": 0}]}],
    "run_spice_simulation": [{"netlist_path": "{cir}", "analysis": {"type": "op", "probe": ["out"]}},
                             {"netlist_path": "{cir}", "analysis": {"type": "tran", "step": "1us", "stop": "1ms", "probe": ["out"]}}],
    "verify_board": [{"pcb_path": PCB, "parity": "required", "baseline": {}}],
    "export_manufacturing_package": [{"pcb_path": PCB, "output_dir": "{out}", "lcsc_overrides": {"R1": "C1"}, "rotation_corrections": {"C1": 90}, "position_offsets": {"C1": [0, 1]}}],
    "run_pre_order_check": [{"pcb_path": PCB, "output_dir": "{out}", "parity": "required", "lcsc_overrides": {"R1": "C1"}, "rotation_corrections": {"C1": 90}, "position_offsets": {"C1": [0, 1]},
                             "not_applicable": {"decoupling_distance": "none"}, "not_decoupling": {"C1": "half bridge"},
                             "order_files_dir": "{out}", "order_file_names": {"bom": "parts.csv"}}],
    "filter_parts": [{"attributes": [{"name": "R", "op": "eq", "value": "10k"}]}],
    "select_component": [{"candidates": [PART], "datasheet_inspection": {}, "annotate_jlcpcb": False}],
    "propose_component_match": [{"candidates": [PART]}],
}

# (tool, path of the object; * is any list position or any of the caller's own names): why a made-up key says nothing.
_RESULT = "the result of another tool, handed back whole; its keys are that tool's, not the caller's"
FREE: dict[tuple[str, str], str] = {
    ("verify_board", "baseline"): _RESULT + " (pin_rule_baseline); a missing key is INCOMPLETE",
    ("confirm_pour_step", "baseline"): _RESULT + " (pin_rule_baseline)",
    ("propose_via_reduction", "baseline"): _RESULT + " (pin_rule_baseline)",
    ("check_changed_copper", "confirm_result"): _RESULT + "; one that names no uuid is an error",
    ("compare_drc_results", "baseline"): _RESULT + " (pcb_run_drc)",
    ("compare_drc_results", "current"): _RESULT + " (pcb_run_drc)",
    ("select_component", "datasheet_inspection"): _RESULT + " (inspect_datasheet)",
    ("propose_component_match", "candidates.*"): "shown to the person who chooses exactly as given, so nothing is dropped",
    ("propose_pour_step", "pours"): "net names; one the board lacks is refused by name",
    ("pcb_validate_proposed_placements", "placements"): "references; one the board lacks is refused by name",
    ("report_copper_resistance", "copper_um"): "layer names; one the board lacks is refused by name",
    ("find_default_class_power_nets", "patterns"): "kinds; another one is refused with the list of kinds (tested below)",
    ("compare_spice_netlist", "mapping.names"): "names of the netlist; an unused one is listed in mapping_unused",
    ("compare_spice_netlist", "mapping.pin_map"): "names of the netlist; an unused one is listed in mapping_unused",
    ("compare_spice_netlist", "mapping.pin_map.*"): "pin positions of the SPICE line",
    ("assign_footprints", "mapping"): "references; one the project lacks makes the answer partial and is listed",
    ("derive_symbols", "symbols.*.stacked_pins"): "pin numbers; one the symbol lacks is refused (pin_not_found)",
    ("add_symbols", "specs.*.properties"): "field names the caller adds",
    ("set_properties", "items.*.set"): "field names the caller sets",
    ("set_property_positions", "items.*.properties"): "field names; one the symbol lacks is refused",
    ("propose_assembly_variants", "variants.*.symbols.*.fields"): "field names; one the symbol lacks is refused (field_not_found)",
    ("move_nets_to_pins", "items.*.nets"): "net names; one that is on no pin of the part is refused",
    ("replace_symbols", "replacements.*.pin_map"): "pin numbers; one the old symbol lacks is refused (invalid_pin_map)",
    ("set_title_block", "items.*.comments"): "comment numbers 1 to 9; any other key is refused by name (tested below)",
    ("propose_board_title_block", "fields.comments"): "comment numbers 1 to 9; any other key is refused by name (title_block.field_changes)",
    ("export_manufacturing_package", "lcsc_overrides"): "references; one without a part is listed in lcsc_overrides_unmatched",
    ("export_manufacturing_package", "rotation_corrections"): "part numbers and patterns; unused ones are listed in unused_keys",
    ("export_manufacturing_package", "position_offsets"): "part numbers and patterns; unused ones are listed in unused_keys",
    ("run_pre_order_check", "lcsc_overrides"): "references, passed to export_manufacturing_package",
    ("run_pre_order_check", "rotation_corrections"): "part numbers and patterns, passed to export_manufacturing_package",
    ("run_pre_order_check", "position_offsets"): "part numbers and patterns, passed to export_manufacturing_package",
    ("run_pre_order_check", "not_decoupling"): "references; one that is no capacitor of the board makes the item incomplete and is named",
    ("run_pre_order_check", "order_file_names"): "bom and placement; any other key is refused with those two (tested below)",
    ("run_pre_order_check", "not_applicable"): "item names; any other than the two allowed ones is refused with those two (tested below)",
}


def _takes_object(schema: Any, root: dict, depth: int = 0) -> bool:
    """Whether a value of this schema can hold an object; a schema that states no type can."""
    schema = _resolve(schema, root)
    options = [o for key in ("anyOf", "oneOf", "allOf") for o in schema.get(key, [])]
    if options:
        return depth < 8 and any(_takes_object(o, root, depth + 1) for o in options)
    kind = schema.get("type")
    kinds = kind if isinstance(kind, list) else [kind]
    if "object" in kinds or "properties" in schema or (kind is None and not {"enum", "const"} & set(schema)):
        return True
    if "array" in kinds:
        items = [*schema.get("prefixItems", []), *([schema["items"]] if "items" in schema else [])]
        return not items or any(_takes_object(i, root, depth + 1) for i in items)
    return False


def _objects(value: Any, path: tuple = ()) -> Iterator[tuple]:
    if isinstance(value, dict):
        if path:
            yield path
        for key, inner in value.items():
            yield from _objects(inner, (*path, key))
    elif isinstance(value, list):
        for i, inner in enumerate(value):
            yield from _objects(inner, (*path, i))


def _at(value: Any, path: tuple) -> Any:
    for step in path:
        value = value[step]
    return value


def _free(tool: str, path: tuple) -> tuple[str, str] | None:
    """The FREE entry of this object: a * stands for a list position or a caller's own name."""
    for name, pattern in FREE:
        steps = pattern.split(".")
        if name == tool and len(steps) == len(path) and all(s in ("*", str(p)) for s, p in zip(steps, path, strict=True)):
            return name, pattern
    return None


POSITIONS = [(tool, n, path) for tool, examples in EXAMPLES.items() for n, args in enumerate(examples) for path in _objects(args)]
# The first judged object of each tool; its first key is misspelt.
JUDGED = {tool: (n, path) for tool, n, path in reversed(POSITIONS) if _free(tool, path) is None}


@pytest.fixture(scope="module")
def server():
    built = build_server()

    async def load():
        async with Client(built, mode="auto") as client:
            for toolset in (await client.call_tool("list_toolsets", {})).structured_content["result"]:
                await client.call_tool("load_toolset", {"name": toolset["name"]})

    asyncio.run(load())
    return built


def _call(server, tool: str, args: dict) -> tuple[bool, str]:
    async def go():
        async with Client(server, mode="auto") as client:
            return await client.call_tool(tool, args)

    result = asyncio.run(go())
    return bool(result.is_error), "".join(part.text for part in result.content)


@pytest.fixture(scope="module")
def template(server, tmp_path_factory):
    """A project with three resistors, a label, a note and a child sheet, and the boards of the fixtures."""
    root = tmp_path_factory.mktemp("object-keys") / "t"
    made = project._project_create(str(root / "proj"), "demo")
    assert made["status"] == "created", made
    sch = made["schematic_path"]
    for tool, args in (
        ("add_symbols", {"sch_path": sch, "specs": [{"lib_id": "Device:R", "x": x, "y": 50.8, "ref": f"R{i}", "value": "1k"} for i, x in ((1, 50.8), (2, 76.2), (3, 114.3))]}),
        ("add_wires", {"sch_path": sch, "specs": [{"p1": [20.32, 20.32], "p2": [30.48, 20.32], "route": "direct"}]}),
        ("add_labels", {"sch_path": sch, "specs": [{"kind": "label", "x": 25.4, "y": 20.32, "text": "LBL"}]}),
        ("add_text", {"sch_path": sch, "items": [{"x": 20.32, "y": 120.65, "text": "NOTE"}]}),
        ("create_sheets", {"root_sch": sch, "specs": [{"file": "sensors.kicad_sch"}, {"file": "free.kicad_sch"}]}),
        ("add_sheet_symbols", {"parent_sch": sch, "specs": [{"file": "sensors.kicad_sch", "name": "Sensors", "x": 152.4, "y": 50.8, "height": 25.4,
                                                             "pins": [{"name": "SER", "direction": "input"}]}]}),
    ):
        failed, text = _call(server, tool, args)
        assert not failed and json.loads(text)["status"] == "ok", (tool, text[:500])
    for name in ("simple_led", "zone_obstacle"):
        source = FIXTURES / name if (FIXTURES / name).is_dir() else FIXTURES
        (root / name).mkdir()
        for suffix in (".kicad_pcb", ".kicad_pro"):
            shutil.copy(next(source.glob(f"{name if source == FIXTURES else '*'}{suffix}")), root / name / f"{name}{suffix}")
    (root / "n.cir").write_text("* t\nR1 out 0 10k\nV1 out 0 1\n.end\n", encoding="utf-8")
    return root


@pytest.fixture
def project_copy(template, tmp_path):
    from boardproof import write_layer

    root = tmp_path / "w"
    copy_fixture(template, root)
    board = root / "zone_obstacle" / "zone_obstacle.kicad_pcb"
    tree = write_layer.load(board)
    zone = next(c for c in tree.children if not c.is_atom and c.name == "zone")
    return root, {
        "pcb": str(root / "simple_led" / "simple_led.kicad_pcb"), "sch": str(root / "proj" / "demo.kicad_sch"), "dir": str(root / "proj"),
        "out": str(tmp_path / "out"), "cir": str(root / "n.cir"), "zones": str(board),
        "zone": str(zone.find("uuid").values[0]),
    }


def _filled(value: Any, places: dict[str, str]) -> Any:
    if isinstance(value, str):
        return re.sub(r"\{(\w+)\}", lambda m: places[m.group(1)], value)
    if isinstance(value, list):
        return [_filled(v, places) for v in value]
    return {k: _filled(v, places) for k, v in value.items()} if isinstance(value, dict) else value


def _snapshot(root: Path) -> dict[str, bytes | None]:
    return {str(p.relative_to(root)): p.read_bytes() if p.is_file() else None for p in sorted(root.rglob("*"))}


# --------------------------------------------------------------------------- the lists are whole


def test_every_tool_that_takes_an_object_has_an_example(server):
    takes = {t.name: {k for k, v in t.parameters.get("properties", {}).items() if _takes_object(v, t.parameters)}
             for t in server._tool_manager.list_tools()}
    takes = {name: params for name, params in takes.items() if params}
    assert len(takes) > 70  # the walk saw the toolsets
    shown = {name: {path[0] for args in examples for path in _objects(args)} for name, examples in EXAMPLES.items()}
    assert shown == takes, (
        "a tool with a parameter that is an object (or a list of objects) needs an example call in EXAMPLES that holds one "
        "for every such parameter; the guard below then checks that it refuses an unknown key")


def test_every_free_entry_names_an_object_of_an_example():
    used = {_free(tool, path) for tool, _n, path in POSITIONS} - {None}
    assert used == set(FREE) and all(FREE.values())


def test_the_schema_walk_sees_each_form_of_an_object():
    root = {"$defs": {"M": {"type": "object", "properties": {"a": {}}}}}
    for schema in ({"type": "object"}, {"type": "array", "items": {"type": "object"}}, {"type": "array"}, {}, {"$ref": "#/$defs/M"},
                   {"anyOf": [{"type": "array", "items": {"$ref": "#/$defs/M"}}, {"type": "null"}]}, {"type": ["object", "null"]},
                   {"type": "array", "prefixItems": [{"type": "string"}, {"type": "object"}]}):
        assert _takes_object(schema, root), schema
    for schema in ({"type": "string"}, {"type": "array", "items": {"type": "number"}}, {"enum": ["a"]},
                   {"anyOf": [{"type": "integer"}, {"type": "null"}]}, {"type": "array", "prefixItems": [{"type": "number"}]}):
        assert not _takes_object(schema, root), schema


# --------------------------------------------------------------------------- the guard

ACCEPTED = {"ok", "complete", "partial", "proposed", "pending_confirmation", "listed", "scored", "measured", "selected", "findings", "nothing_to_do", "skipped"}


@pytest.mark.parametrize("tool", sorted(JUDGED))
def test_a_misspelt_key_is_refused_by_name_and_nothing_is_written(tool, server, project_copy):
    n, path = JUDGED[tool]
    root, places = project_copy
    args = _filled(copy.deepcopy(EXAMPLES[tool][n]), places)
    target = _at(args, path)
    known = next(iter(target))
    target[known + "q"] = target.pop(known)
    before = _snapshot(root)
    failed, text = _call(server, tool, args)
    said = text if failed else json.dumps(json.loads(text), ensure_ascii=False)
    said = said.replace("\\'", "'")
    assert f"'{known}q' (did you mean '{known}'?)" in said, said[:1500]
    assert re.search(r"unknown key", said), said[:1500]
    if not failed:
        answer = json.loads(text)
        assert answer["status"] not in ACCEPTED and answer.get("ok") is not True and not answer.get("revision_token"), said[:1500]
    assert _snapshot(root) == before and not Path(places["out"]).exists()


# --------------------------------------------------------------------------- the caller's own names


@pytest.mark.parametrize("tool, args, words", [
    ("propose_pour_step", {"pcb_path": PCB, "pours": {"GNDD": "B.Cu"}}, "'GNDD' is not a net of this board"),
    ("report_copper_resistance", {**EXAMPLES["report_copper_resistance"][0], "copper_um": {"F.cu": 35}}, "names layers the board lacks: ['F.cu']"),
    ("find_default_class_power_nets", {"pcb_path": PCB, "patterns": {"suply": ["VCC"]}}, "'supply'"),
    ("run_pre_order_check", {"pcb_path": PCB, "output_dir": "{out}", "parity": "required", "not_applicable": {"decupling": "x"}}, "decoupling_distance or order_files_match"),
    ("run_pre_order_check", {"pcb_path": PCB, "output_dir": "{out}", "parity": "required", "order_files_dir": "{out}", "order_file_names": {"bomm": "x.csv"}}, "bom or placement"),
    ("set_title_block", {"sch_path": SCH, "items": [{"comments": {"zz": "x"}}]}, "'zz' is not a comment number"),
    ("replace_symbols", {"sch_path": SCH, "replacements": [{"reference": "R1", "lib_id": "Device:C", "pin_map": {"9": "1"}}]}, "pins the old symbol does not have: ['9']"),
])
def test_a_name_that_is_not_there_is_refused_by_name(tool, args, words, server, project_copy):
    root, places = project_copy
    before = _snapshot(root)
    failed, text = _call(server, tool, _filled(args, places))
    assert words in (text if failed else str(json.loads(text).get("reason"))), text[:1500]
    assert failed or json.loads(text)["status"] not in ACCEPTED
    assert _snapshot(root) == before


# --------------------------------------------------------------------------- values of the wrong type

WRONG = [
    ("add_wires", ("specs", 0), "p1", "20.32,30.48"), ("add_wires", ("specs", 0), "snap", "false"), ("add_wires", ("specs", 0), "first", "diagonal"),
    ("add_wires", ("specs", 0), "p1", None), ("add_labels", ("specs", 0), "x", "25.4"), ("add_labels", ("specs", 0), "x", True),
    ("add_labels", ("specs", 0), "shape", "inptu"), ("add_labels", ("specs", 0), "text", 7), ("add_labels", ("specs", 0), "rotation", "0"),
    ("add_symbols", ("specs", 0), "dnp", "false"), ("add_symbols", ("specs", 0), "in_bom", 1), ("add_symbols", ("specs", 0), "snap", "yes"),
    ("add_symbols", ("specs", 0), "value", 10), ("add_symbols", ("specs", 0), "footprint", 7),
    ("place_footprints", ("specs", 0), "x", True), ("place_footprints", ("specs", 0), "rotation", "90"),
    ("propose_board_outline", ("mounting_holes", 0), "reference", 7), ("propose_remove_graphic_items", ("filters", 0), "layer", 7),
    ("propose_remove_graphic_items", ("filters", 0), "shape", {"a": 1}), ("move_sheet_pins", ("specs", 0, "pins", 0), "name", {"a": 1}),
    ("propose_track_window_clear", ("windows", 0), "expected", 1.5), ("propose_track_window_clear", ("windows", 0), "x_min", "0"),
    ("propose_track_end_moves", ("moves", 0), "follow", "false"), ("propose_track_end_moves", ("moves", 0), "from", [1, "1"]),
    ("propose_bundle_pitch", ("bundles", 0), "nets", "GND"), ("query_board_window", ("windows", 0), "layers", "F.Cu"),
    ("copilot_add_tracks", ("tracks", 0), "width_mm", "0.25"), ("copilot_propose_moves", ("moves", 0), "x_mm", "1"), ("copilot_move_symbols", ("moves", 0), "y_mm", True),
]


@pytest.mark.parametrize("tool, path, key, value", WRONG, ids=[f"{t}-{k}-{v!r}" for t, _p, k, v in WRONG])
def test_a_value_of_the_wrong_type_is_refused_and_named(tool, path, key, value, server, project_copy):
    root, places = project_copy
    args = _filled(copy.deepcopy(EXAMPLES[tool][0]), places)
    _at(args, path)[key] = value
    before = _snapshot(root)
    failed, text = _call(server, tool, args)
    answer = json.loads(text)
    assert not failed and answer["status"] not in ACCEPTED and key in json.dumps(answer), text[:1500]
    assert "unknown key" not in text
    assert _snapshot(root) == before


# (tool, number of its example, object, key, value, words of the reason): what the guard's one call per tool does not reach.
ELSEWHERE = [
    ("run_spice_simulation", 1, ("analysis",), "stpo", "10ms", "'stpo' (did you mean 'stop'?)"),
    ("run_spice_simulation", 1, ("analysis",), "stop", None, "analysis['stop'] must be a number"),
    ("propose_board_outline", 0, ("mounting_holes", 0), "keepout_radius", 3, "'keepout_radius' (did you mean 'keepout_radius_mm'?)"),
    ("propose_board_outline", 0, ("mounting_holes", 0), "x", "105", "a number sent as text"),
    ("propose_keepouts_and_slots", 0, ("keepouts", 0, "rect"), "widht", 1, "'widht' (did you mean 'width'?)"),
    ("propose_remove_graphic_items", 0, ("filters", 0), "bbox", [0, 0, 9, "9"], "four finite numbers (a number sent as text"),
    ("propose_remove_graphic_items", 0, ("filters", 0), "net_name", 5, "net_name must be a text"),
    ("add_symbols", 0, ("specs", 0), "x", "76.2", "a number sent as text"),
    ("add_labels", 0, ("specs", 0), "text", "", "specs[0].text must not be empty"),
    ("add_labels", 2, ("specs", 0), "text", "GND", "specs[0].text has no meaning for kind no_connect"),
    ("add_labels", 1, ("specs", 0), "shape", "input", "specs[0].shape is for kind global or hier only"),
    ("copilot_move_symbols", 0, ("moves", 0), "rotation_deg", "90", "rotation_deg must be the integer 0, 90, 180 or 270"),
    ("copilot_move_symbols", 0, ("moves", 0), "mirror", 7, "mirror must be one of 'none', 'x', 'y'"),
    ("copilot_move_symbols", 0, ("moves", 0), "uuid", "u", "needs exactly one of 'reference' and 'uuid'"),
]


@pytest.mark.parametrize("tool, n, path, key, value, words", ELSEWHERE, ids=[f"{t}-{k}-{v!r}" for t, _n, _p, k, v, _w in ELSEWHERE])
def test_a_fault_the_guard_does_not_reach_is_refused_and_named(tool, n, path, key, value, words, server, project_copy):
    root, places = project_copy
    args = _filled(copy.deepcopy(EXAMPLES[tool][n]), places)
    _at(args, path)[key] = value
    before = _snapshot(root)
    failed, text = _call(server, tool, args)
    assert not failed and json.loads(text)["status"] not in ACCEPTED and words in json.dumps(json.loads(text), ensure_ascii=False), text[:1500]
    assert _snapshot(root) == before


def test_one_answer_names_the_faults_of_every_label_and_counts_the_rest(server, project_copy):
    _root, places = project_copy
    power = {"kind": "power", "x": 0, "y": 0, "text": "power:GND", "shape": "input"}
    _failed, text = _call(server, "add_labels", {"sch_path": places["sch"], "specs": [power, {**power, "x": "0"}, *[power] * 11]})
    reason = json.loads(text)["reason"]
    assert "specs[0].shape is for" in reason and "specs[1].x must be" in reason and "specs[1].shape is for" in reason and "; and 3 more" in reason, reason


REQUIRED = [("copilot_move_symbols", "moves", "reference"), ("add_traces", "specs", "end"), ("add_wires", "specs", "p2"), ("add_labels", "specs", "text"), ("add_labels", "specs", "kind"), ("add_symbols", "specs", "ref"),
            ("propose_track_window_clear", "windows", "expected"), ("propose_track_end_moves", "moves", "to"), ("propose_bundle_pitch", "bundles", "pitch_mm"),
            ("query_board_window", "windows", "y_max"), ("copilot_add_tracks", "tracks", "width_mm"), ("propose_board_outline", "mounting_holes", "reference")]


@pytest.mark.parametrize("tool, param, key", REQUIRED, ids=[f"{t}-{k}" for t, _p, k in REQUIRED])
def test_a_missing_required_key_is_named(tool, param, key, server, project_copy):
    root, places = project_copy
    args = _filled(copy.deepcopy(EXAMPLES[tool][0]), places)
    del args[param][0][key]
    before = _snapshot(root)
    failed, text = _call(server, tool, args)
    answer = json.loads(text)
    assert not failed and answer["status"] not in ACCEPTED and re.search(rf"lacks (the )?required key(\(s\))? '?{key}|needs exactly one of '{key}'", json.dumps(answer)), text[:1500]
    assert _snapshot(root) == before
