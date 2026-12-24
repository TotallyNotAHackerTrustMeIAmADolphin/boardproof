"""Run by KiCad's own Python, never by the test interpreter: the copper layers of each pad (issue 617).

Usage: ``python3 -I _pcbnew_pad_layers.py <board.kicad_pcb>``. Prints as JSON ``{reference: {"on", "flashed", "copper", "number"}}``
for the one pad of each footprint: the board copper layers ``IsOnLayer`` and ``FlashLayer`` are true on, ``IsOnCopperLayer``
and ``CanHaveNumber``.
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
    found = {}
    for fp in board.GetFootprints():
        (pad,) = fp.Pads()
        found[fp.GetReference()] = {
            "on": [name for layer, name in stack if pad.IsOnLayer(layer)],
            "flashed": [name for layer, name in stack if pad.FlashLayer(layer)],
            "copper": pad.IsOnCopperLayer(),
            "number": pad.CanHaveNumber(),
        }
    print(json.dumps(found))


main(*sys.argv[1:])
