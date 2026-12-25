"""What copper a via touches, and why KiCad gives a via another net than the file (issue 639).

KiCad (``connectivity_algo.cpp``) gives a via the net of a zone fill only when nothing but fills touches it; a track, pad
or other via on it decides otherwise. Measured with kicad-cli 10.0.9: a VCC via added or moved into the stored fill of a
GND pour becomes GND, also with a VCC track beside it that does not reach it; with a VCC track on it, it stays VCC.
"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path
from typing import Any

from boardproof import changed_copper, raw_geometry, write_layer

_TOUCH = 1e-6  # mm: copper that meets exactly is touching


def touching(items: Iterable[Any], via: Any) -> list[tuple[Any, str]]:
    """``(item, layer)`` for every item of ``changed_copper._read_items`` whose copper meets the via's on a layer it spans."""
    found = []
    for layer, core, radius in via.shapes:
        for item in items:
            if item is not via and any(on == layer and core.distance(other) <= radius + r + _TOUCH for on, other, r in item.shapes):
                found.append((item, layer))
    return found


def row(item: Any, layer: str) -> dict:
    return {"kind": item.kind, "uuid": item.uuid, "net": item.net, "layer": layer, **({"owner": item.owner} if item.owner else {})}


def add_causes(pcb: str | Path, differences: list[dict]) -> None:
    """Give each via among ``net_propagation``'s differences a ``cause``; what is not proven is ``not_determined``."""
    vias = [d for d in differences if d["kind"] == "via"]
    if not vias:
        return
    try:
        root = write_layer.load(pcb)
        items = changed_copper._read_items(root, [])[0]
        table = raw_geometry.net_table(root)
        drawn = {raw_geometry.net_name(n, table) for n in root.children if not n.is_atom and n.name.startswith("gr_") and n.find("net") is not None}
        for d in vias:
            d["cause"] = _cause(d, items, drawn)
    except Exception as exc:  # noqa: BLE001 - an explanation that cannot be proven is not given
        for d in vias:
            d["cause"] = {"kind": "not_determined", "why": f"the copper at the via could not be read: {exc}"}


def _cause(d: dict, items: dict[str, Any], drawn: set[str]) -> dict:
    if d["uuid"] not in items:
        return {"kind": "not_determined", "why": "its uuid does not name one item of the board"}
    touched = touching(items.values(), items[d["uuid"]])
    if other := [row(item, layer) for item, layer in touched if item.kind != "zone"]:
        return {"kind": "touches_other_copper", "touches": other}
    pour = [(item, layer) for item, layer in touched if item.net == d["kicad_net"]]
    if not pour:
        return {"kind": "not_determined", "why": f"it touches no track, pad or via, and no stored fill of net {d['kicad_net']!r}"}
    if d["kicad_net"] in drawn:
        return {"kind": "not_determined", "why": f"the board has a copper graphic of net {d['kicad_net']!r}, whose shape is not read"}
    return {
        "kind": "in_pour_without_own_copper", "pour_net": d["kicad_net"],
        "layers": list(dict.fromkeys(layer for _i, layer in pour)), "zones": sorted({item.uuid for item, _l in pour}),
        "resolved_by": f"a track of net {d['written_net']!r} that ends on the via, laid before the zones are refilled: KiCad then keeps "
                       "the via's net and a refill cuts the pour back from it; a refill without that track does not",
    }
