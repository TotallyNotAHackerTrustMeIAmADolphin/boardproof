"""Power-like nets left in the Default net class (GitHub issue 539).

Read-only and batch: one call looks at every net of the board. Nets that nobody classed are routed at the Default width with
a clean DRC, so DRC never says anything about them. A net is **power-like** when any of these holds:

* its name matches a pattern of a role (``DEFAULT_PATTERNS``; a caller can replace a role's patterns) or the caller named it
  in ``power_nets``;
* a pad on it has the pin type ``power_in`` or ``power_out`` (the raw ``(pintype)`` token KiCad writes from the netlist);
* a pad on it belongs to a regulator or driver footprint (``DRIVER_PART_PATTERN`` on Value, Description or footprint name of a
  U/IC/VR/PS/REG reference, or a reference in ``driver_refs``);
* every track on it is at or below the Default width while a sibling net is wider (by its tracks or its class). A sibling is
  power-like by one of the three rules above (a class alone does not make it so, and an ignored net is none) and has the same
  whole name except for digits or a phase letter (A, B, C, U, V, W).

``CSN`` is also a chip select, so it is a sense name only when the ``CSP`` net with the same head and suffix is on the
board (same sheet path, or the same part for auto-named nets). ``CSP_EN`` and ``CSN_EN`` are neither. ``{slash}``, KiCad's
escape for "/" inside a net name, separates words.

Class membership is resolved as ``board_rules`` resolves it (the project's patterns and assignments). A net is "in the Default
class" when no class the project defines applies to it. Track widths are the raw ``(width)`` tokens of the top-level
``(segment)`` and ``(arc)`` nodes. ``track_width`` rules of the ``.kicad_dru`` are shown on a finding, never used to clear it.
Anything that cannot be read or measured makes the result ``incomplete``, never ``none_found``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from boardproof import board_rules, decoupling_check, dru, output_detail, raw_geometry, write_layer

# Order matters: the first role that matches names the net's kind ("VBAT_SNS" is sense, not supply).
DEFAULT_PATTERNS: dict[str, tuple[str, ...]] = {
    "sense": (r"SENSE", r"^[IV]SEN", r"(^|_)[IV]?(SNS|SHUNT|KELVIN)([_\d+-]|[PN]?$)", r"(^|_)[IV]?CS_?P(?!_EN(_|$))(?!(?<=^ICSP)_(DAT|DATA|CLK)(_|$))(?=[_\d+-]|$)"),
    "gate_drive": (
        r"GATE(?!WAY)",
        r"(^|_)(GH|GL|HG|LG|HO|LO|HDRV|LDRV|DRVH|DRVL|BST|VBST|BOOTSTRAP)\d*[ABCUVW]?(_|$)",
    ),
    "switch": (
        r"(^|_)(SW|SWN|VSW|LX|PHASE)(\d*|_?[ABCUVW])(_?NODE)?$",
        r"SW(ITCH)?_?NODE",
        r"(^|_)PHASE(_|\d|$)",
    ),
    "ground": (decoupling_check.GROUND_NAME_PATTERN, r"(^|_)[ADPCS]?GND(_|\d|$)"),
    "supply": (
        *decoupling_check.POWER_NAME_PATTERNS,
        r"^\+[A-Z]\w*$",
        r"(^|_)(VCC|VDD|VEE|VBUS|VBAT|VIN|VOUT|VSYS|VPP|VMOT)\d*(_|$)",
        r"(^|_)(PWR|POWER|SUPPLY)\d*$",
        r"(^|_)\d+V\d*(_|$)",
    ),
}
ROLES = tuple(DEFAULT_PATTERNS)
DRIVER_PART_PATTERN = (
    r"regulator|(?<![a-z])(ldo|buck|boost)(?![a-z])|dc[-_ /]?dc|driver_(fet|motor|led)"
    r"|(gate|motor|mosfet|half.?bridge|full.?bridge|h.?bridge|led)[-_ ]*driver"
)
_DRIVER_REF = re.compile(r"^(U|IC|VR|PS|REG)\d")
# the negative side of a current-sense pair (any suffix but the enable "_EN"); alone it is a chip select
_SENSE_NEGATIVE = re.compile(r"^(?P<head>(.*_)?[IV]?CS_?)N(?P<tail>(?!_EN(_|$))([_\d+-].*)?)$")
_AUTO_NAME = re.compile(r"^Net-\((?P<ref>[A-Za-z_#]+\d+)-(?P<pin>.*?)(-Pad\w+)?\)$")
# a kind suggests an existing class whose name matches one of these, in this order of preference
_CLASS_NAMES = {
    "gate_drive": (r"gate|^gd", r"driv"),
    "switch": (r"switch|swnode|phase|^sw(?![a-z])", r"power|pwr"),
    "sense": (r"sense|sns|kelvin", r"analog"),
    "ground": (r"gnd|ground", r"power|pwr"),
    "supply": (r"supply|vcc|rail", r"power|pwr"),
    "power_pin": (r"power|pwr", r"supply"),
    "driver_part": (r"power|pwr", r"driv"),
    "sibling_width": (r"power|pwr",),
}
_TOL = 1e-6

NOT_CHECKED = [
    "Power-like is a heuristic over names, pin types and part descriptions: a power net with a signal name, no power pin and "
    "no recognised part is not found (name it in power_nets), and a listed net may be a plain signal (ignore_nets).",
    "Only class membership and track width are looked at: not clearance, vias, zone fill, current or temperature rise. A net "
    "in a named class is not checked at all, however thin its tracks.",
    "Not a verdict on the board and not verify_board.",
]


def _error(reason: str, **extra: Any) -> dict:
    return {"status": "error", "reason": reason, **extra}


def _names(value: Any) -> bool:
    return value is None or (isinstance(value, list) and all(isinstance(v, str) for v in value))


def _compile(patterns: Any) -> dict[str, list[re.Pattern]] | str:
    """The patterns per role, or why the caller's cannot be used."""
    merged: dict[str, Any] = dict(DEFAULT_PATTERNS)
    if patterns is not None:
        if not isinstance(patterns, dict) or set(patterns) - set(ROLES):
            return f"patterns must be an object with keys from {list(ROLES)}"
        for role, values in patterns.items():
            if not isinstance(values, list) or not all(isinstance(v, str) and v for v in values):
                return f"patterns.{role} must be a list of non-empty regular expressions"
            merged[role] = values
    try:
        return {role: [re.compile(p, re.IGNORECASE) for p in values] for role, values in merged.items()}
    except re.error as exc:
        return f"a pattern is not a valid regular expression: {exc}"


