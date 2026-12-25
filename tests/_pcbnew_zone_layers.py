"""Run by KiCad's own Python, never by the test interpreter: the copper layers of each zone (issue 644).

Usage: ``python3 -I _pcbnew_zone_layers.py <board.kicad_pcb>``. Prints as JSON ``{zone name: [copper layers of the board]}``.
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
    stack = [(layer, board.GetStandardLayerName(layer)) for layer in board.GetEnabledLayers().CuStack()]
    print(json.dumps({z.GetZoneName(): [name for layer, name in stack if z.IsOnLayer(layer)] for z in board.Zones()}))


main(*sys.argv[1:])
