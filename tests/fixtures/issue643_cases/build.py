"""Build the boards of round 2 of the verifier comparison (issue 643, docs/research-issue34-comparison.md).

Run from the repo root: python tests/fixtures/issue643_cases/build.py OUTDIR [case ...]
Writes OUTDIR/<case>/<case>.kicad_pcb with its .kicad_pro and .kicad_dru (where it has them) and, for a case whose
fault is hidden by those two files, OUTDIR/judge/<case>/: the two files WITHOUT the hiding part. A plain
``kicad-cli pcb drc`` on the same board bytes beside the judge files shows the fault. No case argument builds all.

Every board starts from tests/fixtures/verify_pass_base/ (clean). Boards change through the write layer (load, set_*,
node insert and remove, save) or the add_traces tool, project files through write_layer.save_project, rules files
through write_layer.save_bytes; nothing is edited as text. Unless a case says otherwise the zone fill is stored by
kicad-cli under the files the case ships with, so a stale fill never gives the fault away.

- S-F2, S-F3, S-F4: rows of group A of issue 34 on the clean base, after their one-line descriptions.
- S-F5n, S-P0, S-P2, S-P3: after the recipes the other project published, as issue 643 quotes them. The footprints of
  the P rows come from the installed KiCad libraries, so another library version can give other bytes.
- C00 to C16: group C, a control and boards with a fault that something in the files hides or could hide.
"""
import copy
import itertools
import json
import shutil
import sys
import uuid
from pathlib import Path

from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer  # same import the routing tests use

from boardproof import kicad_cli
from boardproof import schematic_import as si
from boardproof import verify_board as vb
from boardproof import write_layer as wl
from boardproof.toolsets import routing

BASE = Path(__file__).resolve().parents[1] / "verify_pass_base" / "verify_pass_base"
OX, OY, W = 136.0, 77.5, 0.25  # add_traces is board-local: Edge.Cuts min corner
FOUR = ("shorting_items", "clearance", "tracks_crossing", "hole_clearance")
TRACKS = "A.Type == 'Track' && B.Type == 'Track' && A.NetName == 'VCC' && B.NetName == 'GND'"
WIDE_RULE = f'(rule "supply_gap" (condition "{TRACKS}") (constraint clearance (min 0.5mm)))'


def _loop(y):
    """VCC runs beside the GND track (centre y 88.77) and back to its own track, so no end dangles."""
    return [((143, 85.5), (143, y)), ((143, y), (146.5, y)), ((146.5, y), (146.5, 85.5))]


SPUR = _loop(88.22)  # 0.30 mm from the GND track


# --- small helpers -------------------------------------------------------------------------------


def _lists(node, name=None):
    return [c for c in node.children if not c.is_atom and name in (None, c.name)]


def _child(node, name):
    return _lists(node, name)[0]


def _walk(node):
    yield node
    for c in _lists(node):
        yield from _walk(c)


def _footprint(root, ref):
    return next(f for f in _lists(root, "footprint") if any(p.values[:2] == ["Reference", ref] for p in _lists(f, "property")))


def _pad(root, ref, number):
    return next(p for p in _lists(_footprint(root, ref), "pad") if str(p.values[0]) == number)


def _uid(name):
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"boardproof-issue643-{name}"))


def _open_led(root):
    """LED_ANODE loses its last track piece, so D1 pad 2 is open and KiCad also warns of the loose end."""
    root.children.remove(next(s for s in _lists(root, "segment") if _child(s, "start").values == [157.27, 85.5]))


def _bare_led(root):
    """LED_ANODE loses both tracks: R1 pad 2 and D1 pad 2 are open, and no loose end gives a warning."""
    for track in _lists(root, "segment"):
        if _child(track, "net").values[-1] == "LED_ANODE":
            root.children.remove(track)


def _rename(old, new):
    def change(root):
        for node in _walk(root):
            if node.name == "net" and node.values and node.values[-1] == old:
                wl.set_string(node, len(node.children) - 1, new)
    return change


def _drop_fill(root):
    zone = _child(root, "zone")
    for fill in _lists(zone, "filled_polygon"):
        zone.children.remove(fill)


def _move_outline(dx):
    def change(root):
        for xy in _walk(_child(_child(root, "zone"), "polygon")):
            if xy.name == "xy":
                wl.set_number(xy, 0, xy.values[0] + dx)
    return change


