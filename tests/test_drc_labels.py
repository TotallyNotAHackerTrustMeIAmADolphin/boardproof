"""Labels on DRC findings (issue 327): annotations from the raw board by item uuid, never a filter.

Demo cases (KiCad 10.0.7, research note docs/research-drc-net-tie-false-alarms.md): openair-max F2 (a copper
bridge without net_tie_pad_groups) and Q1/Q2 pad 9 (net-less pads); tiny_tapeout NT1 with a VBUS track on its
net-tie bridge (a real short).
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import drc_labels, kicad_cli, raw_geometry, write_layer
from boardproof import verify_board as vb
from boardproof.toolsets import verification

GOLDEN_PCB = Path(__file__).parent / "fixtures" / "golden_attiny1616_board" / "golden_attiny1616_board.kicad_pcb"

# openair-max raw uuids (measured)
F2_PAD = "f1034552-2f2d-4a93-a4b4-9d97dd8a96c8"
F2_BRIDGE = "fdca4e8a-82df-4d5d-ba4e-19180cc76257"
Q1_PAD9 = "3bb1ac73-1987-4a66-a577-9a27a910f050"
Q2_PAD9 = "816c9a34-190e-4e96-af50-a6c8f5dff536"
NT1_BRIDGE = "877201f1-55e4-4a11-abba-5c45fd2dde30"


def _finding(*uuids: str, description: str = "d", items: list[str] | None = None) -> dict:
    texts = items or ["x"] * len(uuids)
    return {"type": "clearance", "severity": "error", "description": description,
            "items": [{"uuid": u, "description": t, "pos": {"x": 0.0, "y": 0.0}} for u, t in zip(uuids, texts, strict=True)]}


def _names(finding: dict) -> list[str]:
    return [lab["label"] for lab in finding["labels"]]


# --- failure paths: never silence, never a changed finding ---------------------------------


def test_unreadable_board_labels_every_finding_unknown_and_keeps_findings(tmp_path: Path) -> None:
    findings = [_finding("a", "b"), _finding("c")]
    before = copy.deepcopy(findings)
    out, error = drc_labels.label_findings(tmp_path / "missing.kicad_pcb", findings)
    assert error and "could not be read" in error
    assert findings == before
    assert [{k: v for k, v in f.items() if k != "labels"} for f in out] == before
    assert all(_names(f) == ["unknown"] for f in out)


def test_labelling_that_raises_per_finding_gives_unknown(monkeypatch) -> None:
    def boom(items, index):
        raise RuntimeError("bad")

    monkeypatch.setattr(drc_labels, "_index", lambda path: {})
    monkeypatch.setattr(drc_labels, "_labels", boom)
    findings = [_finding("a"), _finding("b")]
    out, error = drc_labels.label_findings("any", findings)
    assert "RuntimeError" in error
    assert len(out) == 2 and all(_names(f) == ["unknown"] for f in out)


def test_uuid_not_in_board_is_unknown() -> None:
    out, error = drc_labels.label_findings(GOLDEN_PCB, [_finding("not-a-uuid")])
    assert error is None
    assert _names(out[0]) == ["unknown"]


# --- (c) verify_board: verdict and counts identical with and without labels ----------------


def _report(violations: list) -> dict:
    return {"violations": violations, "unconnected_items": [], "schematic_parity": [], "ignored_checks": []}


@pytest.mark.parametrize("labeller", ["identity", "raising"])
def test_verify_board_verdict_and_counts_do_not_depend_on_labels(monkeypatch, labeller) -> None:
    violations = [_finding("u1"), _finding("u2", description="other"),
                  dict(_finding("u3"), type="silk_overlap", severity="warning")]

    def drc(board, *, refill_zones, schematic_parity):
        return _report(copy.deepcopy(violations))

    labelled = vb.verify_board(GOLDEN_PCB, parity="not_applicable", parity_reason="test", drc=drc)
    if labeller == "identity":
        monkeypatch.setattr(drc_labels, "label_findings", lambda path, findings: (list(findings), None))
    else:
        monkeypatch.setattr(drc_labels, "_index", lambda path: (_ for _ in ()).throw(OSError("x")))
    plain = vb.verify_board(GOLDEN_PCB, parity="not_applicable", parity_reason="test", drc=drc)
    for key in ("verdict", "runs", "unstable", "incomplete_reasons", "unconnected"):
        assert labelled[key] == plain[key]
    assert len(labelled["violations"]) == len(plain["violations"]) == 2
    assert len(labelled["warnings"]) == len(plain["warnings"]) == 1
    strip = [{k: v for k, v in f.items() if k != "labels"} for f in labelled["violations"]]
    assert strip == [{k: v for k, v in f.items() if k != "labels"} for f in plain["violations"]]
    assert all("labels" in f for f in labelled["violations"] + labelled["warnings"])


# --- (b) openair-max, real kicad-cli --------------------------------------------------------


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")
    verification.build(server)
    return server


@pytest.mark.asyncio
async def test_openair_max_labels_and_no_finding_removed(kicad_demo, mcp) -> None:
    board = kicad_demo("openair-max") / "One-Air-Max.kicad_pcb"
    raw = kicad_cli.run_drc(board)["violations"]
    result = await mcp.call_tool("pcb_run_drc", {"pcb_path": str(board)})
    short = json.loads(result.content[0].text)
    out = json.loads(Path(short["full_lists"]["path"]).read_text(encoding="utf-8"))  # issue 852: the answer is cut
    assert out["labels_error"] is None
    assert out["violation_count"] == len(out["violations"]) == len(raw)
    # two kicad-cli runs: the same findings, not always in the same order
    def bag(fs):
        return sorted(json.dumps({k: v for k, v in f.items() if k != "labels"}, sort_keys=True) for f in fs)

    assert bag(out["violations"]) == bag(raw)

    def uuids(f):
        return {i["uuid"] for i in f["items"]}

    f2 = [f for f in out["violations"] if F2_BRIDGE in uuids(f) and f["type"] == "clearance"]
    assert len(f2) == 2 and all("undeclared_bridge" in _names(f) for f in f2)
    pad9 = [f for f in out["violations"] if {Q1_PAD9, Q2_PAD9} & uuids(f) and f["type"] == "clearance"]
    assert len(pad9) == 8 and all("netless_pad" in _names(f) for f in pad9)
    assert not any(lab["label"] == "unknown" for f in out["violations"] for lab in f["labels"])


@pytest.mark.asyncio
async def test_label_never_comes_from_description_text(kicad_demo) -> None:
    """(d): same uuids, swapped or nonsense texts give the same labels; texts naming a net tie give none."""
    board = kicad_demo("openair-max") / "One-Air-Max.kicad_pcb"
    real = _finding(F2_PAD, F2_BRIDGE)
    fake_texts = _finding(F2_PAD, F2_BRIDGE, description="net tie <no net> shorting_items",
                          items=["Polygon [<no net>] von NT1", "Pad 9 [<no net>] von Q1"])
    lying = _finding("aaaa", "bbbb", description="Freiraum", items=["Pad 9 [<no net>] von Q1", "Abschnitt von F2"])
    out, _ = drc_labels.label_findings(board, [real, fake_texts, lying])
    assert out[0]["labels"] == out[1]["labels"] == [{"label": "undeclared_bridge", "footprint": "F2"}]
    assert _names(out[2]) == ["unknown", "unknown"]


# --- (a) tiny_tapeout NT1 -------------------------------------------------------------------


def _tiny_tapeout_with_track(kicad_demo, net: str) -> Path:
    board = kicad_demo("tiny_tapeout") / "tinytapeout-demo.kicad_pcb"
    pcb = write_layer.load_pcb(board)
    # The write layer's frame is offset by (56.5, 53.5) on this board (research note, O2); read back below.
    pcb.add_trace((66.9 - 56.5, 116.4 - 53.5), (67.5 - 56.5, 116.4 - 53.5), width=0.16, layer="F.Cu", net=net)
    write_layer.save_pcb(pcb, board)
    root = write_layer.load(board)
    ends = []
    for seg in (c for c in root.children if not c.is_atom and c.name == "segment"):
        if raw_geometry.net_name(seg, raw_geometry.net_table(root)) == net:
            s, e = seg.find("start").values, seg.find("end").values
            ends.append((round(float(s[0]), 4), round(float(s[1]), 4), round(float(e[0]), 4), round(float(e[1]), 4)))
    assert (66.9, 116.4, 67.5, 116.4) in ends, ends
    return board


def _drc_all_track_errors(board: Path) -> dict:
    # Without --all-track-errors KiCad reports only the first error of the track and hides this short (S8).
    return kicad_cli._run_report(["pcb", "drc"], board, severity_all=True, report_name="drc327.json",
                                 extra_args=("--all-track-errors",), ok_exit_codes=(0,))


def test_tiny_tapeout_vbus_on_nt1_bridge_is_foreign_net(kicad_demo) -> None:
    board = _tiny_tapeout_with_track(kicad_demo, "VBUS")
    raw = _drc_all_track_errors(board)["violations"]
    out, error = drc_labels.label_findings(board, raw)
    assert error is None
    assert len(out) == len(raw)
    assert [{k: v for k, v in f.items() if k != "labels"} for f in out] == raw
    shorts = [f for f in out if f["type"] == "shorting_items" and NT1_BRIDGE in {i["uuid"] for i in f["items"]}]
    assert len(shorts) == 1
    assert {"label": "net_tie_bridge", "net_tie": "foreign_net", "footprint": "NT1", "net": "VBUS"} in shorts[0]["labels"]
    errors = sum(1 for f in raw if f["severity"] == "error")
    assert errors == sum(1 for f in out if f["severity"] == "error")


def test_tiny_tapeout_tied_net_on_nt1_bridge(kicad_demo) -> None:
    """KiCad exempts a tied net (no finding), so a constructed finding checks the touch test: HK_CSB (pad 1) is
    tied, VBUS is foreign."""
    board = _tiny_tapeout_with_track(kicad_demo, "HK_CSB")
    index = drc_labels._index(board)
    hk = next(u for u, e in index.items() if e.get("kind") == "segment" and e["net"] == "HK_CSB")
    vbus = next(u for u, e in index.items() if e.get("kind") == "segment" and e["net"] == "VBUS")
    out, _ = drc_labels.label_findings(board, [_finding(NT1_BRIDGE, hk), _finding(vbus, NT1_BRIDGE)])
    assert out[0]["labels"] == [{"label": "net_tie_bridge", "net_tie": "tied_net", "footprint": "NT1", "net": "HK_CSB"}]
    assert out[1]["labels"] == [{"label": "net_tie_bridge", "net_tie": "foreign_net", "footprint": "NT1", "net": "VBUS"}]


def test_tied_net_needs_a_proven_touch(kicad_demo, monkeypatch) -> None:
    """A grouped pad's net is tied only when that pad is proven to cover the graphic; unproven gives foreign_net."""
    board = _tiny_tapeout_with_track(kicad_demo, "HK_CSB")
    monkeypatch.setattr(drc_labels.rg, "pad_covers", lambda *a: None)
    index = drc_labels._index(board)
    hk = next(u for u, e in index.items() if e.get("kind") == "segment" and e["net"] == "HK_CSB")
    out, _ = drc_labels.label_findings(board, [_finding(NT1_BRIDGE, hk)])
    assert out[0]["labels"] == [{"label": "net_tie_bridge", "net_tie": "foreign_net", "footprint": "NT1", "net": "HK_CSB"}]


