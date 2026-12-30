"""The KiCad side of pour.py, run by the system python that has pcbnew: python3 pour_fill.py job.json out.json

job: {"board": path, "moves": {ref: [dx, dy]}, "copper": {"gnd": [rect...], "other": [rect...]} or null}, rects
[x1, y1, x2, y2] in board mm. Without "copper" the board's own tracks and pour are used (to measure against);
with it the tracks and vias are replaced by these areas of copper on the back, pads left out, and KiCad's own
zone filler makes the pour. out: the pads (ref, net, outline, drill) and the filled polygons on B.Cu with holes.
The board file is only read.
"""

from __future__ import annotations

import json
import sys

import pcbnew

MM = pcbnew.FromMM


def outline(chain) -> list:
    return [[pcbnew.ToMM(chain.CPoint(i).x), pcbnew.ToMM(chain.CPoint(i).y)] for i in range(chain.PointCount())]


def rect_set(rects) -> "pcbnew.SHAPE_POLY_SET":
    area = pcbnew.SHAPE_POLY_SET()
    for x1, y1, x2, y2 in rects:
        area.NewOutline()
        for x, y in ((x1, y1), (x2, y1), (x2, y2), (x1, y2)):
            area.Append(MM(x), MM(y))
    area.Simplify()
    return area


def pad_area(pad, grow: float) -> "pcbnew.SHAPE_POLY_SET":
    area = pcbnew.SHAPE_POLY_SET()
    pad.TransformShapeToPolygon(area, pcbnew.B_Cu, MM(grow), MM(0.005), pcbnew.ERROR_OUTSIDE)
    return area


def main(job: dict) -> dict:
    board = pcbnew.LoadBoard(job["board"])
    for footprint in board.GetFootprints():
        if footprint.GetReference() in job["moves"]:
            dx, dy = job["moves"][footprint.GetReference()]
            footprint.Move(pcbnew.VECTOR2I(MM(dx), MM(dy)))
    pads = []
    for footprint in board.GetFootprints():
        for pad in footprint.Pads():
            if pad.GetAttribute() == pcbnew.PAD_ATTRIB_NPTH or not (pad.IsOnLayer(pcbnew.B_Cu) or pad.IsOnLayer(pcbnew.F_Cu)):
                continue
            shape = pcbnew.SHAPE_POLY_SET()
            pad.TransformShapeToPolygon(shape, pcbnew.B_Cu if pad.IsOnLayer(pcbnew.B_Cu) else pcbnew.F_Cu, 0, MM(0.005),
                                        pcbnew.ERROR_INSIDE)
            drill = pad.GetDrillSize()
            pads.append({"ref": footprint.GetReference(), "number": pad.GetNumber(), "net": pad.GetNetname(),
                         "at": [pcbnew.ToMM(pad.GetPosition().x), pcbnew.ToMM(pad.GetPosition().y)],
                         "drill": [pcbnew.ToMM(drill.x), pcbnew.ToMM(drill.y)],
                         "front": pad.IsOnLayer(pcbnew.F_Cu), "back": pad.IsOnLayer(pcbnew.B_Cu),
                         "outline": outline(shape.Outline(0))})
    zones = [z for z in board.Zones() if not z.GetIsRuleArea() and z.IsOnLayer(pcbnew.B_Cu) and z.GetNetname() == "GND"]
    if len(zones) != 1:
        sys.exit("pour_fill: not one GND pour on the back")
    if job["copper"] is not None:
        for track in list(board.GetTracks()):
            board.Delete(track)
        gnd = board.FindNet("GND").GetNetCode()
        other = next(p.GetNetCode() for f in board.GetFootprints() for p in f.Pads() if p.GetNetCode() not in (0, gnd))
        for kind, net in (("gnd", gnd), ("other", other)):
            area = rect_set(job["copper"][kind])
            for footprint in board.GetFootprints():  # the pads are on the board already
                for pad in footprint.Pads():
                    if pad.IsOnLayer(pcbnew.B_Cu):
                        area.BooleanSubtract(pad_area(pad, 0.02))
            for i in range(area.OutlineCount()):
                one = pcbnew.SHAPE_POLY_SET()
                one.AddOutline(area.Outline(i))
                for h in range(area.HoleCount(i)):
                    one.AddHole(area.Hole(i, h), 0)
                shape = pcbnew.PCB_SHAPE(board, pcbnew.SHAPE_T_POLY)
                shape.SetPolyShape(one)
                shape.SetFilled(True)
                shape.SetWidth(0)
                shape.SetLayer(pcbnew.B_Cu)
                shape.SetNetCode(net)
                board.Add(shape)
        board.BuildConnectivity()
    pcbnew.ZONE_FILLER(board).Fill(board.Zones())
    filled = zones[0].GetFilledPolysList(pcbnew.B_Cu)
    return {"pads": pads, "fill": [{"outline": outline(filled.Outline(i)),
                                    "holes": [outline(filled.Hole(i, h)) for h in range(filled.HoleCount(i))]}
                                   for i in range(filled.OutlineCount())]}


if __name__ == "__main__":
    with open(sys.argv[1], encoding="utf-8") as job_file:
        result = main(json.load(job_file))
    with open(sys.argv[2], "w", encoding="utf-8") as out_file:
        json.dump(result, out_file)