def _words(text: str) -> str:
    """A net name or pin name without KiCad's ``{slash}`` escape and overbar markup."""
    return text.replace("{slash}", "_").replace("~{", "").replace("}", "")


def _name_role(net: str, patterns: dict[str, list[re.Pattern]]) -> tuple[str, str] | None:
    """``(role, the text that was matched)``. An auto-named net ``Net-(U3-SW)`` is judged by its pin name."""
    auto = _AUTO_NAME.match(net)
    raw = auto["pin"] if auto else net.rsplit("/", 1)[-1]
    text = _words(raw)
    if auto:
        if auto["ref"].startswith("Q") and re.fullmatch(r"G(_\d+)?", text):
            return "gate_drive", text
        if text.startswith("Pad"):
            return None
    # the name as a whole, then each side of a slash on its own ("SW/OUT" is a switch pin)
    sides = [text, *(_words(side) for side in raw.split("{slash}") if "{slash}" in raw)]
    for role, compiled in patterns.items():
        if any(p.search(side) for p in compiled for side in sides):
            return role, text
    return None


def _place(net: str) -> tuple[str, str]:
    """``(where, judged name)``: the part and pin name of an auto-named net, else the sheet path and last segment."""
    auto = _AUTO_NAME.match(net)
    where, name = (auto["ref"], auto["pin"]) if auto else net.rpartition("/")[::2]
    return where.upper(), _words(name).upper()


def _stem(net: str) -> str | None:
    """What two sibling nets share: the whole name with digits and a trailing phase letter blanked, per path segment."""
    if _AUTO_NAME.match(net) or net.startswith("unconnected-("):
        return None
    parts = [re.sub(r"\d+", "#", part) for part in net.upper().replace("{SLASH}", "_").split("/")]
    parts = [re.sub(r"(?<=[_#])[ABCUVW]$", "*", part) for part in parts]
    return "/".join(parts) if len(re.findall(r"[A-Z]", parts[-1])) >= 2 else None