def test_undeclared_bridge_needs_a_pad_of_its_own_footprint(kicad_demo) -> None:
    board = kicad_demo("openair-max") / "One-Air-Max.kicad_pcb"
    out, _ = drc_labels.label_findings(board, [_finding(F2_BRIDGE, Q1_PAD9)])
    assert out[0]["labels"] == [{"label": "netless_pad", "footprint": "Q1", "pad": "9"}]


def _tiny_tapeout_tree(kicad_demo, monkeypatch, change) -> tuple[Path, dict]:
    """A tiny_tapeout tree changed in memory only (never on disk), served to the labeller in place of the file."""
    board = kicad_demo("tiny_tapeout") / "tinytapeout-demo.kicad_pcb"
    root = write_layer.load(board)
    nt1 = next(c for c in root.children if not c.is_atom and c.name == "footprint" and raw_geometry.reference_of(c) == "NT1")
    change(root, nt1)
    real_root = raw_geometry._root
    monkeypatch.setattr(drc_labels.rg, "_root", lambda b: real_root(root))
    return board, drc_labels._index(board)


def _segment(index: dict, net: str) -> str:
    return next(u for u, e in index.items() if e.get("kind") == "segment" and e["net"] == net)


def test_touched_pad_outside_every_group_is_not_tied(kicad_demo, monkeypatch) -> None:
    """Review BLOCKS 1: with groups "1" only, pad 2 (MUX_SEL) touches the bridge but ties nothing."""
    board, index = _tiny_tapeout_tree(kicad_demo, monkeypatch,
                                      lambda root, nt1: nt1.find("net_tie_pad_groups").set_value(0, "1"))
    out, _ = drc_labels.label_findings(board, [_finding(NT1_BRIDGE, _segment(index, "MUX_SEL"))])
    assert out[0]["labels"] == [{"label": "net_tie_bridge", "net_tie": "foreign_net", "footprint": "NT1", "net": "MUX_SEL"}]


