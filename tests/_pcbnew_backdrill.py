"""Run by KiCad's Python, never by the test interpreter: build a small four-layer board whose vias, pads and zones hold tokens
that repeat a token of the item itself deeper down (issue 684), and print the facts KiCad knows about it as JSON.

Usage: ``python3 -I _pcbnew_backdrill.py <out.kicad_pcb>``. Every size in mm. ``tests/test_direct_child.py`` says what each item is for."""
import json
import sys


def main(out):
    import wx

    wx.Log.SetActiveTarget(wx.LogStderr())
    import pcbnew as p

    mm = p.FromMM

    def at(x, y):
        return p.VECTOR2I(mm(x), mm(y))

    board = p.NewBoard(out)  # with a project beside it: the clearance of a net is read there
    board.SetCopperLayerCount(4)
    nets = {}
    for name in ("GND", "VB", "PM", "BL", "SIG"):
        nets[name] = p.NETINFO_ITEM(board, name)
        board.Add(nets[name])
    vias = {}

    def via(name, net, x, y, last=p.B_Cu, kind=p.VIATYPE_THROUGH):
        v = p.PCB_VIA(board)
        v.SetPosition(at(x, y))
        v.SetViaType(kind)
        v.SetWidth(mm(1))
        v.SetDrill(mm(0.3))
        v.SetLayerPair(p.F_Cu, last)
        v.SetNet(nets[net])
        board.Add(v)
        vias[name] = v
        return v

    def track(net, layer, a, b):
        t = p.PCB_TRACK(board)
        t.SetStart(at(*a))
        t.SetEnd(at(*b))
        t.SetWidth(mm(0.2))
        t.SetLayer(layer)
        t.SetNet(nets[net])
        board.Add(t)

    def footprint(ref, x, y):
        fp = p.FOOTPRINT(board)
        fp.SetFPID(p.LIB_ID("lib", "part"))
        fp.SetReference(ref)
        fp.SetPosition(at(x, y))
        board.Add(fp)
        return fp

    def pad(fp, number, net, x, y, hole=0.8):
        d = p.PAD(fp)
        d.SetNumber(number)
        d.SetSize(at(1.6, 1.6))
        d.SetAttribute(p.PAD_ATTRIB_PTH if hole else p.PAD_ATTRIB_SMD)
        d.SetLayerSet(p.PAD.PTHMask() if hole else p.PAD.SMDMask())
        d.SetDrillSize(at(hole, hole))
        d.SetNet(nets[net])
        fp.Add(d)
        d.SetPosition(at(x, y))
        return d

    def zone(owner, corners):
        z = p.ZONE(owner)
        outline = z.Outline()
        outline.NewOutline()
        for x, y in corners:
            outline.Append(mm(x), mm(y))
        return z

    # three nets of the same form: pad, track, via, track, pad. GND leaves the via on layers it still has, VB on one that is drilled out
    for index, (net, y, layers) in enumerate((("GND", 10, (p.In2_Cu, p.B_Cu)), ("VB", 20, (p.B_Cu, p.In1_Cu)), ("PM", 30, (p.In1_Cu, p.B_Cu)))):
        via(net, net, 20, y)
        for side, (x, layer) in enumerate(zip((10, 30), layers, strict=True)):
            pad(footprint(f"T{2 * index + side + 1}", x, y), "1", net, x, y)
            track(net, layer, (x, y), (20, y))
    top = vias["GND"]
    top.SetSecondaryDrillSize(at(0.5, 0.5))
    top.SetSecondaryDrillStartLayer(p.F_Cu)
    top.SetSecondaryDrillEndLayer(p.In1_Cu)
    bottom = vias["VB"]
    bottom.SetTertiaryDrillSize(at(0.5, 0.5))
    bottom.SetTertiaryDrillStartLayer(p.B_Cu)
    bottom.SetTertiaryDrillEndLayer(p.In2_Cu)
    machined = vias["PM"]
    machined.SetFrontPostMachiningMode(p.PAD_DRILL_POST_MACHINING_MODE_COUNTERBORE)
    machined.SetFrontPostMachiningSize(mm(0.7))
    machined.SetFrontPostMachiningDepth(mm(0.1))
    back = via("back", "BL", 44, 14)
    back.SetBackPostMachiningMode(p.PAD_DRILL_POST_MACHINING_MODE_COUNTERBORE)
    back.SetBackPostMachiningSize(mm(0.7))
    back.SetBackPostMachiningDepth(mm(0.1))
    blind = via("BL", "BL", 40, 10, p.In2_Cu, p.VIATYPE_BLIND)
    blind.SetSecondaryDrillSize(at(0.5, 0.5))
    blind.SetSecondaryDrillStartLayer(p.F_Cu)
    blind.SetSecondaryDrillEndLayer(p.F_Cu)
    stacked = via("stacked", "BL", 40, 14)
    stacked.Padstack().SetMode(p.PADSTACK.MODE_FRONT_INNER_BACK)
    stacked.SetWidth(p.In1_Cu, mm(0.6))

    # over the edge of the GND via, on a layer the via still has; with its pad, or KiCad gives the track the net it touches
    pad(footprint("T7", 20, 16), "1", "SIG", 20, 16)
    track("SIG", p.B_Cu, (20, 10.55), (20, 16))

    # GND copper round the GND via, PM copper round the counterbored one
    for net, y in (("GND", 10), ("PM", 30)):
        pour = zone(board, ((15, y - 4), (25, y - 4), (25, y + 4), (15, y + 4)))
        layers = p.LSET()
        layers.AddLayer(p.F_Cu)
        layers.AddLayer(p.In2_Cu)
        pour.SetLayerSet(layers)
        pour.SetNet(nets[net])
        pour.SetLocalClearance(mm(0.1))
        pour.SetMinThickness(mm(0.1))
        pour.SetIslandRemovalMode(p.ISLAND_REMOVAL_MODE_NEVER)
        board.Add(pour)

    part = footprint("U1", 40, 30)  # a custom pad, a plain one with foreign copper beside it, and a rule area
    custom = pad(part, "1", "SIG", 40, 30, hole=0)
    custom.SetShape(p.PAD_SHAPE_CUSTOM)
    custom.AddPrimitivePoly(p.F_Cu, p.SHAPE_POLY_SET(zone(board, ((0, 0), (1.5, 0), (1.5, 0.4))).Outline()), 0, True)
    pad(part, "2", "SIG", 45, 30, hole=0)
    area = zone(part, ((36, 33), (38, 33), (38, 35), (36, 35)))
    area.SetIsRuleArea(True)
    area.SetLayer(p.F_Cu)
    part.Add(area)
    track("VB", p.F_Cu, (46, 28), (46, 32))  # 0.1 mm from pad 2

    p.ZONE_FILLER(board).Fill(board.Zones())
    p.SaveBoard(out, board)
    names = {layer: board.GetLayerName(layer) for layer in (p.F_Cu, p.In1_Cu, p.In2_Cu, p.B_Cu)}
    print(json.dumps({name: {
        "uuid": v.m_Uuid.AsString(),
        "layers": [n for layer, n in names.items() if v.IsOnLayer(layer)],
        "gone": [n for layer, n in names.items() if v.IsOnLayer(layer) and v.IsBackdrilledOrPostMachined(layer)],
    } for name, v in vias.items()}))


main(*sys.argv[1:])