def _property(footprint: Any, name: str) -> str:
    for node in footprint.children:
        if not node.is_atom and node.name == "property" and node.values and str(node.values[0]) == name:
            return str(node.values[1]) if len(node.values) > 1 else ""
    return ""


def _read_board(src: Path, driver_refs: set[str], unmeasured: list[str]) -> dict[str, Any]:
    """Per net: pads, power pins, driver-part pads, track widths and zone count, all from raw tokens."""
    root = write_layer.load(src)
    table = raw_geometry.net_table(root)
    names = board_rules._board_net_names(src)
    nets: dict[str, dict[str, Any]] = {
        n: {"pads": 0, "power_pins": [], "driver_pads": [], "widths": set(), "tracks": 0, "zones": 0} for n in names
    }
    parts: dict[str, str] = {}
    refs: set[str] = set()
    for node in root.children:
        if node.is_atom:
            continue
        if node.name in ("segment", "arc"):
            net = raw_geometry.net_name(node, table)
            if not net:
                continue
            nets[net]["tracks"] += 1
            width = node.find("width")
            try:
                value = raw_geometry.num(width.values[0], "width") if width is not None and width.values else None
            except raw_geometry.RawGeometryError:
                value = None
            if value is None or value <= 0:
                unmeasured.append(f"{node.name} on {net}: no readable (width)")
            else:
                nets[net]["widths"].add(value)
        elif node.name == "zone":
            net = raw_geometry.net_name(node, table)
            if net:
                nets[net]["zones"] += 1
        elif node.name == "footprint":
            ref = raw_geometry.reference_of(node)
            refs.add(ref)
            basis = ""
            if ref in driver_refs:
                basis = "driver_refs"
            elif _DRIVER_REF.match(ref):
                text = " ".join([_property(node, "Value"), _property(node, "Description"), str(node.values[0]) if node.values else ""])
                found = re.search(DRIVER_PART_PATTERN, text, re.IGNORECASE)
                if found:
                    basis = f"text {found.group()!r}"
            if basis:
                parts[ref] = basis
            for pad in (c for c in node.children if not c.is_atom and c.name == "pad"):
                net = raw_geometry.net_name(pad, table)
                if not net:
                    continue
                label = f"{ref}.{pad.values[0] if pad.values else '?'}"
                entry = nets[net]
                entry["pads"] += 1
                if basis:
                    entry["driver_pads"].append(label)
                kind = pad.find("pintype")
                if kind is None or not kind.values:
                    unmeasured.append(f"pad {label} on {net}: no pintype, so a power pin on it would not be seen")
                elif str(kind.values[0]).split("+")[0] in ("power_in", "power_out"):
                    entry["power_pins"].append(f"{label} {kind.values[0]}")
    return {"nets": nets, "parts": parts, "refs": refs}


def _project_data(project: Path) -> dict:
    data = board_rules._read_project(project)
    classes = (data.get("net_settings") or {}).get("classes")
    if not isinstance(classes, list) or not any(isinstance(c, dict) and c.get("name") == "Default" for c in classes):
        raise ValueError("no net_settings.classes with a Default class")
    return data


def _width_rules(rules: list[dru.Rule], net: str, chain: list[str]) -> list[dict]:
    ctx = dru.NetCtx(net, tuple(chain))
    out = []
    for rule in rules:
        for constraint in rule.constraints:
            if constraint.kind != "track_width":
                continue
            applies = dru.matches(rule.condition, ctx, ctx)
            if applies is not False:
                out.append(
                    {"rule": rule.name, "applies": "yes" if applies and not rule.layer else "maybe", "min_mm": constraint.min_mm}
                )
    return out


def _suggest(kind: str, sibling: dict | None, classes: list[str]) -> tuple[str | None, str]:
    if sibling and sibling["class"] != "Default":
        return sibling["class"], f"the class of the sibling {sibling['net']}"
    for pattern in _CLASS_NAMES[kind]:
        found = sorted(c for c in classes if re.search(pattern, c, re.IGNORECASE))
        if found:
            return found[0], f"existing class whose name fits {kind}"
    return None, f"no existing class fits: define a {kind} class (propose_board_rules)"


