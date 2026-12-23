"""Run by KiCad's bundled Python, never by the test interpreter: the outline of every board text as KiCad draws it, as
JSON on stdout (the oracle of ``tests/test_connector_pin_labels.py``, GitHub issue 521).

Usage: ``python3 -I _pcbnew_text_outlines.py <board.kicad_pcb>``. Output: text uuid -> [[x, y], ...], the points of the text's
drawn outline (stroke width included), in nanometres. Nothing is written except stdout.
"""
import json
import sys


def main():
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    out = {}
    for item in pcbnew.LoadBoard(sys.argv[1]).GetDrawings():
        if isinstance(item, pcbnew.PCB_TEXT):
            shape = pcbnew.SHAPE_POLY_SET()
            item.TransformShapeToPolygon(shape, item.GetLayer(), 0, 1000, pcbnew.ERROR_INSIDE)
            points = out[item.m_Uuid.AsString()] = []
            for i in range(shape.OutlineCount()):
                line = shape.Outline(i)
                points += [[int(line.CPoint(k).x), int(line.CPoint(k).y)] for k in range(line.PointCount())]
    print(json.dumps(out))


main()