def test_grouped_pad_without_net_ties_no_netless_item(kicad_demo, monkeypatch) -> None:
    """Review BLOCKS 2: a grouped pad with no net under the bridge never makes a netless item tied."""
    def drop_pad1_net(root, nt1):
        pad1 = next(c for c in nt1.children if not c.is_atom and c.name == "pad" and str(c.children[0].value) == "1")
        assert pad1.remove_child("net")

    board, index = _tiny_tapeout_tree(kicad_demo, monkeypatch, drop_pad1_net)
    other = next(u for u, e in index.items() if e.get("kind") == "pad" and e["net"] == "" and e["footprint"] != "NT1")
    out, _ = drc_labels.label_findings(board, [_finding(NT1_BRIDGE, other)])
    bridge = [lab for lab in out[0]["labels"] if lab["label"] == "net_tie_bridge"]
    assert bridge == [{"label": "net_tie_bridge", "net_tie": "foreign_net", "footprint": "NT1", "net": ""}]


def test_duplicate_uuid_is_unknown(kicad_demo, monkeypatch) -> None:
    def duplicate(root, nt1):
        seg = next(c for c in root.children if not c.is_atom and c.name == "segment")
        next(c for c in seg.children if not c.is_atom and c.name == "uuid").set_value(0, NT1_BRIDGE)

    board, _ = _tiny_tapeout_tree(kicad_demo, monkeypatch, duplicate)
    out, _ = drc_labels.label_findings(board, [_finding(NT1_BRIDGE)])
    assert out[0]["labels"] == [{"label": "unknown", "uuid": NT1_BRIDGE, "reason": "duplicate uuid in the raw board"}]


@pytest.mark.parametrize(("violations", "calls"), [([_finding("u1"), dict(_finding("u2"), severity="warning")], 1),
                                                   ([], 0)])
def test_verify_board_parses_the_raw_board_at_most_once(monkeypatch, violations, calls) -> None:
    seen = []
    real = drc_labels._index
    monkeypatch.setattr(drc_labels, "_index", lambda path: seen.append(path) or real(path))

    def drc(board, *, refill_zones, schematic_parity):
        return _report(copy.deepcopy(violations))

    result = vb.verify_board(GOLDEN_PCB, parity="not_applicable", parity_reason="test", drc=drc)
    assert len(seen) == calls
    assert len(result["violations"]) + len(result["warnings"]) == len(violations)


def test_a_finding_that_is_not_an_object_is_kept() -> None:
    out, _ = drc_labels.label_findings(GOLDEN_PCB, ["odd", _finding("x")])
    assert len(out) == 2 and out[0] == "odd"
