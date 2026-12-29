"""Trim footprint silk at pads in the project's own footprint library (propose/confirm; issue 417).

Research 413: a silk trim on the board is a graphics difference against the library, and the next library
update would restore it, so the trim is made in the adopted library (library_dir/library_name.pretty beside
the board), like ``courtyard_rewrite``. Placed copies on the board are never touched; the existing
``propose_library_footprint_update`` brings the trimmed silk onto the board.

Each straight silk line (``fp_line`` on F.SilkS or B.SilkS) loses the part that comes closer than ``gap_mm``
(edge to edge, its stroke included) to a pad on the same side; what is left stays as one or more lines with the
same stroke and layer. The pads are measured by ``footprint_silk``'s exact pad shapes from the raw tokens. Other
silk shapes (arcs, circles, rectangles, polygons, curves, text) are never cut: one that is too close is listed
under ``not_trimmed``. A footprint is refused when it is not in the library, has no line to trim, or has a pad
or line that cannot be measured. The confirm builds a new project revision (``checkpoint.build_revision``),
reloads every written footprint and demands that its silk lines are exactly the planned ones, that no planned
line comes closer than the gap to a pad, and that every other node and the board are unchanged; a mismatch is
``write_not_verified`` and the source project is untouched.

Test seam ``_clock`` only; the tool layer exposes no seam.
"""

from __future__ import annotations

import hashlib
import math
import time
import uuid
from pathlib import Path
from typing import Any

from boardproof import checkpoint, footprint_courtyard, footprint_silk, write_layer
from boardproof.courtyard_rewrite import _names_problem

_clock = time.time  # replaced in tests
_PENDING = checkpoint.Pending(clock=lambda: _clock())
_DRIFT = "the project changed since the proposal was made: re-run propose_silk_trim"
_KEPT = "nothing was written and the revision_token is still valid"
_MAX_COPY_BYTES = 512 * 1024 * 1024
_MARGIN = 0.001  # aimed past the gap so the 0.0001 mm rounding of the cut points never undercuts it
_MIN_PIECE = 0.01  # shorter leftovers are dropped
_EPS = 1e-6

TRIM_SENTENCE = (
    "Only straight silk lines (fp_line on F.SilkS or B.SilkS) in the project's library footprint are cut: the part "
    "closer than gap_mm to a pad on the same side (edge to edge, stroke included) is removed and the rest stays as "
    "lines with the same stroke and layer; leftovers under 0.01 mm are dropped. A custom pad is measured as the box of "
    "its primitives and a chamfered pad as if its corners were not cut, so silk near them may be cut more than needed, "
    "never less; a non-plated hole (np_thru_hole pad) is trimmed around only where its pad is larger than its drill. Arcs, circles, rectangles, polygons, "
    "curves and text are never cut; one that is too close is listed under not_trimmed. Placed copies on the board are "
    "not changed: propose_library_footprint_update brings the trimmed silk onto the board. A footprint that is not in "
    "the library, has nothing to trim or cannot be measured is refused and listed with the reason. The confirm "
    "reloads the written footprints and checks that their silk lines are exactly the planned ones, that they keep "
    "the gap to every pad and that nothing else changed."
)


def _xy(node: Any, name: str) -> tuple[float, float]:
    return footprint_silk._xy(node, name)


def _cuts(pad: footprint_silk._Pad, p: tuple, q: tuple, reach: float) -> tuple[float, float] | None:
    """The interval of t in [0, 1] where the segment p + t (q - p) comes closer than ``reach`` to the pad: the
    distance to a convex pad is convex along a line, so it is one interval around the minimum."""
    def f(t: float) -> float:
        return pad.distance((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t)) - reach

    lo, hi = 0.0, 1.0
    for _ in range(80):
        m1, m2 = lo + (hi - lo) / 3, hi - (hi - lo) / 3
        if f(m1) <= f(m2):
            hi = m2
        else:
            lo = m1
    tm = (lo + hi) / 2
    if f(tm) >= 0:
        return None

    def edge(safe: float, bad: float) -> float:
        if f(safe) < 0:
            return safe
        for _ in range(60):
            mid = (safe + bad) / 2
            if f(mid) >= 0:
                safe = mid
            else:
                bad = mid
        return safe

    return edge(0.0, tm), edge(1.0, tm)


def _pieces(p: tuple, q: tuple, cuts: list[tuple[float, float]]) -> list[list[float]]:
    length = math.hypot(q[0] - p[0], q[1] - p[1])
    kept, t = [], 0.0
    for a, b in sorted(cuts) + [(1.0, 1.0)]:
        if a > t and (a - t) * length >= _MIN_PIECE:
            kept.append((t, a))
        t = max(t, b)
    def at(s: float) -> list[float]:
        return [round(p[0] + (q[0] - p[0]) * s, 4), round(p[1] + (q[1] - p[1]) * s, 4)]

    return [at(a) + at(b) for a, b in kept]


