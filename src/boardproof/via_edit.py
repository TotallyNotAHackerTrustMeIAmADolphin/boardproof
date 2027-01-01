"""Add, remove and move named vias (propose; ``track_edit.confirm_track_edit`` applies; issue 639).

One dry run on a list of edits, in the file's own page coordinates like the other track edits. A via is named by its
uuid, or by its exact point (1 nm) with its net. The whole list is refused on one bad edit. The plan has the shape of
``track_edit``'s, with ``add`` for new vias, so its write and its node by node self-check serve here too.

What a removal or a move cuts off is told in two ways: ``touches`` names the copper of the via's own net that meets it
(raw tokens), and ``cut_off`` compares KiCad's open links on a scratch copy without and one with the edit
(``net_groups``). An edit that opens a link is listed and not refused: new tracks usually follow. No DRC, no token.

Test seam ``drc`` is a keyword of the Python function only; the tool layer must not expose it.
"""

from __future__ import annotations

import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from boardproof import changed_copper, checkpoint, net_groups, pour_step, raw_geometry, spec_check, track_edit as te, via_contact, write_layer
from boardproof.dangling_copper import _drc
from boardproof.placement_anchor import is_locked

_SHAPE = {
    "action": spec_check.need(spec_check.one_of("add", "remove", "move")),
    "uuid": spec_check.may(spec_check.text), "at": spec_check.may(spec_check.point), "net": spec_check.may(spec_check.string),
    "to": spec_check.may(spec_check.point), "size_mm": spec_check.may(spec_check.positive),
    "drill_mm": spec_check.may(spec_check.positive), "layers": spec_check.may(spec_check.texts),
}
_NEEDS = {"add": {"at", "net", "size_mm", "drill_mm"}, "remove": set(), "move": {"to"}}
_TAKES = {"add": _NEEDS["add"] | {"layers"}, "remove": {"uuid", "at", "net"}, "move": {"uuid", "at", "net", "to"}}


_LIMIT_MM = 2147.0  # KiCad holds a length as 32-bit nanometres and cuts a larger one to 2147.483647 mm without a word


def _too_large(edit: Mapping) -> list[str]:
    found = []
    for key in ("at", "to", "size_mm", "drill_mm"):
        value = edit.get(key)
        numbers = value if spec_check.point(value) is None else [value] if spec_check.number(value) is None else []
        found += [f".{key} {n!r} is beyond the {_LIMIT_MM:g} mm KiCad can hold" for n in numbers if abs(n) > _LIMIT_MM]
    return found


def _span(names: list[str], stack: list[str]) -> list[str]:
    lo, hi = sorted((stack.index(names[0]), stack.index(names[-1])))
    return stack[lo:hi + 1]


def _spec_faults(edit: Mapping, stack: list[str], nets: set[str]) -> list[str]:
    action = edit.get("action")
    if not isinstance(action, str) or action not in _NEEDS:
        return []
    found = [f": {action} needs {k!r}" for k in sorted(_NEEDS[action] - edit.keys())]
    found += _too_large(edit)
    found += [f": {action} takes no {k!r}" for k in sorted((edit.keys() & _SHAPE.keys()) - _TAKES[action] - {"action"})]
    if action != "add":
        named = edit.keys() & {"uuid", "at", "net"}
        return found if named in ({"uuid"}, {"at", "net"}) else [*found, " must name its via by either uuid, or at with net"]
    net, layers, size, drill = (edit.get(k) for k in ("net", "layers", "size_mm", "drill_mm"))
    if isinstance(net, str) and net not in nets:
        found.append(f".net {net!r} is not on this board{spec_check.did_you_mean(net, nets)}")
    if layers is not None and spec_check.texts(layers) is None:
        found += [f".layers: {name!r} is no copper layer of this board; it has {stack}" for name in layers if name not in stack]
        if len(layers) != 2 or layers[0] == layers[1]:
            found.append(f".layers must be two different copper layers, the first and the last the via joins, got {list(layers)}")
    if spec_check.positive(size) is None and spec_check.positive(drill) is None:
        if te._r(drill) <= 0:
            found.append(f".drill_mm {drill!r} is below KiCad's resolution of 1 nm")
        if te._r(drill) >= te._r(size):
            found.append(f".drill_mm {drill!r} must be below size_mm {size!r}")
    return found


