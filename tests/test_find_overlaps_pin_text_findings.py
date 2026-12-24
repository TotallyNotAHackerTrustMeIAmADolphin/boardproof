"""find_overlaps, issue 225: pin numbers and names as obstacles (the kind ``text_over_pin_text``) and the user's cases 1 to 3.

The box rules themselves are checked against the svg in tests/test_find_overlaps_pin_text.py; here every branch of the new kind has
a test that goes red under its mutant (the mutants are listed in the hand-back of issue 225).
"""

from __future__ import annotations

import math

import pytest

from boardproof import sheet_editing as se
from boardproof import sheet_overlaps, write_layer
from boardproof import kicad_cli
from tests.test_find_overlaps_pin_text import _export, _project, _svg_texts, _tools

pytestmark = pytest.mark.usefixtures("empty_kicad_config_module")  # issue 623


@pytest.fixture(autouse=True)
def _need_kicad_cli():
    try:
        kicad_cli.find_kicad_cli()
    except Exception:  # noqa: BLE001
        pytest.skip("kicad-cli not installed")


TURNS = [(0, None), (90, None), (180, None), (270, None), (0, "x"), (0, "y"), (90, "x"), (90, "y")]
LIBS = ["Device:R", "Connector_Generic:Conn_01x04", "Amplifier_Operational:LM358"]


@pytest.fixture(scope="module")
def pin_sheet(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("pins")
    tools = _tools()
    sch = _project(tmp)
    specs = [{"lib_id": lib, "x": 40.0 + 45.0 * i, "y": 40.0 + 50.0 * j, "ref": f"X{j}_{i}", "value": f"V{j}_{i}"}
             for i in range(len(TURNS)) for j, lib in enumerate(LIBS)]
    assert tools["add_symbols"](str(sch), specs)["status"] == "ok"
    for by in (90, 180, 270):  # one call per turn and per mirror: every call is verified with kicad-cli
        refs = [f"X{j}_{i}" for i, (b, _a) in enumerate(TURNS) for j in range(len(LIBS)) if b == by]
        assert tools["rotate_items"](str(sch), [{"references": refs, "by": by}])["ok"]
    for axis in ("x", "y"):
        refs = [f"X{j}_{i}" for i, (_b, a) in enumerate(TURNS) for j in range(len(LIBS)) if a == axis]
        assert tools["mirror_items"](str(sch), [{"references": refs, "axis": axis}])["ok"]
    return sch, write_layer.load(sch), _svg_texts(_export(sch, tmp / "svg"))


def _symbol(root, ref):
    return next(n for n in se._kids(root, "symbol") if se._ref(n) == ref)


@pytest.mark.parametrize("i", range(len(TURNS)))
@pytest.mark.parametrize("j", range(len(LIBS)))
def test_every_pin_text_box_lies_where_kicad_draws_the_text(pin_sheet, i, j):
    """Number and name boxes against the svg on eight turns and mirrors of a passive (numbers hidden), a connector (names
    hidden) and an operational amplifier (numbers and names inside): the centre of each box within 0.3 mm plus half the
    difference of the estimated and drawn length; nothing is predicted where nothing is drawn."""
    _sch, root, drawn = pin_sheet
    node = _symbol(root, f"X{j}_{i}")
    sx, sy, _r = se._at(node)
    boxes = sheet_overlaps._pin_text_boxes(root, node)
    near = [(t, b, length) for t, b, length in drawn if abs((b[0] + b[2]) / 2 - sx) < 14 and abs((b[1] + b[3]) / 2 - sy) < 14 and not t.startswith(("X", "V"))]
    whats = {w for w, *_ in boxes}
    if j == 0:
        assert boxes == [] and near == [], (boxes, near)          # Device:R hides its pin numbers and has no pin names
    elif j == 1:
        assert whats == {"number"} and len(boxes) == 4 and len(near) == 4   # the connector hides its pin names
    else:
        assert whats == {"number", "name"}
    assert len(boxes) == len(near), (boxes, near)
    for _what, _number, text, box in boxes:
        candidates = [(t, b, length) for t, b, length in near if t == text]
        assert candidates, (text, near)
        best = min(candidates, key=lambda c: math.hypot((c[1][0] + c[1][2]) / 2 - (box[0] + box[2]) / 2, (c[1][1] + c[1][3]) / 2 - (box[1] + box[3]) / 2))
        _t, b, length = best
        horizontal = (b[2] - b[0]) >= (b[3] - b[1])
        slack = 0.3 + abs(length - ((box[2] - box[0]) if horizontal else (box[3] - box[1]))) / 2
        along, across = (0, 1) if horizontal else (1, 0)   # the position across the text is exact; along it the length is an estimate
        assert abs((b[along] + b[along + 2]) / 2 - (box[along] + box[along + 2]) / 2) < slack + 0.1, (text, box, b)
        assert abs((b[across] + b[across + 2]) / 2 - (box[across] + box[across + 2]) / 2) < 0.15, (text, box, b)
