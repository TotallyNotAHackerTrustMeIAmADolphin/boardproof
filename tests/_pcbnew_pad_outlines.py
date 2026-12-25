"""Run by KiCad's own Python, never by the test interpreter: the outlines KiCad draws a pad's copper with (issue 613).

Usage: ``python3 -I _pcbnew_pad_outlines.py <library.pretty> <footprint>``. Prints as JSON
``{pad number: {layer: [[outline, hole, ...], ...]}}`` for F.Cu and B.Cu where the pad is on it; each ring is a list of points (nm).
"""
import json
import sys


def rings(pcbnew, pad, layer):
    poly = pcbnew.SHAPE_POLY_SET()
    pad.TransformShapeToPolygon(poly, layer, 0, 500, pcbnew.ERROR_INSIDE)
    poly.Simplify()

    def ring(chain):
        return [[int(chain.CPoint(k).x), int(chain.CPoint(k).y)] for k in range(chain.PointCount())]

    return [[ring(poly.Outline(i)), *[ring(poly.Hole(i, h)) for h in range(poly.HoleCount(i))]] for i in range(poly.OutlineCount())]


def main(library, name):
    try:
        import wx

        wx.Log.SetActiveTarget(wx.LogStderr())
    except ImportError:
        pass
    import pcbnew

    print(json.dumps({pad.GetNumber(): {name: rings(pcbnew, pad, layer) for name, layer in (("F.Cu", pcbnew.F_Cu), ("B.Cu", pcbnew.B_Cu)) if pad.IsOnLayer(layer)}
                      for pad in pcbnew.FootprintLoad(library, name).Pads()}))


main(*sys.argv[1:])