def _find(edit: Mapping, index: int, vias: list[Any], table: dict[int, str]) -> Any:
    if "uuid" in edit:
        hits, what = [v for v in vias if te.uuid(v) == edit["uuid"]], f"has the uuid {edit['uuid']!r}"
        missing = f"no via {what}"
    else:
        at = te._point(edit, "at")
        hits = [v for v in vias if te.xy(v, "at") == at and raw_geometry.net_name(v, table) == edit["net"]]
        missing = f"no via of net {edit['net']!r} at {list(at)}"
    if not hits:
        raise te._Refused(f"edits[{index}]: {missing}")
    if len(hits) > 1:
        raise te._Refused(f"edits[{index}]: {len(hits)} vias of net {edit['net']!r} at {edit['at']}; name one by its uuid: {[te.uuid(v) for v in hits]}")
    return hits[0]


def _layers_of(via: Any, stack: list[str]) -> list[str]:
    node = raw_geometry.child(via, "layers")
    names = [str(v) for v in node.values] if node is not None and node.values else [stack[0], stack[-1]]
    if names[0] not in stack or names[-1] not in stack:
        raise raw_geometry.RawGeometryError(f"via {te.uuid(via)} names layers {names} that the board lacks")
    return _span(names, stack)


def _plan(root: Any, edits: list[dict]) -> dict:
    stack = raw_geometry.copper_stack(root)
    if len(stack) < 2:
        raise raw_geometry.RawGeometryError("the board has no table of at least two copper layers")
    nets = pour_step._net_names(root)
    if (reason := spec_check.problems(edits, _SHAPE, "edits", extra=lambda e: _spec_faults(e, stack, nets))) is not None:
        raise te._Refused(reason)
    nodes, table = te._copper(root)
    vias, members = [n for n in nodes if n.name == "via"], te._members(root)
    add: list[dict] = []
    removed: list[dict] = []
    moved: list[dict] = []
    named: dict[str, int] = {}
    where = {te.uuid(v): (te.xy(v, "at"), _layers_of(v, stack)) for v in vias}  # every via as it lies after the edits
    changed: list[tuple[int, str]] = []
    for index, edit in enumerate(edits):
        if edit["action"] == "add":
            names = list(edit.get("layers") or (stack[0], stack[-1]))
            span = _span(names, stack)
            outer = (span[0] == stack[0]) + (span[-1] == stack[-1])
            new = {"uuid": str(uuid.uuid4()), "at": list(te._point(edit, "at")), "net": edit["net"], "size_mm": te._r(edit["size_mm"]),
                   "drill_mm": te._r(edit["drill_mm"]), "layers": [span[0], span[-1]], "type": ("buried", "blind", "through")[outer]}
            add.append(new)
            where[new["uuid"]] = (tuple(new["at"]), span)
            changed.append((index, new["uuid"]))
            continue
        via = _find(edit, index, vias, table)
        uid = te.uuid(via)
        if uid in named:
            raise te._Refused(f"edits[{index}]: via {uid} is named twice (also in edits[{named[uid]}])")
        named[uid] = index
        if is_locked(via):
            raise te._Refused(f"edits[{index}]: via {uid} is locked")
        at, span = where[uid]
        row = {"uuid": uid, "net": raw_geometry.net_name(via, table), "at": list(at), "layers": [span[0], span[-1]]}
        if edit["action"] == "remove":
            if uid in members:
                raise te._Refused(f"edits[{index}]: via {uid} is a group member")
            removed.append(row)
            del where[uid]
        elif (to := te._point(edit, "to")) != at:
            moved.append(row | {"to": list(to)})
            where[uid] = (to, span)
            changed.append((index, uid))
    for index, uid in changed:
        point, span = where[uid]
        for other, (at, others) in where.items():
            if other != uid and at == point and len(set(span) & set(others)) > 1:  # vias stacked end to end share one layer
                raise te._Refused(f"edits[{index}]: two vias would share the point {list(point)} (the other is {other})")
    _add_touches(root, vias, removed + moved)
    return {"remove": [r["uuid"] for r in removed], "moves": [[m["uuid"], "at", m["to"]] for m in moved], "add": add,
            "added": add, "removed": removed, "moved": moved}


