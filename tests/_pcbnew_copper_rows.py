"""Run by KiCad's own Python, never by the test interpreter: the copper layers of the zones of several boards (issue 658).

Usage: ``python3 -I _pcbnew_copper_rows.py <board.kicad_pcb>...``. Prints as JSON, by file stem, ``{"stack": [copper layers],
"zones": {zone name: [copper layers]}}``.
"""
import json
import sys


def main(paths):
    try:  # no modal message box on a desktop; a headless package can lack wx's compiled part
        import wx

        wx.Log.SetActiveTarget(wx.LogStderr())
    except ImportError:
        pass
    import pcbnew

    found = {}
    for path in paths:
        board = pcbnew.LoadBoard(path)
        stack = [(layer, board.GetStandardLayerName(layer)) for layer in board.GetEnabledLayers().CuStack()]
        found[path.replace("\\", "/").split("/")[-1].split(".")[0]] = {
            "stack": [name for _layer, name in stack],
            "zones": {z.GetZoneName(): [name for layer, name in stack if z.IsOnLayer(layer)] for z in board.Zones()},
        }
    print(json.dumps(found))


main(sys.argv[1:])
