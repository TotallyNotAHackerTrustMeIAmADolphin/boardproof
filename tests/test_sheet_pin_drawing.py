"""Issue 456: the sheet pins ``create_sheets`` and ``add_sheet_symbols`` write are drawn like KiCad's own, on all four sides.

KiCad draws a sheet pin's text with the justification stored in the file and does not correct a wrong one, neither in the
picture nor in ``kicad-cli sch upgrade --force`` (measured, kicad-cli 10.0.9), so only the picture shows a wrong side.
Read from ``kicad-cli sch export svg``: where the text is anchored relative to the pin, its angle, and the anchored end.
``DRAWN`` is what KiCad draws for its own pins, and ``test_the_reference_is_what_kicad_draws`` measures it again: left, right
and bottom from a demo KiCad saved itself. No demo of KiCad 10 has a pin on the top edge, so all four sides also come from a
sheet in KiCad's legacy format, which stores only the side: there KiCad picks angle and justification itself.
The picture is KiCad's plot, not its editor window.
"""

from __future__ import annotations

import math
import re
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from boardproof import kicad_cli, sheet_authoring, sheet_editing, write_layer
from boardproof.toolsets import project as project_toolset

SIDES = {180: "left", 0: "right", 90: "top", 270: "bottom"}  # by the pin's stored angle
# side: (x and y of the text's anchor on its baseline minus the pin's, angle of the text, end of the text that is anchored);
# every text runs from the edge into the sheet, 1.46 mm in, with its baseline 0.635 mm (half the text size) beside the pin
DRAWN = {
    "left": (1.46, 0.635, 0.0, "start"),
    "right": (-1.46, 0.635, 0.0, "end"),
    "top": (0.635, 1.46, -90.0, "end"),
    "bottom": (0.635, -1.46, -90.0, "start"),
}
LEGACY = """EESchema Schematic File Version 4
EELAYER 30 0
EELAYER END
$Descr A4 11693 8268
encoding utf-8
Sheet 1 2
$EndDescr
$Sheet
S 4000 2000 2000 2000
U 5F000001
F0 "Sub" 50
F1 "sub.sch" 50
F2 "P_left" I L 4000 2500 50
F3 "P_right" O R 6000 2500 50
F4 "P_top" B T 4500 2000 50
F5 "P_bottom" U B 4500 4000 50
$EndSheet
$EndSCHEMATC
"""
LEGACY_CHILD = re.sub(r"\$Sheet.*\$EndSheet\n", "", LEGACY, flags=re.S).replace("Sheet 1 2", "Sheet 2 2")
LEGACY_AT = {"P_left": (4000, 2500), "P_right": (6000, 2500), "P_top": (4500, 2000), "P_bottom": (4500, 4000)}  # mil


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


def _texts(sch: Path, out: Path) -> list[tuple[str, float, float, float, str]]:
    """(text, x, y, angle, anchored end) of every ``<text>`` of the picture of ``sch``; x and y with its rotation applied."""
    # not kicad_cli.export_svg: it refuses the legacy format
    subprocess.run([str(kicad_cli.find_kicad_cli()), "sch", "export", "svg", "-o", str(out), str(sch)],
                   check=True, capture_output=True, timeout=60)
    tree = ET.parse(out / f"{sch.stem}.svg")
    parent = {child: node for node in tree.iter() for child in node}
    found = []
    for el in tree.iter():
        if not el.tag.endswith("}text") or not (el.text or "").strip():
            continue
        x, y, angle, node = float(el.get("x")), float(el.get("y")), 0.0, el
        while node is not None:
            if transform := node.get("transform"):
                turn = re.fullmatch(r"\s*rotate\((\S+) (\S+) (\S+)\)\s*", transform)
                assert turn, f"a transform this reader does not know: {transform}"
                by, cx, cy = map(float, turn.groups())
                cos, sin = math.cos(math.radians(by)), math.sin(math.radians(by))
                x, y = cx + (x - cx) * cos - (y - cy) * sin, cy + (x - cx) * sin + (y - cy) * cos
                angle += by
            node = parent.get(node)
        found.append((el.text.strip(), x, y, angle, el.get("text-anchor")))
    return found