def _plan_footprint(root: Any, gap: float) -> dict:
    """Read-only: the lines to cut (index among the root's children, original, pieces) and the other silk too close."""
    check = footprint_silk.check(root, gap, None, None)
    if check["unmeasured"]:
        raise footprint_silk.SilkError("; ".join(u["reason"] for u in check["unmeasured"]))
    fp_at = next((c for c in root.children if not c.is_atom and c.name == "at"), None)
    fp_angle = float(fp_at.values[2]) if fp_at is not None and len(fp_at.values) > 2 else 0.0
    pads = [p for p in (footprint_silk._Pad(n, fp_angle) for n in root.find_all("pad")) if p.carries_copper]
    lines = []
    for index, node in enumerate(root.children):
        if node.is_atom or node.name != "fp_line" or footprint_silk._layer(node) not in footprint_silk.SILK_LAYERS:
            continue
        p, q = _xy(node, "start"), _xy(node, "end")
        reach = gap + footprint_silk._width(node) / 2 + _MARGIN
        cuts = [c for pad in pads if pad.on_side(footprint_silk._layer(node)) and (c := _cuts(pad, p, q, reach))]
        if cuts:
            lines.append({"index": index, "line": [*p, *q], "pieces": _pieces(p, q, cuts)})
    not_trimmed = sorted({f["item"] + " at " + str(f.get("at")) for f in check["findings"] if f["item"] != "fp_line"})
    return {"lines": lines, "not_trimmed": not_trimmed}


def _base(pcb: Path, library_name: str, library_dir: str) -> Path:
    return pcb.parent / Path(*library_dir.replace("\\", "/").split("/")) / f"{library_name}.pretty"


def _plan(pcb: Path, names: list[str], library_name: str, library_dir: str, gap: float) -> dict:
    base = _base(pcb, library_name, library_dir)
    trim: list[dict] = []
    refused: list[dict] = []
    for name in dict.fromkeys(names):
        file = base / f"{name}.kicad_mod"
        if not file.is_file():
            refused.append({"footprint": name, "reason": f"{file.name} is not in {base.name}"})
            continue
        try:
            planned = _plan_footprint(write_layer.load(file), gap)
        except Exception as exc:  # noqa: BLE001 - unmeasurable is refused, never counted clean
            refused.append({"footprint": name, "reason": f"the footprint cannot be measured: {exc}"})
            continue
        if not planned["lines"]:
            refused.append({"footprint": name, "reason": "no silk line comes closer than the gap to a pad: nothing to trim",
                            "not_trimmed": planned["not_trimmed"]})  # fmt: skip
            continue
        trim.append({"footprint": name, **planned})
    return {"trim": trim, "refused": refused}


def _digest(plan: dict, gap: float) -> str:
    return hashlib.sha256(repr((gap, [(e["footprint"], e["lines"]) for e in plan["trim"]])).encode()).hexdigest()


