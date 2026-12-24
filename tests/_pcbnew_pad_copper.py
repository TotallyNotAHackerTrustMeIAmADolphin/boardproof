"""Run by KiCad's own Python, never by the test interpreter: what copper KiCad gives each pad (issue 543).

Usage: ``python3 -I _pcbnew_pad_copper.py <library.pretty> <board.kicad_pcb to write>``. Loads every footprint of
the library, writes a board with a copy turned by 30 degrees on the front and one flipped to the back, and prints
as JSON ``{"library": {name: pads}, "board": {uuid: pads}}``. ``pads`` is a list of ``[number, points]`` with the
outline points (nm, page frame) of the pad's copper over every copper layer it has a shape for.
"""
import json
import sys
from pathlib import Path


def points(pcbnew, pad):
    out = []
    for layer in {pad.Padstack().EffectiveLayerFor(at) for at in pad.GetLayerSet().CuStack()}:
        poly = pcbnew.SHAPE_POLY_SET()
        pad.TransformShapeToPolygon(poly, layer, 0, 500, pcbnew.ERROR_INSIDE)
        for i in range(poly.OutlineCount()):
            chain = poly.Outline(i)
            out += [[int(chain.CPoint(k).x), int(chain.CPoint(k).y)] for k in range(chain.PointCount())]
    return out


def main(library, out):
    try:  # no modal message box on a desktop; a headless package can lack wx's compiled part
        import wx

        wx.Log.SetActiveTarget(wx.LogStderr())
    except ImportError:
        pass
    import pcbnew

    def pads(fp):
        return [[pad.GetNumber(), points(pcbnew, pad)] for pad in fp.Pads()]

    board = pcbnew.BOARD()
    board.SetCopperLayerCount(4)
    found = {"library": {}, "board": {}}
    for index, file in enumerate(sorted(Path(library).glob("*.kicad_mod"))):
        found["library"][file.stem] = pads(pcbnew.FootprintLoad(library, file.stem))
        for back in (False, True):
            fp = pcbnew.FootprintLoad(library, file.stem)
            board.Add(fp)
            row, column = divmod(index, 50)  # KiCad's coordinates end at 2147 mm
            fp.SetPosition(pcbnew.VECTOR2I(20_000_000 * (column + 1), (60_000_000 if back else 20_000_000) + 80_000_000 * row))
            if back:
                fp.Flip(fp.GetPosition(), pcbnew.FLIP_DIRECTION_TOP_BOTTOM)
            fp.SetOrientationDegrees(30)
            found["board"][fp.m_Uuid.AsString()] = [file.stem, back, pads(fp)]
    pcbnew.SaveBoard(out, board)
    print(json.dumps(found))


main(*sys.argv[1:])
