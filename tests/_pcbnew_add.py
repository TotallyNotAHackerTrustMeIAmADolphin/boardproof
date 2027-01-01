"""Run by KiCad's bundled Python, never by the test interpreter: put library footprints on a new board as KiCad itself
does, the oracle of ``tests/test_footprint_page_form.py`` (GitHub issue 939).

Usage: ``python3 -I _pcbnew_add.py <out.kicad_pcb> <jobs.json>``. ``jobs.json`` is a list of
``{"library": "<.pretty folder>", "name": str, "reference": str, "at": [x_nm, y_nm], "angle": degrees, "back": bool}``.
Each footprint is loaded with ``FootprintLoad``, added to the board, placed, turned and, for ``back``, then flipped
(``FLIP_DIRECTION_LEFT_RIGHT``) and turned to ``angle`` again. Prints ``{"added": n}`` on stdout.
"""
import json
import sys


def main(out, jobs_file):
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    with open(jobs_file, encoding="utf-8") as fh:
        jobs = json.load(fh)
    board = pcbnew.NewBoard(out)
    for job in jobs:
        footprint = pcbnew.FootprintLoad(job["library"], job["name"])
        footprint.SetReference(job["reference"])
        board.Add(footprint)
        footprint.SetPosition(pcbnew.VECTOR2I(*job["at"]))
        if job.get("back"):
            footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        footprint.SetOrientationDegrees(job["angle"])
    pcbnew.SaveBoard(out, board)
    print(json.dumps({"added": len(jobs)}))


main(*sys.argv[1:3])
