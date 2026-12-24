"""Run by KiCad's own Python, never by the test interpreter: the copper of each pad per copper layer (issue 601).

Usage: ``python3 -I _pcbnew_layer_copper.py <board.kicad_pcb>``. Prints as JSON ``{reference: {layer name: points}}``: the
outline points (nm, page frame) of the footprint's pads on every copper layer KiCad flashes them on.
"""
import json
import sys


def main(path):
    try:  # no modal message box on a desktop; a headless package can lack wx's compiled part
        import wx

        wx.Log.SetActiveTarget(wx.LogStderr())
    except ImportError:
        pass
    import pcbnew

    board = pcbnew.LoadBoard(path)
    found = {}
    for fp in board.GetFootprints():
        layers = found.setdefault(fp.GetReference(), {})
        for pad in fp.Pads():
            for layer in board.GetEnabledLayers().CuStack():
                if not pad.FlashLayer(layer):
                    continue
                poly = pcbnew.SHAPE_POLY_SET()
                pad.TransformShapeToPolygon(poly, layer, 0, 500, pcbnew.ERROR_INSIDE)
                for i in range(poly.OutlineCount()):
                    chain = poly.Outline(i)
                    layers.setdefault(board.GetStandardLayerName(layer), []).extend(
                        [int(chain.CPoint(k).x), int(chain.CPoint(k).y)] for k in range(chain.PointCount()))
    print(json.dumps(found))


main(*sys.argv[1:])
