"""Place the stitching vias that ``find_cut_off_zone_areas`` proposes, then refill (propose/confirm; GitHub issue 296).

Part 2 of issue 294. Propose runs ``zone_islands.find_cut_off_zone_areas`` and lists every area with a proposed via
(one call covers the board; ``nets`` filters); it writes nothing. Confirm copies the project into a new revision and:

1. refills the unchanged copy with kicad-cli (the baseline) and records, from the refilled file and a kicad-cli DRC
   run, the fill area of every zone per layer, the error-level DRC findings and the unconnected items per net;
2. adds the vias through the write layer (low-level nodes; the net token in the board's own form: ``(net N)``
   with a net table, ``(net "name")`` without one), refills with kicad-cli, reloads and runs DRC again.

Self-check (any failure: ``ok: false``, ``write_not_verified``, nothing moved into place, the source untouched):
- vias exact: each new via is read back from its raw ``(at)``, ``(size)``, ``(drill)``, ``(layers)`` and ``(net)``
  tokens and must equal the plan; the board has exactly the planned number of vias more;
- no zone's fill area (per zone uuid and layer, shoelace over the stored ``filled_polygon`` rings) shrank;
- no new error-level DRC finding (matched by type, description and the items' descriptions and positions);
- no net has more unconnected items than before. KiCad's ratsnest line ends vary between runs (measured, issue 294),
  so items are compared by net name and count, never by item.

Test seams ``fill`` and ``drc`` are keywords of the Python functions only; the tool layer must not expose them.
"""

from __future__ import annotations

import time
import uuid
from collections import Counter
from pathlib import Path
from typing import Any

from kicad_tools.sexp import SExp

from boardproof import checkpoint, kicad_cli, raw_geometry, rule_files, write_layer, zone_islands
from boardproof.copper_path_check import node_layer, node_num, node_xy
from boardproof.dangling_copper import net_of_uuids
from boardproof.track_merge import pairs_per_net

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the board changed since the proposal was made: re-run propose_stitching_vias"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_OUT_SUFFIX = "_stitched"
_AREA_TOL_MM2 = 1e-6  # float noise of the shoelace sum only; any real shrink refuses

CHECK_SENTENCE = (
    "The confirm refills the unchanged copy with kicad-cli as the baseline, adds the vias, refills again, reloads and "
    "refuses (ok false, nothing written) unless: every new via reads back exactly as planned from "
    "its raw at, size, drill, layers and net tokens; no zone's fill area on any layer shrank; there is no new "
    "error-level DRC finding (matched by type, description, item descriptions and item positions); and no net has more unconnected "
    "items than before (counted per net name, because KiCad's ratsnest line ends vary between runs)."
)


def _vias(report: dict) -> list[dict]:
    return [r["proposed_via"] | {"area_layer": r["layer"], "area_mm2": r["area_mm2"]} for r in report["areas"] if r["proposed_via"]]


