"""Run by KiCad's bundled Python, never by the test interpreter: for given points, whether KiCad's own pad and via
geometry puts them in a mask or paste opening (issue 467's oracle for ``gerber_openings``).

Usage: ``python3 -I _pcbnew_mask_oracle.py <board.kicad_pcb> <points.json>``; the points are [[x_nm, y_nm], ...]. Prints
{layer: [true, false, ...]} as JSON. Pads only: the board under test has no mask graphics and no mask zones.
"""
import json
import sys

def main() -> None:
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    board = pcbnew.LoadBoard(sys.argv[1])
    points = [pcbnew.VECTOR2I(int(x), int(y)) for x, y in json.load(open(sys.argv[2], encoding="utf-8"))]
    layers = {"F.Mask": pcbnew.F_Mask, "B.Mask": pcbnew.B_Mask, "F.Paste": pcbnew.F_Paste, "B.Paste": pcbnew.B_Paste}
    out = {}
    for name, layer in layers.items():
        area = pcbnew.SHAPE_POLY_SET()
        for footprint in board.GetFootprints():
            for pad in footprint.Pads():
                if not pad.IsOnLayer(layer):
                    continue
                margin = pad.GetSolderMaskExpansion(layer) if "Mask" in name else pad.GetSolderPasteMargin(layer).x
                pad.TransformShapeToPolygon(area, layer, margin, 100, pcbnew.ERROR_INSIDE)
        for via in board.GetTracks():
            if isinstance(via, pcbnew.PCB_VIA) and via.IsOnLayer(layer):
                via.TransformShapeToPolygon(area, layer, 0, 100, pcbnew.ERROR_INSIDE)
        out[name] = [bool(area.Contains(p)) for p in points]
    print(json.dumps(out))


main()
