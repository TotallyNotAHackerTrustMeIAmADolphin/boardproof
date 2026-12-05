"""Labels on DRC findings (issue 327; research note docs/research-drc-net-tie-false-alarms.md).

A label is an annotation only: ``label_findings`` returns copies of the findings, each with a ``labels`` list added,
in the same order and number. It never removes, merges, reorders or changes a finding, a count, a severity or a
verdict. A label comes only from joining the finding's item uuids against the raw ``.kicad_pcb`` S-expression (hard
rule 2), never from description text (which kicad-cli localises).

Labels (each a dict with ``label`` and context):
- ``net_tie_bridge`` with ``net_tie`` ``tied_net`` or ``foreign_net``: one item is a copper graphic of a footprint
  with ``net_tie_pad_groups``. ``tied_net`` only when the other item's net is the (non-empty) net of a grouped pad
  that the graphic is proven to touch (a vertex or edge midpoint of the graphic on that pad's copper); otherwise
  ``foreign_net``: the other item's net is not proven to be a tied net. KiCad itself exempts the tied case.
- ``undeclared_bridge``: a copper graphic of a footprint without ``net_tie_pad_groups`` against a pad of the same
  footprint.
- ``netless_pad``: an item is a pad with no net (KiCad does not exempt it).
- ``unknown``: an item whose uuid is not in the raw board (KiCad gives pads without a uuid a fresh one each run),
  a uuid that the raw board carries more than once, or a board that could not be read; ``reason`` says which.
Every label is a candidate explanation, never a waiver.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from boardproof import raw_geometry as rg

_GRAPHICS = ("fp_line", "fp_poly", "fp_rect", "fp_circle", "fp_arc")
_NETTED = ("segment", "arc", "via", "zone", "gr_line", "gr_poly", "gr_rect", "gr_circle", "gr_arc")
NOTE = "labels are candidate explanations from the raw board; they never remove, waive or reclassify a finding"


def _is_copper(layer: str) -> bool:
    return layer in ("F.Cu", "B.Cu") or (layer.startswith("In") and layer.endswith(".Cu"))


def _points(node: Any) -> list[tuple[float, float]]:
    """Vertices and edge midpoints of a footprint graphic, in its footprint's own frame."""
    def xy(name: str) -> tuple[float, float] | None:
        sub = node.find(name)
        return None if sub is None or len(sub.values) < 2 else (rg.num(sub.values[0], name), rg.num(sub.values[1], name))

    if node.name == "fp_poly":
        pts = node.find("pts")
        ring = [(rg.num(c.values[0], "xy"), rg.num(c.values[1], "xy"))
                for c in (pts.children if pts is not None else []) if not c.is_atom and c.name == "xy"]
    elif node.name == "fp_rect":
        a, b = xy("start"), xy("end")
        ring = [a, (b[0], a[1]), b, (a[0], b[1])] if a and b else []
    else:  # line, arc (start mid end), circle (center end): the points given
        ring = [p for p in (xy("start"), xy("mid"), xy("end"), xy("center")) if p]
        return ring
    return ring + [((p[0] + q[0]) / 2, (p[1] + q[1]) / 2) for p, q in zip(ring, ring[1:] + ring[:1], strict=True)]


