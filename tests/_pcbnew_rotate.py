"""Run by KiCad's bundled Python, never by the test interpreter: turn footprints with KiCad's own ``pcbnew`` and print the
copper centre of every pad as JSON on stdout (the oracle of ``tests/test_part_rotation_score.py``, GitHub issue 545).

Usage: ``python3 -I _pcbnew_rotate.py <board.kicad_pcb> <angle> [<angle> ...]``. Output: angle -> footprint uuid -> pad uuid
-> [x, y] in nanometres. Nothing is written except stdout.
"""
import json
import sys


def main():
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    board = pcbnew.LoadBoard(sys.argv[1])
    out = {}
    for text in sys.argv[2:]:
        turned = out[text] = {}
        for footprint in board.GetFootprints():
            footprint.SetOrientationDegrees(float(text))
            pads = turned[footprint.m_Uuid.AsString()] = {}
            for pad in footprint.Pads():
                centre = pad.ShapePos(pcbnew.F_Cu)
                pads[pad.m_Uuid.AsString()] = [int(centre.x), int(centre.y)]
    print(json.dumps(out))


main()