def _add_touches(root: Any, vias: list[Any], rows: list[dict]) -> None:
    """``touches``: the copper of the via's own net that meets it before the edit; None where the copper cannot be read."""
    if not rows:
        return
    try:
        items = list(changed_copper._read_items(root, [])[0].values())
    except Exception as exc:  # noqa: BLE001 - cut_off is KiCad's own answer and does not need this list
        for row in rows:
            row |= {"touches": None, "touches_reason": f"the board's copper could not be read: {exc}"}
        return
    nodes = {te.uuid(v): v for v in vias}
    for row in rows:
        via = next(i for i in items if i.node is nodes[row["uuid"]])
        row["touches"] = [via_contact.row(i, layer) for i, layer in via_contact.touching(items, via) if i.net == row["net"]]


def _cut_off(src: Path, plan: dict, drc: Any) -> list[dict]:
    """The open links KiCad's DRC has with the edit and not without it."""
    with tempfile.TemporaryDirectory(prefix="via_edit_") as tmp:
        base = checkpoint.copy_project(src, Path(tmp) / "before", skip_suffixes=(".kicad_net",), max_bytes=te._MAX_COPY_BYTES)
        root = write_layer.load(base)
        refill = any(n.name == "zone" for n in root.children if not n.is_atom)
        before = net_groups.open_links(_drc(drc, base, refill), base, root, refill)
        after = te._write(src, plan, Path(tmp) / "after")["pcb"]
        return net_groups.opened(before, net_groups.open_links(_drc(drc, after, refill), after, write_layer.load(after), refill))


@checkpoint.reads_before_issue
def propose_via_edits(pcb_path: str | Path, edits: list[dict], output_dir: str | Path | None = None, *, drc: Any = None,
                      locked: bool = False) -> dict:
    """Dry run: each edit ``{action, ...}`` adds, removes or moves one via. Writes nothing."""
    src = Path(pcb_path)
    if not src.is_file():
        return {"status": "incomplete", "reason": f"file not found: {pcb_path}"}
    return {**_propose(src, edits, output_dir, drc, locked), **te.frame(src)}


def _propose(src: Path, edits: Any, output_dir: str | Path | None, drc: Any, locked: bool) -> dict:
    if not isinstance(locked, bool):
        return {"status": "refused", "revision_token": None, "reason": f"locked must be true or false, got {locked!r}"}
    resolved = src.resolve()
    out_dir = Path(output_dir) if output_dir else checkpoint.default_output_dir(resolved, "_track_edit")
    problem = checkpoint.output_dir_problem(src, out_dir, what="the track edit")
    if problem:
        return {"status": "error", "reason": problem}
    try:
        plan = _plan(write_layer.load(src), edits)
        if locked:
            if not plan["add"]:
                raise te._Refused("locked applies to added vias and no edit adds one (lock_copper locks vias that are there)")
            for new in plan["add"]:
                new["locked"] = True
    except te._Refused as exc:
        return {"status": "refused", "revision_token": None, "reason": f"{exc}; nothing was written"}
    except raw_geometry.RawGeometryError as exc:
        return {"status": "blocked", "revision_token": None, "reason": f"the board cannot be read safely: {exc}"}
    shown = {k: plan.pop(k) for k in ("added", "removed", "moved")}
    if not (plan["remove"] or plan["moves"] or plan["add"]):
        return {"status": "nothing_to_do", "revision_token": None, "reason": "every via is already at its target", **shown}
    try:
        shown["cut_off"] = _cut_off(src, plan, drc)
    except Exception as exc:  # noqa: BLE001 - a check that cannot run proves nothing
        return {"status": "incomplete", "revision_token": None, "reason": f"what the edit cuts off could not be checked: {exc}", **shown}
    shown["collinear_joints"] = te.joints_left(src, plan)
    try:
        token = te._PENDING.issue(src, {"out_dir": str(out_dir), "plan": plan, "joints": shown["collinear_joints"]})
    except checkpoint.Refused as exc:
        return {"status": "incomplete", "reason": str(exc)}
    opens = sorted({c["net"] for c in shown["cut_off"]})
    warning = f"This edit opens a link, or may open one, on net(s) {', '.join(opens)} (see cut_off): new copper has to join them again. " if opens else ""
    return {"status": "proposed", "revision_token": token, "output_pcb": str(out_dir / src.name),
            "note": f"{warning}Creates a new board revision; the original is untouched. Call confirm_track_edit to apply.", **shown}
