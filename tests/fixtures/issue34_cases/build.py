"""Rebuild the scratch boards of the issue 34 comparison (docs/research-issue34-comparison.md, issue 408).

Run from the repo root: python tests/fixtures/issue34_cases/build.py OUTDIR [case ...]
Writes OUTDIR/<case>.kicad_pcb (plus .kicad_pro/.kicad_prl where the base has them); no case
argument builds all. Every mutation goes through the write layer (load/save, set_number,
set_string, node remove/insert) or the add_traces tool; no file is edited as text.

- Table 1 (T1-*): base = tests/fixtures/uw/r1fr/out/rung1_usbc_attiny1616.kicad_pcb refilled and saved
  by kicad-cli (vb.kicad_refill_in_place). That refill is not byte-stable, so T1 outputs are not either.
  F2 is the shipped board unchanged; F5 is the base board (its DRC report is injected through the
  drc= test seam at measure time). B2 and B3 copy the longest /LED_A segment, the one B1 removes.
- Table 2 (T2-*): base = the committed tests/fixtures/verify_pass_base/ board, no refill after the
  mutation. B2b and B3b are built by tests/fixtures/verify_b2_b3/build.py.
"""
import copy
import math
import shutil
import sys
import uuid
from pathlib import Path

from mcp.server.mcpserver import MCPServer  # same import the routing tests use

from boardproof import verify_board as vb
from boardproof import write_layer as wl
from boardproof.toolsets import routing

ROOT = Path(__file__).resolve().parents[1]
T1_SRC = ROOT / "uw" / "r1fr" / "out" / "rung1_usbc_attiny1616.kicad_pcb"
T2_SRC = ROOT / "verify_pass_base" / "verify_pass_base"
OX, OY = 136.0, 77.5  # add_traces is board-local on the T2 base: Edge.Cuts min corner


def _lists(node):
    return [c for c in node.children if not c.is_atom]


def _walk(node):
    yield node
    for c in _lists(node):
        yield from _walk(c)


def _footprint(root, ref):
    for fp in (c for c in _lists(root) if c.name == "footprint"):
        for p in (c for c in _lists(fp) if c.name == "property"):
            if p.values[:2] == ["Reference", ref]:
                return fp
    raise KeyError(ref)


def _child(node, name):
    return next(c for c in _lists(node) if c.name == name)


def _net_name(node):
    net = next((c for c in _lists(node) if c.name == "net"), None)
    return None if net is None else net.values[-1]


def _longest_segment(root, net):
    segs = [s for s in _lists(root) if s.name == "segment" and _net_name(s) == net]

    def length(s):
        (x1, y1), (x2, y2) = _child(s, "start").values, _child(s, "end").values
        return math.hypot(x2 - x1, y2 - y1)

    return max(segs, key=length)


def _segment_at(root, start, end):
    return next(s for s in _lists(root) if s.name == "segment" and tuple(_child(s, "start").values) == start and tuple(_child(s, "end").values) == end)


def _remove_pad_net(root, ref, pad):
    p = next(c for c in _lists(_footprint(root, ref)) if c.name == "pad" and str(c.values[0]) == pad)
    p.children.remove(_child(p, "net"))


def _move_onto(root, ref, target, dx):
    tx, ty = _child(_footprint(root, target), "at").values[:2]
    at = _child(_footprint(root, ref), "at")
    wl.set_number(at, 0, tx + dx)
    wl.set_number(at, 1, ty)


def _copy_segment(root, seg, net, dy, name):
    new = copy.deepcopy(seg)
    for end in ("start", "end"):
        wl.set_number(_child(new, end), 1, _child(seg, end).values[1] + dy)
    net_node = _child(new, "net")
    wl.set_string(net_node, len(net_node.children) - 1, net)
    wl.set_string(_child(new, "uuid"), 0, str(uuid.uuid5(uuid.NAMESPACE_URL, f"boardproof-issue34-{name}")))
    root.children.insert(root.children.index(seg) + 1, new)


# --- table 1 mutations (on the refilled rung-1 board) ---


def t1_f3(root):
    zone = next(z for z in _lists(root) if z.name == "zone" and _net_name(z) == "GND")
    for xy in _walk(_child(zone, "polygon")):
        if xy.name == "xy":
            wl.set_number(xy, 0, xy.values[0] + 1)


def t1_f4(root):
    for n in _walk(root):
        if n.name == "net" and n.values and n.values[-1] == "/LED_A":
            wl.set_string(n, len(n.children) - 1, "DATA[0]")


def t1_f4b(root):
    t1_f4(root)
    root.children.remove(_longest_segment(root, "DATA[0]"))


T1 = {
    "T1-base": None,
    "T1-F3": t1_f3,
    "T1-F4": t1_f4,
    "T1-F4b": t1_f4b,
    "T1-B1": lambda r: r.children.remove(_longest_segment(r, "/LED_A")),
    "T1-B2": lambda r: _copy_segment(r, _longest_segment(r, "/LED_A"), "+3V3", 0.35, "T1-B2"),
    "T1-B3": lambda r: _copy_segment(r, _longest_segment(r, "/LED_A"), "+3V3", 0.0, "T1-B3"),
    "T1-B4": lambda r: _move_onto(r, "C2", "C3", 0.5),
    "T1-B5": lambda r: _remove_pad_net(r, "D2", "2"),
}


def _trace(a, b):
    return {"start": [a[0] - OX, a[1] - OY], "end": [b[0] - OX, b[1] - OY], "width_mm": 0.25, "layer": "F.Cu", "net": "VCC"}


# --- table 2 mutations (on verify_pass_base) ---
T2_WRITE = {
    "T2-B1": lambda r: r.children.remove(_segment_at(r, (157.27, 85.5), (157.27, 87.5))),
    "T2-B4": lambda r: _move_onto(r, "R1", "D1", 0.5),
    "T2-B5": lambda r: _remove_pad_net(r, "D1", "2"),
}
T2_TRACES = {
    "T2-B2": [_trace((149.5, 85.8), (157.27, 85.8))],
    "T2-B2a": [_trace((152, 85.8), (155, 85.8))],
    "T2-B3": [_trace((149.5, 85.5), (157.27, 85.5))],
    "T2-B3a": [_trace((153, 84.8), (153, 86.2))],
}
CASES = [*T1, "T1-F2", *T2_WRITE, *T2_TRACES]


def _write(fn, src: Path, dst: Path) -> None:
    root = wl.load(src)
    fn(root)
    wl.save(root, dst)


def build(case: str, out: Path) -> Path:
    pcb = out / f"{case}.kicad_pcb"
    if case.startswith("T1"):
        shutil.copyfile(T1_SRC, pcb)
        if case != "T1-F2":
            vb.kicad_refill_in_place(pcb, timeout=300, compare_only=True)  # the rung-1 board has no .kicad_pro (issue 480)
            if T1[case]:
                _write(T1[case], pcb, pcb)
        return pcb
    for ext in ("kicad_pcb", "kicad_pro", "kicad_prl"):
        shutil.copyfile(T2_SRC.with_suffix(f".{ext}"), out / f"{case}.{ext}")
    if case in T2_WRITE:
        _write(T2_WRITE[case], pcb, pcb)
    else:
        mcp = MCPServer("build")
        routing.build(mcp)
        tools = {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]
        tools["add_traces"](str(pcb), T2_TRACES[case])
    return pcb


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 2
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for case in sys.argv[2:] or CASES:
        print(case, build(case, out))
    return 0


if __name__ == "__main__":
    sys.exit(main())
