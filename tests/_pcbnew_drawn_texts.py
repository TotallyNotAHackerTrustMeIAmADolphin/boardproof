"""Run by KiCad's bundled Python, never by the test interpreter: the bounds of every board text and text box as KiCad draws
it, as JSON on stdout (the oracle of ``tests/test_drawn_text.py``, GitHub issue 640).

Usage: ``python3 -I _pcbnew_drawn_texts.py <board.kicad_pcb>``. Output: uuid -> [left, top, right, bottom] in nanometres: a
knockout by its filled polygon, any other by the shape of its strokes or glyphs, stroke width included; the border of a text box is left out.
"""
import json
import sys


def main():
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    out = {}
    for item in pcbnew.LoadBoard(sys.argv[1]).GetDrawings():
        if isinstance(item, (pcbnew.PCB_TEXT, pcbnew.PCB_TEXTBOX)):
            if item.IsKnockout():
                shape = pcbnew.SHAPE_POLY_SET()
                item.TransformShapeToPolygon(shape, item.GetLayer(), 0, 1000, pcbnew.ERROR_INSIDE)
            else:
                shape = item.GetEffectiveTextShape()
            box = shape.BBox()
            out[item.m_Uuid.AsString()] = [int(v) for v in (box.GetLeft(), box.GetTop(), box.GetRight(), box.GetBottom())]
    print(json.dumps(out))


main()