def find_default_class_power_nets(
    pcb_path: str | Path,
    *,
    power_nets: list[str] | None = None,
    ignore_nets: list[str] | None = None,
    driver_refs: list[str] | None = None,
    patterns: dict[str, list[str]] | None = None,
    detail: bool = False,
) -> dict:
    src = Path(pcb_path)
    if not src.is_file():
        return _error(f"file not found: {pcb_path}")
    if not (_names(power_nets) and _names(ignore_nets) and _names(driver_refs)):
        return _error("power_nets, ignore_nets and driver_refs must be lists of strings")
    compiled = _compile(patterns)
    if isinstance(compiled, str):
        return _error(compiled)

    reasons: list[str] = []
    unmeasured: list[str] = []

    def stopped(reason: str) -> dict:
        return {
            "status": "incomplete",
            "summary": {"coverage_complete": False},
            "incomplete_reasons": [reason],
            "pcb_path": str(src),
            "not_checked": NOT_CHECKED,
        }

    project = src.with_suffix(".kicad_pro")
    if not project.is_file():
        return stopped(f"the board has no project file of its own ({project.name}): net classes live there")
    try:
        data = _project_data(project)
        class_names = [str(c.get("name")) for c in data["net_settings"]["classes"] if c.get("name") != "Default"]
        default_width = board_rules._class_value(data, "Default", "track_width")
    except Exception as exc:  # noqa: BLE001 - whatever is wrong with the project, it is not read
        return stopped(f"could not read the net classes of {project.name}: {exc}")
    try:
        board = _read_board(src, set(driver_refs or []), unmeasured)
    except Exception as exc:  # noqa: BLE001 - an unknown net form or token is never guessed
        return stopped(f"could not read the board: {exc}")
    nets = board["nets"]
    if not nets:
        return stopped("the board has no nets, so no net was checked")
    if unknown := sorted(set(driver_refs or []) - board["refs"]):
        reasons.append(f"driver_refs not on the board, so no pads were counted for them: {unknown}")

    rules: list[dru.Rule] = []
    try:
        text, problem = board_rules._rules_text(src)
        if text is not None:
            rules, _version, problems = dru.parse(text)
            problem = f"{src.stem}{dru.DRU_SUFFIX}: {'; '.join(problems)}" if problems else None
    except Exception as exc:  # noqa: BLE001
        problem = f"could not read {src.stem}{dru.DRU_SUFFIX}: {exc}"
    if problem:
        reasons.append(problem)
    if default_width is None:
        reasons.append("the Default class defines no track_width, so no track can be compared with it")

    chains: dict[str, list[str]] = {}
    for net in sorted(nets):
        try:
            chains[net] = board_rules._netclass_chain(data, net)
        except board_rules.UnsupportedNetclassPattern as exc:
            if exc.kind == "pattern":
                return stopped(str(exc))
            unmeasured.append(f"net {net}: {exc}")
        except Exception as exc:  # noqa: BLE001 - malformed pattern or assignment entries
            return stopped(f"could not resolve the net classes of {project.name}: {exc}")

    defined = set(class_names)

    def class_of(net: str) -> str:
        return next((c for c in chains.get(net, []) if c in defined), "Default")

    def widest(net: str) -> float:
        by_class = board_rules._class_value(data, class_of(net), "track_width") if class_of(net) != "Default" else None
        return max([*nets[net]["widths"], by_class or 0.0])

    skipped = {n for n, e in nets.items() if n.startswith("unconnected-(") and e["pads"] <= 1 and not e["tracks"]}
    ignored = sorted(set(ignore_nets or []) & set(nets))
    wanted = set(power_nets or [])
    missing = sorted(wanted - set(nets))
    if missing:
        reasons.append(f"power_nets not on the board, so not checked: {missing}")

    places = {_place(n) for n in nets}
    marked: dict[str, tuple[str, list[str]]] = {}  # net -> (kind, basis)
    for net, entry in nets.items():
        if net in skipped or net in ignored:
            continue
        kind, basis = None, []
        by_name = _name_role(net, compiled)
        where, name = _place(net)
        negative = _SENSE_NEGATIVE.match(name)
        if not by_name and negative and "sense" not in (patterns or {}):
            if (where, f"{negative['head']}P{negative['tail']}") in places:
                by_name = ("sense", name)
        if by_name:
            kind = by_name[0]
            basis.append(f"name {by_name[1]!r} is a {kind} name")
        if net in wanted:
            kind = kind or "supply"
            basis.append("named in power_nets")
        if entry["power_pins"]:
            kind = kind or "power_pin"
            basis.append("power pin " + ", ".join(sorted(entry["power_pins"])[:3]))
        if entry["driver_pads"]:
            kind = kind or "driver_part"
            basis.append("regulator or driver pad " + ", ".join(sorted(entry["driver_pads"])[:3]))
        if kind:
            marked[net] = (kind, basis)

    stems: dict[str, list[str]] = {}
    for net in sorted(nets):
        if stem := _stem(net):
            stems.setdefault(stem, []).append(net)
    def wider_sibling(net: str) -> dict | None:
        entry = nets[net]
        if default_width is None or not entry["widths"] or max(entry["widths"]) > default_width + _TOL:
            return None
        # only a power-like net (marked, so never an ignored one) is evidence
        found = [(widest(n), n) for n in stems.get(_stem(net) or "", []) if n != net and n in marked]
        found = [(width, name) for width, name in found if width > default_width + _TOL]
        if not found:
            return None
        width, name = min(found, key=lambda f: (-f[0], f[1]))
        return {"net": name, "width_mm": round(width, 6), "class": class_of(name)}

    findings: list[dict] = []
    in_class = 0
    for net in sorted(nets):
        if net in skipped or net in ignored or net not in chains:
            continue
        if class_of(net) != "Default":
            in_class += net in marked
            continue
        kind, basis = marked.get(net, (None, []))
        sibling = wider_sibling(net)
        if kind is None:
            if sibling is None:
                continue
            kind, basis = "sibling_width", [f"all tracks at the Default width while {sibling['net']} is wider"]
        widths = sorted(round(w, 6) for w in nets[net]["widths"])
        suggested, why = _suggest(kind, sibling, class_names)
        shown = "/".join(f"{w:g}" for w in widths) + " mm" if widths else "unrouted" if not nets[net]["tracks"] else "width unknown"
        findings.append(
            {
                "net": net,
                "kind": kind,
                "basis": basis,
                "class": "Default",
                "assigned_undefined_classes": [c for c in chains[net] if c not in defined and c != "Default"],
                "tracks": nets[net]["tracks"],
                "track_widths_mm": widths,
                "default_width_mm": default_width,
                "zones": nets[net]["zones"],
                "wider_sibling": sibling,
                "track_width_rules": _width_rules(rules, net, chains[net]),
                "suggested_class": suggested,
                "suggested_basis": why,
                "line": f"{kind} {net}: class Default, tracks {shown}, suggested {suggested or 'none'}",
            }
        )
    findings.sort(key=lambda f: f["line"])

    if unmeasured:
        reasons.append(
            f"{len(unmeasured)} item(s) could not be measured (see unmeasured: a pad without pintype, a track without "
            "width, or a net whose class cannot be resolved)"
        )
    status = "incomplete" if reasons else "findings" if findings else "none_found"
    out: dict[str, Any] = {
        "status": status,
        "summary": {
            "nets": len(nets),
            "power_like_nets": len(marked.keys() | {f["net"] for f in findings}),
            "in_default_class": len(findings),
            "power_like_nets_in_a_class": in_class,
            "unconnected_pins_skipped": len(skipped),
            "coverage_complete": not reasons,
        },
        **output_detail.capped("findings", findings, detail),
        "incomplete_reasons": reasons,
        **output_detail.listing("unmeasured", unmeasured, detail),
        "driver_parts": [{"ref": r, "basis": b} for r, b in sorted(board["parts"].items())],
        "ignored_nets": ignored,
        "ignore_unmatched": sorted(set(ignore_nets or []) - set(nets)),
        "pcb_path": str(src),
        "not_checked": NOT_CHECKED,
    }
    return out