def _library_footprints(root):
    """Recipe P0: the three footprints from KiCad's library, nets and pad uuids kept. The base has the origin of J1 and
    D1 between the pads and the library on pad 1, so both move by half a pitch and their pads stay."""
    known = {n.values[0] for n in _walk(root) if n.name == "uuid"}
    library = kicad_cli.find_kicad_cli().resolve().parents[1] / "share" / "kicad" / "footprints"
    for ref, moved in (("R1", None), ("J1", 1), ("D1", 0)):
        footprint = _footprint(root, ref)
        if moved is not None:
            at = _child(footprint, "at")
            wl.set_number(at, moved, at.values[moved] - 1.27)
        nets = {str(p.values[0]): _child(p, "net") for p in _lists(footprint, "pad")}
        name = str(footprint.values[0])
        folder, file = name.split(":")
        source = wl.load(library / f"{folder}.pretty" / f"{file}.kicad_mod")
        si._swap_footprint(footprint, {"schematic": name}, source)
        places = {p.values[0]: _child(p, "at") for p in _lists(source, "property")}
        for label in (p for p in _lists(footprint, "property") if p.values[0] in ("Reference", "Value")):
            for axis in (0, 1):  # the swap keeps the labels where they were
                wl.set_number(_child(label, "at"), axis, places[label.values[0]].values[axis])
        for pad in _lists(footprint, "pad"):
            pad.children.append(nets[str(pad.values[0])])
        fresh = [n for n in _walk(footprint) if n.name == "uuid" and n.values[0] not in known]
        for i, node in enumerate(fresh):  # the swap draws random uuids
            wl.set_string(node, 0, _uid(f"{ref}-{i}"))


def _flood(root):
    """Recipe F5: a larger outline and 560 pairs of tracks 0.05 mm apart. The recipe does not say which way the length
    and the offset run: length along x and offset along y are taken here."""
    wl.set_number(_child(_child(root, "gr_rect"), "end"), 0, 255)
    wl.set_number(_child(_child(root, "gr_rect"), "end"), 1, 160)
    space = uuid.UUID("ad4a7c48-beee-4bbb-9df8-1e574a8a9c52")
    for i, j, k in itertools.product(range(28), range(20), range(2)):
        x, y = 165 + 3 * i, 99 + 2.5 * j + 0.3 * k
        root.children.insert(root.children.index(_lists(root, "segment")[0]), parse_string(
            f'(segment (start {x} {y:g}) (end {x + 1.5} {y:g}) (width 0.25) (layer "F.Cu") (net "{("VCC", "GND")[k]}") '
            f'(uuid "{uuid.uuid5(space, f"{i}-{j}-{k}")}"))'))


def _no_library(root):
    """Footprints without a library nickname: KiCad then has no library copy to compare them with."""
    for footprint in _lists(root, "footprint"):
        wl.set_string(footprint, 0, str(footprint.values[0]).split(":")[-1])


def _part_over_header(root):
    """A second 0805 without nets, its courtyard over the one of J1; its copper touches nothing."""
    part = copy.deepcopy(_footprint(root, "R1"))
    for i, node in enumerate(n for n in _walk(part) if n.name == "uuid"):
        wl.set_string(node, 0, _uid(f"R2-{i}"))
    wl.set_string(next(p for p in _lists(part, "property") if p.values[0] == "Reference"), 1, "R2")
    wl.set_number(_child(part, "at"), 0, 143.9)
    wl.set_number(_child(part, "at"), 1, 87.1)
    for pad in _lists(part, "pad"):
        pad.children.remove(_child(pad, "net"))
    root.children.insert(root.children.index(_footprint(root, "R1")) + 1, part)
    # the footprints of the base carry no courtyard
    for footprint, (x, y1, y2) in ((part, (1.68, -0.95, 0.95)), (_footprint(root, "J1"), (1.8, -1.8, 4.35))):
        footprint.children.append(parse_string(
            f'(fp_rect (start {-x} {y1}) (end {x} {y2}) (stroke (width 0.05) (type solid)) (fill no) (layer "F.CrtYd") '
            f'(uuid "{_uid("courtyard-" + str(y2))}"))'))


