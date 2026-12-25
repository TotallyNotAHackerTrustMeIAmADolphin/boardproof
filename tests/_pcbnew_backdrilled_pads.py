"""Run by KiCad's Python, never by the test interpreter: build a small four-layer board with pads and vias that a second drill or a
counterbore widens (issue 686), and print on which layers KiCad says their copper is gone, as JSON.

Usage: ``python3 -I _pcbnew_backdrilled_pads.py <out.kicad_pcb>``. Every size in mm. ``tests/test_backdrilled_pads.py`` says what each net is for."""
import json
import sys


def main(out):
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew as p

    mm = p.FromMM

    def at(x, y):
        return p.VECTOR2I(mm(x), mm(y))

    board = p.NewBoard(out)
    board.SetCopperLayerCount(4)
    nets, items = {}, {}
    for name in ("BD", "OK", "CB", "SIG", "VD", "VP", "VM", "TP", "PM", "VI", "VJ", "TD"):
        nets[name] = p.NETINFO_ITEM(board, name)
        board.Add(nets[name])

    def pad(ref, net, x, y, hole=0.8):
        fp = p.FOOTPRINT(board)
        fp.SetFPID(p.LIB_ID("lib", "part"))
        fp.SetReference(ref)
        fp.SetPosition(at(x, y))
        board.Add(fp)
        d = p.PAD(fp)
        d.SetNumber("1")
        d.SetSize(at(1.6, 1.6))
        d.SetAttribute(p.PAD_ATTRIB_PTH if hole else p.PAD_ATTRIB_SMD)
        d.SetLayerSet(p.PAD.PTHMask() if hole else p.PAD.SMDMask())
        d.SetDrillSize(at(hole, hole))
        d.SetNet(nets[net])
        fp.Add(d)
        d.SetPosition(at(x, y))
        items[ref] = d
        return d

    def track(net, layer, a, b):
        t = p.PCB_TRACK(board)
        t.SetStart(at(*a))
        t.SetEnd(at(*b))
        t.SetWidth(mm(0.2))
        t.SetLayer(layer)
        t.SetNet(nets[net])
        board.Add(t)

    def backdrill(item, first, last):
        item.SetSecondaryDrillSize(at(1.2, 1.2))
        item.SetSecondaryDrillStartLayer(first)
        item.SetSecondaryDrillEndLayer(last)

    def counterbore(item):
        item.SetFrontPostMachiningMode(p.PAD_DRILL_POST_MACHINING_MODE_COUNTERBORE)
        item.SetFrontPostMachiningSize(mm(1.2))
        item.SetFrontPostMachiningDepth(mm(0.1))

    # two pads and a track between them: on a layer the second drill of the first takes, on one it leaves, at a counterbored pad
    for net, y, layer in (("BD", 10, p.B_Cu), ("OK", 20, p.F_Cu), ("CB", 30, p.F_Cu)):
        first = pad(net + "1", net, 20, y)
        pad(net + "2", net, 30, y)
        track(net, layer, (20, y), (30, y))
        if net == "CB":
            counterbore(first)
        else:
            backdrill(first, p.B_Cu, p.In2_Cu)
    # a foreign track over the ring of BD1, on a layer whose ring is drilled away; it starts on a pad, or KiCad gives it the net it meets
    pad("SIG1", "SIG", 14, 10.7)
    track("SIG", p.In2_Cu, (14, 10.7), (20, 10.7))

    # an SMD pad, a track to a via, and from there an inner track to a plated pad
    def via(net, x, y):
        v = p.PCB_VIA(board)
        v.SetPosition(at(x, y))
        v.SetWidth(mm(1))
        v.SetDrill(mm(0.3))
        v.SetLayerPair(p.F_Cu, p.B_Cu)
        v.SetNet(nets[net])
        board.Add(v)
        items[net] = v
        return v

    for net, y in (("VD", 40), ("VP", 46), ("VM", 52)):
        pad(net + "1", net, 20, y, hole=0)
        pad(net + "2", net, 30, y)
        v = via(net, 23, y)
        track(net, p.F_Cu, (20, y), (23, y))
        track(net, p.In2_Cu, (23, y), (30, y))
        if net == "VM":
            counterbore(v)
        else:
            layer = p.F_Cu if net == "VD" else p.B_Cu
            backdrill(v, layer, layer)

    # a test point whose track, a little beside its centre, ends on a ring that is drilled away; a counterbored pad alone
    backdrill(pad("TP1", "TP", 50, 10), p.B_Cu, p.In2_Cu)
    pad("TP2", "TP", 60, 10)
    track("TP", p.B_Cu, (50, 10.05), (60, 10.05))
    counterbore(pad("PM1", "PM", 50, 20))
    # a via in an SMD pad, drilled out on the pad's layer; two tracks that meet on such a via
    pad("VI1", "VI", 50, 30, hole=0)
    pad("VI2", "VI", 60, 30)
    backdrill(via("VI", 50, 30), p.F_Cu, p.F_Cu)
    track("VI", p.In2_Cu, (50, 30), (60, 30))
    pad("VJ1", "VJ", 50, 40, hole=0)
    pad("VJ2", "VJ", 60, 40, hole=0)
    backdrill(via("VJ", 55, 40), p.F_Cu, p.F_Cu)
    track("VJ", p.F_Cu, (50, 40), (55, 40))
    track("VJ", p.F_Cu, (55, 40), (60, 40))

    # the second drill from the other side, of a pad and of a via; a via counterbored from the back alone
    for item in (pad("TD1", "TD", 50, 46), via("TD", 55, 46)):
        item.SetTertiaryDrillSize(at(1.2, 1.2))
        item.SetTertiaryDrillStartLayer(p.F_Cu)
        item.SetTertiaryDrillEndLayer(p.In1_Cu)
    back = via("PM", 55, 20)
    back.SetBackPostMachiningMode(p.PAD_DRILL_POST_MACHINING_MODE_COUNTERBORE)
    back.SetBackPostMachiningSize(mm(1.2))
    back.SetBackPostMachiningDepth(mm(0.1))

    for net, y in (("BD", 10), ("CB", 30)):  # pours round the first pad, on a layer with its ring and one without
        pour = p.ZONE(board)
        outline = pour.Outline()
        outline.NewOutline()
        for x, dy in ((16, -3), (24, -3), (24, 3), (16, 3)):
            outline.Append(mm(x), mm(y + dy))
        layers = p.LSET()
        layers.AddLayer(p.F_Cu)
        layers.AddLayer(p.In2_Cu)
        pour.SetLayerSet(layers)
        pour.SetNet(nets[net])
        pour.SetLocalClearance(mm(0.1))
        pour.SetMinThickness(mm(0.1))
        pour.SetPadConnection(p.ZONE_CONNECTION_FULL)
        pour.SetIslandRemovalMode(p.ISLAND_REMOVAL_MODE_NEVER)
        board.Add(pour)

    edge = p.PCB_SHAPE(board)
    edge.SetShape(p.SHAPE_T_RECT)
    edge.SetStart(at(5, 2))
    edge.SetEnd(at(70, 60))
    edge.SetLayer(p.Edge_Cuts)
    edge.SetWidth(mm(0.1))
    board.Add(edge)

    p.ZONE_FILLER(board).Fill(board.Zones())
    p.SaveBoard(out, board)
    names = {layer: board.GetLayerName(layer) for layer in (p.F_Cu, p.In1_Cu, p.In2_Cu, p.B_Cu)}
    print(json.dumps({name: {
        "uuid": item.m_Uuid.AsString(),
        "gone": [n for layer, n in names.items() if item.IsBackdrilledOrPostMachined(layer)],
        "flashed": [n for layer, n in names.items() if item.FlashLayer(layer)],
    } for name, item in items.items()}))


main(*sys.argv[1:])
