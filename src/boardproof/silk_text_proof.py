"""KiCad's own DRC as the judge of a silk text move (issue 520; used by ``reference_text_placement``).

``read`` turns a DRC report into findings that can be compared between two runs of one board: a finding is
its type, its severity and its items, each item named by the uuid the board file stores, or by description
and position when the file stores none (KiCad then makes up a new uuid on every load). The position of an item with
a stored uuid is left out, because a moved text has a new one.

KiCad stops at 199 findings per type without saying so (``drc_limits.truncated_codes``). ``of_texts``
still counts the silk findings of a given set of texts exactly: on a scratch copy it removes the silk graphics and
hides the other texts that lie further from the given texts than any silk clearance of the project (``reach_mm``), which cannot pair with them, and halves
the set while the report is still at the cap. A single text still at the cap raises ``Capped``.
"""

from __future__ import annotations

import json
import re
import tempfile
import uuid
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from boardproof import checkpoint, dru, kicad_cli, raw_geometry, write_layer
from boardproof import verify_board as gate
from boardproof.drc_compare import judged_run, refuse_cut_lists
from boardproof.drc_limits import truncated_codes

SILK_CODES = ("silk_overlap", "silk_over_copper", "silk_edge_clearance")
_REACH_MM = 2.0  # the least distance kept around a text; reach_mm widens it to the project's silk clearances


# the forms kicad-cli 10.0.9 was measured to read as a uuid; it makes up a new one for any other text
_HEX = "[0-9a-fA-F]"
_DASHED = f"{_HEX}{{8}}(?:-{_HEX}{{4}}){{3}}-{_HEX}{{12}}"
_READ = re.compile(rf"{_DASHED}|{_HEX}{{32}}|\{{(?:{_DASHED}|{_HEX}{{32}})\}}|{_HEX}{{1,8}}")


class Capped(Exception):
    """KiCad's report is at its cap and the findings of the texts cannot be listed in full."""


@dataclass(frozen=True)
class Findings:
    counts: Counter  # (type, severity, (item, ...)) -> number of findings
    capped: tuple[str, ...]  # types whose list KiCad cut off
    ignored: tuple[str, ...]  # silk types the project's severities switch off
    errors: dict | None = None  # every finding that is no warning, for ``drc_compare.new_findings``; only ``run`` fills it

    def per_code(self) -> dict[str, int]:
        totals = Counter({code: 0 for code in SILK_CODES})
        for (code, _, _), n in self.counts.items():
            if code in SILK_CODES:
                totals[code] += n
        return dict(totals)


def reach_mm(pcb: Path) -> float:
    """How far a silk finding can reach on this project: 1 mm more than the board setup's ``min_silk_clearance`` and every
    ``silk_clearance`` rule of the ``.kicad_dru``, whatever its condition. Raises ``Capped`` when one cannot be read."""
    limits = [_REACH_MM - 1.0]
    try:
        project, rules = pcb.with_suffix(".kicad_pro"), pcb.with_suffix(".kicad_dru")
        if project.is_file():
            design = json.loads(project.read_text(encoding="utf-8")).get("board", {}).get("design_settings", {})
            limits.append(float(design.get("rules", {}).get("min_silk_clearance") or 0.0))
        found, _version, problems = dru.parse(rules.read_bytes().decode("utf-8")) if rules.is_file() else ([], None, [])
        if hidden := [p for p in problems if isinstance(p, dru.Obscured)]:
            raise ValueError("; ".join(hidden))
        for rule in found:
            for limit in (c for c in rule.constraints if c.kind == "silk_clearance"):
                values = [v for v in (limit.min_mm, limit.opt_mm, limit.max_mm) if v is not None]
                if not values or limit.unread:
                    raise ValueError(f"rule {rule.name!r} states no length")
                limits += values
    except Exception as exc:  # noqa: BLE001 - an unknown limit means the list cannot be completed
        raise Capped(f"KiCad's DRC report is cut off at its cap, and the project's silk_clearance limits could not be read: {exc}") from exc
    return max(limits) + 1.0


def _id_tokens(node: Any) -> list[Any]:
    return [c for c in node.children if not c.is_atom and c.name in ("uuid", "tstamp")]


def _as_kicad_reads(node: Any) -> str:
    """The uuid KiCad gives ``node`` on load: its last ``(uuid ...)`` or older ``(tstamp ...)``, in lowercase with dashes; up to
    eight hex digits are the end of an otherwise zero one. "" when there is none or it is in no form of ``_READ``."""
    tokens = _id_tokens(node)
    text = tokens[-1].children[0].to_string().strip('"') if tokens and tokens[-1].values else ""  # as written: 5E102030 is no number
    return str(uuid.UUID(text.rjust(32, "0") if len(text) <= 8 else text)) if _READ.fullmatch(text) else ""


def stores_uuid(node: Any) -> bool:
    """Whether any ``(uuid ...)`` of ``node`` holds text, readable or not."""
    return any(t.name == "uuid" and t.values and str(t.values[0]) for t in _id_tokens(node))


def matchable(node: Any) -> bool:
    """Whether KiCad's report names the text ``node`` by the uuid the file stores: it has one id token
    only, and that is, character for character, the uuid KiCad reads (``_as_kicad_reads``)."""
    return len(_id_tokens(node)) == 1 and raw_geometry.direct_uuid(node) == _as_kicad_reads(node) != ""