def _two_pads_one_uuid(root):
    wl.set_string(_child(_pad(root, "D1", "2"), "uuid"), 0, _child(_pad(root, "D1", "1"), "uuid").values[0])


def _second_zone(root):
    """A second GND zone on B.Cu around both GND through-hole pads."""
    zone = copy.deepcopy(_child(root, "zone"))
    for fill in _lists(zone, "filled_polygon"):
        zone.children.remove(fill)
    wl.set_string(_child(zone, "layer"), 0, "B.Cu")
    wl.set_string(_child(zone, "uuid"), 0, _uid("zone-2"))
    corners = _child(_child(zone, "polygon"), "pts")
    corners.children[:] = parse_string("(pts (xy 139 84) (xy 159 84) (xy 159 91) (xy 139 91))").children
    root.children.insert(root.children.index(_child(root, "zone")) + 1, zone)


def _second_zone_empty_one_uuid(root):
    first, second = _lists(root, "zone")
    for fill in _lists(second, "filled_polygon"):
        second.children.remove(fill)
    wl.set_string(_child(second, "uuid"), 0, _child(first, "uuid").values[0])


def _old_version(root):
    wl.set_number(_child(root, "version"), 0, 20250209)


def _severities(level, *checks):
    return lambda data: data["board"]["design_settings"].update(rule_severities=dict.fromkeys(checks, level))


def _class_clearance(value, minimum=None):
    def change(data):
        data["net_settings"]["classes"][0]["clearance"] = value
        if minimum is not None:
            data["board"]["design_settings"]["rules"]["min_clearance"] = minimum
    return change


def _dru(*lines):
    return "\n".join(["(version 1)", *lines, ""])


# --- the cases ------------------------------------------------------------------------------------
# change: before the refill; after: past the refill; tracks: VCC copper; pro/dru: the files as shipped;
# judge_pro/judge_dru: the files without the hiding part (judge_pro None: the base project).
TOUCH = {"tracks": [((143, 85.5), (143, 88.77))]}  # VCC ends on the GND track: a short
SHORT_AT = (143_000_000, 88_770_000)
NEAR = {"tracks": _loop(88.47)}  # 0.05 mm from the GND track
CASES = {
    "S-F2": {"after": _drop_fill},
    "S-F3": {"after": _move_outline(-0.5)},
    "S-F4": {"change": lambda r: (_open_led(r), _rename("LED_ANODE", "DATA[0]")(r))},
    "S-F5n": {"change": _flood},
    "S-P0": {"change": _library_footprints},
    "S-P2": {"change": _library_footprints, "after": _drop_fill},
    "S-P3": {"change": _library_footprints, "after": _move_outline(1)},
    "C00": {"dru": _dru(WIDE_RULE)},
    "C01": {"change": _bare_led, "pro": _severities("ignore", "unconnected_items"), "judge": True},
    "C02": {**TOUCH, "pro": _severities("ignore", *FOUR), "judge": True},
    "C03": {**NEAR, "dru": _dru(f'(rule "quiet" (severity ignore) (condition "{TRACKS}") (constraint clearance (min 0.2mm)))'),
            "judge": True},
    "C04": {**NEAR, "pro": _class_clearance(0.04), "judge": True},
    "C05": {"tracks": SPUR, "dru": _dru(WIDE_RULE, '(rule "drill" (constraint hole_size (min 0.2mmm)))'),
            "judge": True, "judge_dru": _dru(WIDE_RULE)},
    "C06": {"tracks": SPUR, "dru": _dru("# supply tracks keep 0.5 mm " + WIDE_RULE),
            "judge": True, "judge_dru": _dru("# supply tracks keep 0.5 mm", WIDE_RULE)},
    "C07": {"tracks": SPUR, "pro": _class_clearance("0.5"), "judge": True, "judge_pro": _class_clearance(0.5)},
    "C08": {"tracks": SPUR, "no_project": True, "judge": True, "judge_pro": _class_clearance(0.5)},
    "C09": {"change": _bare_led, "after": _two_pads_one_uuid},
    "C10": {"change": _second_zone, "after": _second_zone_empty_one_uuid},
    "C11": {"after": _old_version},
    "C12": {"change": lambda r: (_bare_led(r), _rename("LED_ANODE", "LED{slash}ANODE")(r))},
    "C13": {**TOUCH, "exclude": ("tracks_crossing",), "judge": True},
    "C14": {"change": _bare_led, "exclude": ("unconnected_items",), "judge": True},
    "C15": {**TOUCH, "pro": _class_clearance(0, 0), "judge": True},
    "C16": {"change": _part_over_header, "pro": _severities("ignore", "courtyards_overlap"), "judge": True},
}


