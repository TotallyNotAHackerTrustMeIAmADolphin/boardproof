"""Run by KiCad's bundled Python, never by the test interpreter: flip footprints with KiCad's own
``FOOTPRINT::Flip(pos, FLIP_DIRECTION_LEFT_RIGHT)``, the oracle of ``tests/test_footprint_flip.py`` (GitHub issue 563).

Usage: ``python3 -I _pcbnew_flip.py <in.kicad_pcb> <resaved.kicad_pcb> <flipped.kicad_pcb> <jobs.json>``. ``jobs.json`` is
``{footprint uuid: {"times": n, "angle": degrees or null, "to": [x_nm, y_nm] or null}}``, or ``null`` for one plain flip of every
footprint. The input is written twice by KiCad: once as loaded (``resaved``) and once after the flips, so that the two
differ by the flip alone (the flips start from the ``resaved`` file). Zones are not refilled. Prints ``{"flipped": n}`` on stdout.
"""
import json
import sys


def main(src, resaved, flipped, jobs_file):
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew

    with open(jobs_file, encoding="utf-8") as fh:
        jobs = json.load(fh)
    board = pcbnew.LoadBoard(src)
    pcbnew.SaveBoard(resaved, board)
    board = pcbnew.LoadBoard(resaved)
    done = 0
    for footprint in board.GetFootprints():
        job = {"times": 1} if jobs is None else jobs.get(footprint.m_Uuid.AsString())
        if job is None:
            continue
        for _ in range(job.get("times", 1)):
            footprint.Flip(footprint.GetPosition(), pcbnew.FLIP_DIRECTION_LEFT_RIGHT)
        if job.get("angle") is not None:
            footprint.SetOrientationDegrees(job["angle"])
        if job.get("to") is not None:
            footprint.SetPosition(pcbnew.VECTOR2I(*job["to"]))
        done += 1
    pcbnew.SaveBoard(flipped, board)
    print(json.dumps({"flipped": done}))


main(*sys.argv[1:5])