def _drawn_at(texts, name: str, px: float, py: float) -> list[tuple[float, float, float, str]]:
    """The figures of ``DRAWN`` for each text ``name`` within 3 mm of the pin's point."""
    return [(x - px, y - py, angle, end) for text, x, y, angle, end in texts if text == name and math.hypot(x - px, y - py) < 3]


def _like(side: str):
    x, y, angle, end = DRAWN[side]
    return (pytest.approx(x, abs=0.01), pytest.approx(y, abs=0.01), pytest.approx(angle), end)


def _pins(sch: Path) -> list[tuple[str, str, float, float]]:
    """(name, side, x, y) of every sheet pin, from the raw ``(at ..)``."""
    pins = [p for s in sheet_editing._kids(write_layer.load(sch), "sheet") for p in sheet_editing._kids(s, "pin")]
    return [(p.get_string(0), SIDES[int(sheet_editing._at(p)[2])], *sheet_editing._at(p)[:2]) for p in pins]


def _version(sch: Path) -> int:
    return write_layer.load(sch).find_children("version")[0].get_int(0)


def test_the_pins_the_tools_write_are_drawn_like_kicads_own_on_every_side(tmp_path):
    root = Path(project_toolset._project_create(str(tmp_path / "p"), "demo")["schematic_path"])
    old = write_layer.load(root)
    write_layer.set_number(old.find_children("version")[0], 0, 20231120)
    write_layer.save(old, root)
    assert sheet_authoring.create_sheets(str(root), [{"file": "child.kicad_sch"}])["status"] == "ok"
    asked = {f"{side}_{direction}": (side, direction, 7.62 * (i + 1))
             for side in DRAWN for i, direction in enumerate(sheet_authoring.PIN_DIRECTIONS)}
    result = sheet_authoring.add_sheet_symbols(str(root), [{
        "file": "child.kicad_sch", "name": "Child", "x": 101.6, "y": 50.8, "width": 50.8, "height": 50.8,
        "pins": [{"name": n, "side": s, "direction": d, "offset": o} for n, (s, d, o) in asked.items()]}])
    assert result["status"] == "ok", result
    assert (_version(root), _version(root.parent / "child.kicad_sch")) == (20231120, 20231120)  # the child follows its root (issue 679)

    texts = _texts(root, tmp_path / "svg")
    edge = {"left": lambda o: (101.6, 50.8 + o), "right": lambda o: (152.4, 50.8 + o),
            "top": lambda o: (101.6 + o, 50.8), "bottom": lambda o: (101.6 + o, 101.6)}
    for name, (side, _direction, offset) in asked.items():  # the point is worked out here, not read from the file
        assert _drawn_at(texts, name, *edge[side](offset)) == [_like(side)], name


def test_the_reference_is_what_kicad_draws(tmp_path, kicad_demo):
    legacy = tmp_path / "legacy" / "legacy.sch"
    legacy.parent.mkdir()
    legacy.write_text(LEGACY, encoding="utf-8")
    (legacy.parent / "sub.sch").write_text(LEGACY_CHILD, encoding="utf-8")
    texts = _texts(legacy, tmp_path / "svg_legacy")
    for name, (x, y) in LEGACY_AT.items():
        assert _drawn_at(texts, name, x * 0.0254, y * 0.0254) == [_like(name[2:])], name

    demo = kicad_demo("openair-max") / "One-Air-Max.kicad_sch"
    texts = _texts(demo, tmp_path / "svg_demo")
    pins = _pins(demo)
    assert {side for _name, side, _x, _y in pins} == {"left", "right", "bottom"}
    for name, side, x, y in pins:
        assert _drawn_at(texts, name, x, y) == [_like(side)], (name, side)