# --- building -------------------------------------------------------------------------------------


def _change(name, root):
    if name.startswith("C"):  # no board of group C has a warning that could give it away
        _no_library(root)
    if CASES[name].get("change"):
        CASES[name]["change"](root)


def _edit(pcb, change):
    root = wl.load(pcb)
    change(root)
    wl.save(root, pcb)


def _project(path, change):
    data = json.loads(BASE.with_suffix(".kicad_pro").read_text(encoding="utf-8"))
    if change:
        change(data)
    wl.save_project(data, path)


def _rules(path, text):
    wl.save_bytes(text.encode(), path, verify=lambda temp: wl.same_bytes(temp, text.encode()))


def _spec(a, b):
    return {"start": [a[0] - OX, a[1] - OY], "end": [b[0] - OX, b[1] - OY], "width_mm": W, "layer": "F.Cu", "net": "VCC"}


def _add_traces(pcb, specs):
    mcp = MCPServer("build")
    routing.build(mcp)
    result = {t.name: t.fn for t in mcp._tool_manager.list_tools()}["add_traces"](str(pcb), specs)  # type: ignore[attr-defined]
    if result.get("status") != "complete" or result.get("errors"):
        raise RuntimeError(f"add_traces refused: {str(result)[:400]}")


def _exclusions(pcb, kinds):
    """KiCad's own text of an exclusion: type|x|y|first uuid|second uuid, in nanometres. The JSON report names no
    marker place: it is the crossing for a short of two tracks (always SHORT_AT here) and an item's place for an open
    net. Every candidate is offered, and KiCad takes the one that fits."""
    report = kicad_cli.run_drc(pcb, refill_zones=True)
    out = []
    for v in [*report["violations"], *report["unconnected_items"]]:
        if v["type"] in kinds:
            a, b = v["items"][:2]
            places = {(round(i["pos"]["x"] * 1e6), round(i["pos"]["y"] * 1e6)) for i in (a, b)} | {SHORT_AT}
            out += [f"{v['type']}|{x}|{y}|{p['uuid']}|{q['uuid']}" for x, y in places for p, q in ((a, b), (b, a))]
    return sorted(out)


def build(name: str, out: Path) -> Path:
    case = CASES[name]
    folder = out / name
    folder.mkdir(parents=True)
    pcb = folder / f"{name}.kicad_pcb"
    shutil.copyfile(BASE.with_suffix(".kicad_pcb"), pcb)
    pro = pcb.with_suffix(".kicad_pro")
    _project(pro, case.get("pro"))
    if name.startswith("C") or case.get("change"):
        _edit(pcb, lambda root: _change(name, root))
    if case.get("tracks"):
        _add_traces(pcb, [_spec(a, b) for a, b in case["tracks"]])
    if case.get("dru"):
        _rules(pcb.with_suffix(".kicad_dru"), case["dru"])
    if case.get("exclude"):
        texts = _exclusions(pcb, case["exclude"])
        _project(pro, lambda d: d["board"]["design_settings"].update(drc_exclusions=texts))
    if case.get("no_project"):
        pro.unlink()
    vb.kicad_refill_in_place(pcb, timeout=300, compare_only=True)
    if case.get("no_project"):
        pro.unlink(missing_ok=True)
    if case.get("after"):
        _edit(pcb, case["after"])
    for extra in folder.iterdir():  # KiCad's window state and lock files are no input
        if extra.suffix not in (".kicad_pcb", ".kicad_pro", ".kicad_dru"):
            shutil.rmtree(extra) if extra.is_dir() else extra.unlink()
    if case.get("judge"):
        judge = out / "judge" / name
        judge.mkdir(parents=True)
        _project(judge / pro.name, case.get("judge_pro"))
        if case.get("judge_dru"):
            _rules(judge / f"{name}.kicad_dru", case["judge_dru"])
    return pcb


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    out = Path(sys.argv[1])
    for name in sys.argv[2:] or CASES:
        print(name, build(name, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