def _index(pcb_path: Path) -> dict[str, dict]:
    """uuid -> what the raw board says about that item."""
    root = rg._root(pcb_path)
    table = rg.net_table(root)
    copper = rg.board_copper_layers(root)
    out: dict[str, dict] = {}
    seen: set[str] = set()
    duplicates: set[str] = set()
    stack = [root]
    while stack:  # every node with its own uuid resolves; the readers below add what the labels need
        node = stack.pop()
        stack += [c for c in node.children if not c.is_atom]
        uuid = rg.direct_uuid(node) if node is not root else ""
        if uuid:
            (duplicates if uuid in seen else seen).add(uuid)
            out.setdefault(uuid, {"kind": node.name})
    for node in root.children:
        if not node.is_atom and node.name in _NETTED:
            out[rg.direct_uuid(node)] = {"kind": node.name, "net": rg.net_name(node, table)}
    for fp in (c for c in root.children if not c.is_atom and c.name == "footprint"):
        ref = rg.reference_of(fp)
        x, y, angle = rg.at_of(fp, f"footprint {ref}")
        groups_node = fp.find("net_tie_pad_groups")
        groups = [{n.strip() for n in str(g).split(",") if n.strip()} for g in (groups_node.values if groups_node is not None else [])]
        pads = []
        for pad in (c for c in fp.children if not c.is_atom and c.name == "pad"):
            entry = {"kind": "pad", "footprint": ref, "net": rg.net_name(pad, table), "number": str(pad.children[0].value)}
            entry["geometry"] = rg.read_pad(pad, (x, y), angle, f"footprint {ref}", copper)
            pads.append(entry)
            out[rg.direct_uuid(pad)] = entry
        grouped = [p for p in pads if any(p["number"] in g for g in groups)]
        for g in (c for c in fp.children if not c.is_atom and c.name in _GRAPHICS):
            layer_node = g.find("layer")
            layer = str(layer_node.values[0]) if layer_node is not None and layer_node.values else ""
            if not _is_copper(layer):
                continue
            touched = set()
            for local in _points(g):
                point = rg.place((x, y), angle, local)
                touched |= {p["net"] for p in grouped if rg.pad_covers(p["geometry"], layer, point) is True}
            out[rg.direct_uuid(g)] = {"kind": "fp_copper_graphic", "footprint": ref, "net_tie": bool(groups),
                                      "tied_nets": touched}
    out.pop("", None)
    out.update({u: {"kind": "duplicate"} for u in duplicates})
    return out


def _labels(items: list, index: dict[str, dict]) -> list[dict]:
    resolved = []
    labels: list[dict] = []
    for item in items if isinstance(items, list) else []:
        uuid = item.get("uuid") if isinstance(item, dict) else None
        entry = index.get(uuid) if isinstance(uuid, str) else None
        if entry is not None and entry["kind"] == "duplicate":
            labels.append({"label": "unknown", "uuid": uuid, "reason": "duplicate uuid in the raw board"})
            entry = None
        elif entry is None:
            labels.append({"label": "unknown", "uuid": uuid, "reason": "item uuid not found in the raw board"})
        resolved.append(entry)
    for i, entry in enumerate(resolved):
        if entry is None:
            continue
        others = [o for j, o in enumerate(resolved) if j != i and o is not None]
        if entry["kind"] == "pad" and entry["net"] == "":
            labels.append({"label": "netless_pad", "footprint": entry["footprint"], "pad": entry["number"]})
        if entry["kind"] != "fp_copper_graphic":
            continue
        if entry["net_tie"]:
            for other in others:
                net = other.get("net")
                tied = net is not None and net != "" and net in entry["tied_nets"]
                labels.append({"label": "net_tie_bridge", "net_tie": "tied_net" if tied else "foreign_net",
                                "footprint": entry["footprint"], "net": net})
        elif any(o["kind"] == "pad" and o["footprint"] == entry["footprint"] for o in others):
            labels.append({"label": "undeclared_bridge", "footprint": entry["footprint"]})
    return labels


def label_findings(pcb_path: str | Path, findings: list) -> tuple[list, str | None]:
    """Copies of ``findings`` with ``labels`` added, and the reason labelling failed (None when it ran). On any
    failure every finding gets one ``unknown`` label with that reason; the findings themselves are unchanged."""
    if not findings:
        return [], None
    try:
        index = _index(Path(pcb_path))
        error = None
    except Exception as exc:  # noqa: BLE001 - labels are annotations: a failure must never touch the DRC result
        index, error = None, f"labels unavailable: the raw board could not be read ({type(exc).__name__}: {exc})"
    out = []
    for finding in findings:
        if not isinstance(finding, dict):
            out.append(finding)
            continue
        try:
            labels = _labels(finding.get("items"), index) if index is not None else None
        except Exception as exc:  # noqa: BLE001 - same rule, per finding
            labels, error = None, error or f"labels unavailable for a finding ({type(exc).__name__}: {exc})"
        out.append(dict(finding, labels=labels if labels is not None else [{"label": "unknown", "reason": error}]))
    return out, error