def propose_stitching_vias(
    pcb_path: str | Path,
    nets: list[str] | str | None = None,
    min_area_mm2: float = zone_islands.DEFAULT_MIN_AREA_MM2,
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: every via find_cut_off_zone_areas proposes for ``nets`` (None: every zone net). Writes nothing."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "stitching vias (they refill and save the zones)"):
        return {**refused, "revision_token": None}
    if not src.is_file():
        return {"status": "error", "reason": f"file not found: {pcb_path}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else resolved.parent.parent / f"{resolved.parent.name}{_OUT_SUFFIX}"
    problem = checkpoint.output_dir_problem(src, out_dir, what="the stitching")
    if problem:
        return {"status": "error", "reason": problem}
    found = zone_islands.find_cut_off_zone_areas(src, nets, min_area_mm2)
    if found["status"] == "error":
        return found
    vias = _vias(found)
    base = {"vias": vias, "areas_without_via": [r for r in found["areas"] if not r["proposed_via"]],
            "coverage": found["summary"], "not_checked": found["not_checked"]}
    if not vias:
        return {"status": "nothing_to_do", "revision_token": None, "reason": f"no cut-off area with a via point (find status {found['status']})", **base}
    try:
        token = _PENDING.issue(src, {"out_dir": str(out_dir), "vias": vias})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": "creates a new board revision; the original is untouched. Call confirm_stitching_vias to apply.", **base}


def _fill_areas(root: Any) -> dict[str, float]:
    """``"<zone uuid> <layer>" -> mm2`` of the stored fill of every zone (KiCad stores fractured rings, so the
    shoelace sum is the area)."""
    out: dict[str, float] = {}
    for node in root.children:
        if node.is_atom or node.name != "zone":
            continue
        zid = str(node.find("uuid").values[0])
        for poly in node.find_all("filled_polygon"):
            pts = [(float(p.values[0]), float(p.values[1])) for p in poly.find("pts").find_all("xy")]
            area = abs(sum(x1 * y2 - x2 * y1 for (x1, y1), (x2, y2) in zip(pts, pts[1:] + pts[:1], strict=True))) / 2
            key = f"{zid} {node_layer(poly)}"
            out[key] = out.get(key, 0.0) + area
    return out


def _errors(report: dict, name: str) -> Counter:
    """Error-level DRC findings as a multiset of (type, description, sorted item description and position)."""
    found: Counter = Counter()
    if not isinstance(report.get("violations"), list):
        raise checkpoint.NotVerified("CRITICAL: the violations list of the DRC report is unreadable; refused",
                                     [checkpoint.mismatch(name, "violations", "a list", type(report.get("violations")).__name__)])
    for v in report["violations"]:
        if not isinstance(v, dict) or v.get("severity") != "error":
            continue
        try:
            items = tuple(sorted((str(i["description"]), round(float(i["pos"]["x"]), 4), round(float(i["pos"]["y"]), 4)) for i in v["items"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise checkpoint.NotVerified("CRITICAL: a DRC finding is unreadable; refused",
                                         [checkpoint.mismatch(name, "DRC finding", "type, description, items with pos", repr(v))]) from exc
        found[(str(v.get("type")), str(v.get("description")), items)] += 1
    return found


def _measure(pcb: Path, drc: Any) -> dict:
    root = write_layer.load(pcb)
    report = (drc or kicad_cli.run_drc)(pcb)
    return {"areas": _fill_areas(root), "errors": _errors(report, pcb.name),
            "unconnected": pairs_per_net(report, net_of_uuids(root, raw_geometry.net_table(root)), pcb.name),
            "vias": sum(1 for n in root.children if not n.is_atom and n.name == "via")}


def _via_node(v: dict, net: SExp, uid: str) -> SExp:
    num = write_layer.number
    return SExp.list("via", SExp.list("at", num(v["x"]), num(v["y"])), SExp.list("size", num(v["size"])),
                     SExp.list("drill", num(v["drill"])), SExp.list("layers", *(write_layer.string(la) for la in v["layers"])),
                     net, SExp.list("uuid", write_layer.string(uid)))


def _write(src: Path, entry: dict, tmp: Path, fill: Any, drc: Any) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(f"{src.parent.name}{_OUT_SUFFIX}",), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    refill = fill or kicad_cli.refill_and_save
    refill(pcb)  # the baseline: KiCad's own refill of the unchanged copy
    before = _measure(pcb, drc)
    root = write_layer.load(pcb)
    table = raw_geometry.net_table(root)
    numbers = {name: num for num, name in table.items()}  # KiCad 9 and older: (net N); KiCad 10 has no table: (net "name")
    zone_nets = {raw_geometry.net_name(n, table) for n in root.children if not n.is_atom and n.name == "zone"}
    planned = []
    for v in entry["vias"]:
        if v["net"] not in zone_nets or (table and v["net"] not in numbers):
            raise checkpoint.Failed("error", f"net {v['net']} has no zone in the copy: nothing was written")
        uid = str(uuid.uuid4())
        net = SExp.list("net", write_layer.number(numbers[v["net"]]) if table else write_layer.string(v["net"]))
        root.append(_via_node(v, net, uid))
        planned.append(v | {"uuid": uid})
    write_layer.save(root, pcb)
    refill(pcb)
    return {"pcb": pcb, "before": before, "planned": planned, "drc": drc}


def _read_via(node: Any, table: dict[int, str]) -> dict:
    x, y = node_xy(node, "at")
    return {"x": x, "y": y, "size": node_num(node, "size"), "drill": node_num(node, "drill"),
            "layers": [str(v) for v in node.find("layers").values], "net": raw_geometry.net_name(node, table)}


def _verify(tmp: Path, state: dict) -> dict:
    pcb: Path = state["pcb"]
    name = pcb.name
    mm = checkpoint.mismatch
    try:
        fresh = write_layer.load(pcb)
        table = raw_geometry.net_table(fresh)
        by_uuid = {str(n.find("uuid").values[0]): n for n in fresh.children if not n.is_atom and n.name == "via" and n.find("uuid") is not None}
        wrong = []
        for v in state["planned"]:
            want = {k: v[k] for k in ("x", "y", "size", "drill", "layers", "net")}
            got = _read_via(by_uuid[v["uuid"]], table) if v["uuid"] in by_uuid else None
            if got != want:
                wrong.append(mm(name, f"via {v['uuid']}", want, got))
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"CRITICAL: the written board failed to re-read: {exc}", [mm(name, "board", "a board that parses", str(exc))]) from exc
    if wrong:
        raise checkpoint.NotVerified(f"CRITICAL: {len(wrong)} via(s) do not read back as planned", wrong)
    try:
        after = _measure(pcb, state["drc"])
    except checkpoint.NotVerified:
        raise
    except Exception as exc:  # noqa: BLE001
        raise checkpoint.NotVerified(f"the check could not run on the written copy: {exc}", [mm(name, "kicad-cli DRC", "a report", str(exc))]) from exc
    before = state["before"]
    if after["vias"] != before["vias"] + len(state["planned"]):
        raise checkpoint.NotVerified("CRITICAL: the via count is not the baseline plus the planned vias",
                                     [mm(name, "vias", before["vias"] + len(state["planned"]), after["vias"])])
    shrunk = [mm(name, f"fill area {k}", round(a, 4), round(after["areas"].get(k, 0.0), 4))
              for k, a in sorted(before["areas"].items()) if after["areas"].get(k, 0.0) < a - _AREA_TOL_MM2]
    if shrunk:
        raise checkpoint.NotVerified(f"CRITICAL: the fill area of {len(shrunk)} zone layer(s) shrank; refused", shrunk)
    new = after["errors"] - before["errors"]
    if new:
        raise checkpoint.NotVerified(f"CRITICAL: {sum(new.values())} new error-level DRC finding(s); refused",
                                     [mm(name, f"DRC {k[0]}", "absent before", f"{k[1]} {list(k[2])}") for k in new])
    rose = sorted(n for n in after["unconnected"] if len(after["unconnected"][n]) > len(before["unconnected"].get(n, [])))
    if rose:
        raise checkpoint.NotVerified(f"CRITICAL: unconnected items rose on {len(rose)} net(s); refused",
                                     [mm(name, f"unconnected on {n}", len(before["unconnected"].get(n, [])), len(after["unconnected"][n])) for n in rose])
    gained = {k: round(after["areas"].get(k, 0.0) - a, 4) for k, a in sorted(before["areas"].items()) if after["areas"].get(k, 0.0) > a + _AREA_TOL_MM2}
    return {"vias_added": [{k: v[k] for k in ("uuid", "x", "y", "net", "area_layer")} for v in state["planned"]],
            "fill_area_gained_mm2": gained,
            "unconnected_after": sum(len(v) for v in after["unconnected"].values())}


def confirm_stitching_vias(pcb_path: str | Path, revision_token: str, *, fill: Any = None, drc: Any = None) -> dict:
    """Apply a proposal onto a new revision, refill, reload and verify before it is moved into place."""
    src = Path(pcb_path)
    if refused := rule_files.refusal(src, "stitching vias (they refill and save the zones)"):
        return refused
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    problem = checkpoint.output_dir_problem(src, out_dir, what="the stitching")
    if problem:
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(out_dir, source_pcb=src, write=lambda tmp: _write(src, entry, tmp, fill, drc), verify=_verify,
                                      success="stitched", before_verified="stitching failed before a revision was verified", note=_KEPT)
    if built["status"] == "stitched":
        _PENDING.spend(revision_token)
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk after a kicad-cli refill: vias exact, no fill area shrank, no new DRC error, no net with more unconnected items"
        built["note"] = "This is not a routing or done claim: only verify_board produces one."
    return built