@checkpoint.reads_before_issue
def propose_silk_trim(
    pcb_path: str | Path,
    footprints: list[str],
    gap_mm: float = 0.2,
    library_name: str = "project_parts",
    library_dir: str = "lib",
    output_dir: str | Path | None = None,
) -> dict:
    """Dry run: per footprint the silk lines to cut and the pieces that stay. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    if isinstance(gap_mm, bool) or not isinstance(gap_mm, (int, float)) or not math.isfinite(gap_mm) or not 0 < gap_mm <= 5:
        return {"status": "error", "reason": "gap_mm must be a number above 0 and at most 5"}
    if (problem := footprint_courtyard._library_problem(library_name, library_dir) or _names_problem(footprints)) is not None:
        return {"status": "error", "reason": problem}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_silk_trimmed")
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the silk trim"):
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(src, footprints, library_name, library_dir, float(gap_mm))
    except Exception as exc:  # noqa: BLE001
        return {"status": "incomplete", "reason": f"could not plan the trim: {exc}"}
    shown = {"trim": [{k: v for k, v in e.items()} | {"lines": [{k: v for k, v in ln.items() if k != "index"} for ln in e["lines"]]} for e in plan["trim"]],
             "refused": plan["refused"]}  # fmt: skip
    if not plan["trim"]:
        return {"status": "nothing_to_do", "revision_token": None, "reason": "no listed footprint has silk to trim", **shown}
    entry = {"out_dir": str(out_dir), "names": list(footprints), "lib": library_name, "dir": library_dir, "gap": float(gap_mm),
             "digest": _digest(plan, float(gap_mm))}  # fmt: skip
    try:
        token = _PENDING.issue(src, entry)
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    return {
        "status": "proposed",
        "revision_token": token,
        "output_pcb": str(out_dir / src.name),
        "note": "creates a new project revision; the original is untouched. Call confirm_silk_trim to apply.",
        **shown,
    }


def _apply(root: Any, lines: list[dict]) -> None:
    """Replace each planned line by its pieces (copies of the line with new start, end and uuid)."""
    for item in sorted(lines, key=lambda ln: -ln["index"]):
        node = root.children[item["index"]]
        text = write_layer.serialise(node, compact=True)
        copies = []
        for piece in item["pieces"]:
            copy = write_layer.parse_string(text)
            for name, (x, y) in (("start", piece[:2]), ("end", piece[2:])):
                write_layer.set_number(copy.find(name), 0, x)
                write_layer.set_number(copy.find(name), 1, y)
            if copy.find("uuid") is not None:
                write_layer.set_string(copy.find("uuid"), 0, str(uuid.uuid4()))
            copies.append(copy)
        root.children[item["index"] : item["index"] + 1] = copies


def _others(root: Any) -> list[str]:
    """Compact text of every node but the silk lines."""
    return [
        write_layer.serialise(n, compact=True)
        for n in root.children
        if n.is_atom or n.name != "fp_line" or footprint_silk._layer(n) not in footprint_silk.SILK_LAYERS
    ]


def _silk_lines(root: Any) -> list[list[float]]:
    return sorted(
        [round(v, 4) for v in (*_xy(n, "start"), *_xy(n, "end"))]
        for n in root.children
        if not n.is_atom and n.name == "fp_line" and footprint_silk._layer(n) in footprint_silk.SILK_LAYERS
    )


def _write(src: Path, entry: dict, tmp: Path) -> dict:
    pcb = checkpoint.copy_project(src, tmp, outputs=(Path(entry["out_dir"]).name,), skip_suffixes=(".kicad_net",), max_bytes=_MAX_COPY_BYTES)
    plan = _plan(pcb, entry["names"], entry["lib"], entry["dir"], entry["gap"])  # against the copy: one consistent snapshot
    if _digest(plan, entry["gap"]) != entry["digest"]:
        raise checkpoint.Failed("error", _DRIFT, note="nothing was written; the proposal is stale and its revision_token is spent", stale=True)
    base = _base(pcb, entry["lib"], entry["dir"])
    done = []
    for item in plan["trim"]:
        file = base / f"{item['footprint']}.kicad_mod"
        root = write_layer.load(file)
        others = _others(root)
        cut = {ln["index"] for ln in item["lines"]}
        want = sorted(
            [p for ln in item["lines"] for p in ln["pieces"]]
            + [[round(v, 4) for v in (*_xy(n, "start"), *_xy(n, "end"))] for i, n in enumerate(root.children)
               if i not in cut and not n.is_atom and n.name == "fp_line" and footprint_silk._layer(n) in footprint_silk.SILK_LAYERS]
        )  # fmt: skip
        _apply(root, item["lines"])
        write_layer.save(root, file)
        done.append({"footprint": item["footprint"], "others": others, "want": want})
    return {"pcb": pcb, "board": pcb.read_bytes(), "src_board": src.read_bytes(), "base": base, "done": done, "gap": entry["gap"]}


def _verify(tmp: Path, state: dict) -> dict:
    bad: list[dict] = []
    pcb: Path = state["pcb"]
    if pcb.read_bytes() != state["src_board"]:
        bad.append(checkpoint.mismatch(pcb.name, "board", "unchanged", "changed"))
    for d in state["done"]:
        file = state["base"] / f"{d['footprint']}.kicad_mod"
        try:
            root = write_layer.load(file)
            lines = _silk_lines(root)
            check = footprint_silk.check(root, state["gap"], None, None)
        except Exception as exc:  # noqa: BLE001
            bad.append(checkpoint.mismatch(file.name, "footprint", "a footprint that parses and measures", str(exc)))
            continue
        if lines != d["want"]:
            bad.append(checkpoint.mismatch(file.name, "silk lines", d["want"], lines))
        close = [f for f in check["findings"] if f["item"] == "fp_line" and f["check"] == "silk_to_pad"]
        if close:
            bad.append(checkpoint.mismatch(file.name, "silk line gap to pads", f">= {state['gap']}", close[0]["gap_mm"]))
        if _others(root) != d["others"]:
            bad.append(checkpoint.mismatch(file.name, "nodes other than the silk lines", "unchanged", "changed"))
    if bad:
        raise checkpoint.NotVerified(
            f"CRITICAL: {len(bad)} difference(s) between the intended trim and the saved files (first: {bad[0]['item']}); nothing is written", bad
        )
    return {"footprints_trimmed": [d["footprint"] for d in state["done"]]}


def confirm_silk_trim(pcb_path: str | Path, revision_token: str) -> dict:
    """Apply a proposal onto a new project revision, reload it and verify before it is moved into place."""
    src = Path(pcb_path)
    entry, refused = _PENDING.claim(revision_token, src, drift_reason=_DRIFT)
    if refused:
        return refused
    out_dir = Path(entry["out_dir"])
    if problem := checkpoint.output_dir_problem(src, out_dir, what="the silk trim"):
        return {"status": "error", "reason": problem}
    built = checkpoint.build_revision(
        out_dir,
        source_pcb=src,
        write=lambda tmp: _write(src, entry, tmp),
        verify=_verify,
        success="trimmed",
        before_verified="silk trim failed before a revision was verified",
        note=_KEPT,
    )
    if built.get("stale") or built["status"] == "trimmed":
        _PENDING.spend(revision_token)
    if built["status"] == "trimmed":
        built["output_pcb"] = str(out_dir / src.name)
        built["verified"] = "reloaded from disk: only the planned silk lines changed and they keep the gap to every pad"
        built["note"] = "Placed copies are unchanged; this is not a routing or done claim: only verify_board produces one."
    return built