def give_uuids(nodes: Iterable[Any]) -> set[str]:
    """Give each of ``nodes`` (texts that are not ``matchable``) a single uuid in the form KiCad reports, on a scratch copy only, so
    KiCad's findings name it; returns them. It is the one KiCad reads from the file, or a new one when there is none."""
    given = set()
    for node in nodes:
        uid = _as_kicad_reads(node) or str(uuid.uuid4())
        for old in _id_tokens(node):
            node.remove(old)
        node.append(write_layer.parse_string(f'(uuid "{uid}")'))
        given.add(uid)
    return given


def stored_uuids(root: Any) -> set[str]:
    """Every uuid the board file stores, a shared one too: ``repeated_uuids`` names those, and their texts are never moved."""
    return {str(n.values[0]) for n in root.iter_all() if not n.is_atom and n.name == "uuid" and n.values}


def _item(item: dict, stored: set[str]) -> str:
    uid = str(item.get("uuid", ""))
    if uid in stored:
        return uid
    pos = item.get("pos") or {}
    return f"{item.get('description', '')} @ {pos.get('x')}, {pos.get('y')}"


def read(report: dict, stored: set[str]) -> Findings:
    counts: Counter = Counter()
    for section in ("violations", "unconnected_items"):
        for v in report[section]:  # a report without the section is not a report: KeyError, never "no findings"
            counts[(str(v["type"]), str(v.get("severity", "")), tuple(sorted(_item(i, stored) for i in v["items"])))] += 1
    ignored = {str(c.get("key")) for c in report.get("ignored_checks", [])}
    return Findings(counts, tuple(sorted(truncated_codes(report))), tuple(c for c in SILK_CODES if c in ignored))


def run(pcb: Path, stored: set[str]) -> Findings:
    """One DRC run. A cut list of the unconnected items or of an error-level kind refuses (``checkpoint.Failed``); a cut silk list does
    not, because ``of_texts`` completes it for the texts in question."""
    report = kicad_cli.run_drc(pcb)
    findings = read(report, stored)
    refuse_cut_lists(report, pcb, kinds=("unconnected_items",))
    cut_silk = set(findings.capped) & set(SILK_CODES)
    return replace(findings, errors=judged_run(report, pcb, write_layer.load(pcb), by_uuid=True, exempt=cut_silk))


def naming(findings: Findings, texts: Iterable[str], *, excluded: bool = True) -> Counter:
    """The silk findings that name one of ``texts``; ``excluded=False`` leaves out those the user excluded."""
    wanted = set(texts)
    return Counter({k: n for k, n in findings.counts.items()
                    if k[0] in SILK_CODES and wanted & set(k[2]) and (excluded or k[1] != "exclusion")})


def of_texts(pcb: Path, texts: list[str], findings: Findings, silk_items: Callable[[Any], list[dict]]) -> Counter:
    """Every silk finding of ``texts`` on ``pcb``, complete although ``findings`` (its full run) may be at the cap.
    ``silk_items(root)`` lists the board's measured silk (``owner``, ``node``, ``uuid``, ``geom``, ``text``, ``index``: -1 for a board-level item)."""
    if not set(findings.capped) & set(SILK_CODES) or not texts:
        return naming(findings, texts)
    local = _run_near(pcb, texts, silk_items)
    if not set(local.capped) & set(SILK_CODES):
        return naming(local, texts)
    if len(texts) == 1:
        raise Capped(f"KiCad's DRC report is cut off at its cap for {', '.join(local.capped)} around one text ({texts[0]})")
    half = len(texts) // 2
    return of_texts(pcb, texts[:half], local, silk_items) | of_texts(pcb, texts[half:], local, silk_items)


def _run_near(pcb: Path, texts: list[str], silk_items: Callable[[Any], list[dict]]) -> Findings:
    from shapely import STRtree

    root = write_layer.load(pcb)
    items, wanted, reach = silk_items(root), set(texts), reach_mm(pcb)
    tree = STRtree([i["geom"] for i in items if i["uuid"] in wanted])
    for item in items:
        if item["uuid"] in wanted or len(tree.query(item["geom"], predicate="dwithin", distance=reach)):
            continue
        if item["text"] and item["index"] >= 0:  # a footprint keeps its fields; KiCad knows no hidden board text
            item["node"].append(write_layer.parse_string("(hide yes)"))
        else:
            item["owner"].remove(item["node"])
    with tempfile.TemporaryDirectory() as tmp:
        scratch = checkpoint.copy_project(pcb, Path(tmp) / "project", max_bytes=gate._MAX_COPY_BYTES)  # with its rules and severities
        write_layer.save(root, scratch)
        return run(scratch, stored_uuids(root))


def repeated_uuids(root: Any) -> set[str]:
    """Uuids, as KiCad reads them, that more than one footprint text carries: a finding naming one names no single text."""
    seen = Counter(_as_kicad_reads(t) for f in root.children if not f.is_atom and f.name == "footprint"
                   for t in f.children if not t.is_atom and t.name in ("property", "fp_text", "fp_text_box"))
    return {u for u, n in seen.items() if n > 1 and u}
