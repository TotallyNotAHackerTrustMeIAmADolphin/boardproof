"""Footprints that share a reference or a uuid outside the placement tools (issue 612): no write goes to one the answer does
not name, and a report tells the two apart with the ``which`` fields of issue 568."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.sexp import parse_string
from mcp.server.mcpserver import MCPServer

from boardproof import board_groups, board_outline, group_edit, group_lock, placement_anchor, write_layer
from boardproof.ipc import adapter
from boardproof.toolsets import copilot, verification
from tests import test_testpoint_placement as tps
from tests.test_board_groups import _group
from tests.test_ipc_kicad11 import _FakeBoard
from tests.test_shared_references import _nodes, _uuid, _with_uuids
from tests.test_collision_sides import _chip
from tests.two_sided_board import board, courtyard, fp, smd


def _one(ref: str, copy: int, at, uid: str | None, copies: int = 2) -> dict:
    return {"reference": ref, "copy": copy, "copies": copies, "uuid": uid, "at_page_mm": list(at)}


# --- live moves (point 1) --------------------------------------------------------------------------------------------


class _Live(_FakeBoard):
    """A live board whose footprints are ``rows``: (reference, x mm, y mm, uuid)."""

    def __init__(self, *rows) -> None:
        super().__init__()
        self.rows = list(rows)
        self.selected: list = []

    def get_footprints(self):
        from kipy.board_types import FootprintInstance
        from kipy.geometry import Vector2

        out = []
        for ref, x, y, uid in self.rows:
            one = FootprintInstance()
            one.reference_field.text.value = ref
            one.position = Vector2.from_xy_mm(x, y)
            one._proto.id.value = uid
            out.append(one)
        return out

    def clear_selection(self):
        self.selected = []

    def add_to_selection(self, items):
        self.selected += items


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch):
    def use(*rows) -> _Live:
        made = _Live(*rows)
        backend = adapter.IpcBackend(SimpleNamespace(board=lambda: made))
        choice = SimpleNamespace(ok=True, backend=backend, annotate=lambda result: result, error=None)
        monkeypatch.setattr(adapter, "resolve_backend", lambda *_a, **_k: choice)
        return made
    copilot._PROPOSALS.clear()
    yield use
    copilot._PROPOSALS.clear()


MOVE = [{"reference": "R1", "x_mm": 5.0, "y_mm": 6.0}]


def test_a_live_move_of_a_shared_reference_is_refused(live) -> None:
    made = live(("R1", 1, 2, _uuid(1)), ("R1", 3, 4, _uuid(2)), ("C1", 7, 8, _uuid(3)))
    for result in (copilot._copilot_propose_moves(MOVE), adapter.IpcBackend(SimpleNamespace(board=lambda: made)).apply_footprint_moves(MOVE, message="m")):
        assert result["status"] == "error" and result["code"] == "ambiguous_reference" and "revision_token" not in result, result
        assert result["which"] == [{"reference": "R1", "copies": 2, "uuid": _uuid(1), "at_page_mm": [1.0, 2.0]},
                                   {"reference": "R1", "copies": 2, "uuid": _uuid(2), "at_page_mm": [3.0, 4.0]}]
    assert made.pushed == []


def test_a_live_move_of_a_footprint_whose_uuid_another_one_has_is_refused(live) -> None:
    made = live(("R1", 1, 2, _uuid(1)), ("C1", 3, 4, _uuid(1)))
    result = adapter.IpcBackend(SimpleNamespace(board=lambda: made)).apply_footprint_moves(MOVE, message="m")
    assert result["code"] == "ambiguous_reference" and "uuid" in result["reason"] and made.pushed == [], result
    assert [w["reference"] for w in result["which"]] == ["R1", "C1"]


def test_live_footprints_without_a_uuid_do_not_count_as_sharing_one(live) -> None:
    made = live(("R1", 1, 2, ""), ("C1", 3, 4, ""))
    assert copilot._copilot_propose_moves(MOVE)["status"] == "proposed" and made.pushed == []


def test_a_live_move_beside_namesakes_goes_on(live) -> None:
    made = live(("R1", 1, 2, _uuid(1)), ("C1", 3, 4, _uuid(2)), ("C1", 5, 6, _uuid(3)), ("", 7, 8, _uuid(4)), ("", 9, 9, _uuid(5)))
    found = copilot._copilot_propose_moves(MOVE)
    assert found["status"] == "proposed" and found["changes"][0]["from"]["x_mm"] == 1.0, found
    assert copilot._copilot_apply_proposal(found["revision_token"])["status"] == "applied" and len(made.pushed) == 1


def test_a_namesake_added_after_the_proposal_makes_it_stale(live) -> None:
    made = live(("R1", 1, 2, _uuid(1)))
    token = copilot._copilot_propose_moves(MOVE)["revision_token"]
    made.rows.append(("R1", 3, 4, _uuid(2)))
    result = copilot._copilot_apply_proposal(token)
    assert result["status"] == "stale" and result["stale_items"][0]["code"] == "ambiguous_reference" and len(result["stale_items"][0]["which"]) == 2, result
    assert made.pushed == []


def test_a_highlight_selects_every_footprint_with_the_reference(live) -> None:
    made = live(("R1", 1, 2, _uuid(1)), ("R1", 3, 4, _uuid(2)), ("C1", 7, 8, _uuid(3)))
    result = adapter.IpcBackend(SimpleNamespace(board=lambda: made)).set_selection(["R1", "X9"])
    assert result["selected_count"] == len(made.selected) == 2 and result["selected"] == ["R1"] and result["not_found"] == ["X9"], result


# --- groups (point 2 and the comment) --------------------------------------------------------------------------------


GROUP = _uuid(90)


def _groups(tmp_path: Path, refs, uuids, *members: int, extra=()) -> Path:
    path = Path(_with_uuids(board(tmp_path / "p" / "b.kicad_pcb", *(_chip(r, 130 + 15 * i) for i, r in enumerate(refs))), *map(_uuid, uuids)))
    root = write_layer.load(path)
    for node in (_group("G", GROUP, [_uuid(m) for m in members]), *extra):
        root.append(node)
    write_layer.save(root, path)
    return path


def _group_calls(path: Path, tmp_path: Path) -> dict[str, dict]:
    return {"move": group_edit.propose_move_group(path, ["G"], 1.0, 1.0, tmp_path / "out"),
            "lock": group_lock.propose_group_lock(path, ["G"], True, tmp_path / "out")}


@pytest.mark.parametrize("refs", [("R1", "R2", "Q1"), ("R1", "R1", "Q1")])
def test_a_group_member_uuid_that_two_footprints_have_is_refused(tmp_path: Path, refs) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, refs, (1, 1, 3), 1, 3)
    before = path.read_bytes()
    for what, result in _group_calls(path, tmp_path).items():
        [row] = result["refused"]
        assert result["revision_token"] is None and row["code"] == "ambiguous_reference" and _uuid(1) in row["reason"], (what, result)
        assert [w["at_page_mm"] for w in row["which"]] == [[130.0, 30.0], [145.0, 30.0]], (what, row)
    assert path.read_bytes() == before


HEX, CAPS = "abcdef00-0000-4000-8000-0000000000a1", "ABCDEF00-0000-4000-8000-0000000000A1"


UNREADABLE = ["hello", "not-a-uuid", HEX[:-1], "abcdef0012", HEX + " "]  # KiCad gives the item a new uuid
READABLE = [HEX, CAPS, "{" + HEX + "}", "1", "12345", "abcdef00", "ABCDEF0", "00000000-0000-0000-0000-000000000000"]  # and keeps the member (measured, 10.0.9)


def _second_holder(tmp_path: Path, how: str, *, grouped: bool = True) -> Path:
    """R1 has the uuid HEX (or the text ``how``), and in one of the forms KiCad reads something else has it too, or R1 has a second one of its own."""
    path = _groups(tmp_path, ("R1", "R2", "Q1"), (1, 2, 3), 3) if grouped else Path(
        _with_uuids(board(tmp_path / "p" / "b.kicad_pcb", _chip("R1", 130), _chip("R2", 145)), _uuid(1), _uuid(2)))
    root = write_layer.load(path)
    r1, r2 = [n for n in root.children if not n.is_atom and n.name == "footprint"][:2]

    def own(node, text: str, keep: bool = False) -> None:
        for old in [] if keep else [c for c in node.children if not c.is_atom and c.name == "uuid"]:
            node.children.remove(old)
        node.children.append(parse_string(text))
    mine = how if how in (*UNREADABLE, *READABLE) else HEX
    own(r1, f'(uuid "{mine}")')
    if how == "group id":
        root.append(parse_string(f'(group "H" (id "{HEX}") (members "{_uuid(2)}"))'))
    if how == "capitals":
        own(r2, f'(uuid "{CAPS}")')
    elif how == "tstamp":
        own(r2, f'(tstamp "{HEX}")')
    elif how == "second":
        own(r2, f'(uuid "{HEX}")', keep=True)
    elif how in ("pad", "property"):
        own(next(c for c in r2.children if not c.is_atom and c.name == how), f'(uuid "{HEX}")')
    elif how == "two of its own":
        own(r1, f'(uuid "{_uuid(7)}")', keep=True)
    if grouped:
        members = next(n for n in root.children if not n.is_atom and n.name == "group").find("members")
        members.children.append(write_layer.string(mine))
    write_layer.save(root, path)
    return path


@pytest.mark.parametrize("how", ["capitals", "tstamp", "second", "pad", "property", "two of its own", "group id", *UNREADABLE])
def test_a_member_whose_uuid_does_not_name_one_item_is_refused_in_every_form(tmp_path: Path, how: str) -> None:
    for name in ("a", "b"):
        (tmp_path / name / "p").mkdir(parents=True)
    path = _second_holder(tmp_path / "a", how)
    rows = {what: result for what, result in _group_calls(path, tmp_path / "a").items()}
    rows["new"] = group_edit.propose_create_group(_second_holder(tmp_path / "b", how, grouped=False), "new", ["R1"], tmp_path / "b" / "out")
    for what, result in rows.items():
        assert result["revision_token"] is None and [r.get("code") for r in result["refused"]] == ["ambiguous_reference"], (what, result)
        assert [w["reference"] for w in result["refused"][0]["which"]] == (
            ["R1"] if how in ("two of its own", "group id", *UNREADABLE) else ["R1", "R2"]), (what, result)


@pytest.mark.parametrize("how", READABLE)
def test_a_member_whose_uuid_names_one_item_is_taken(tmp_path: Path, how: str) -> None:
    (tmp_path / "p").mkdir()
    path = _second_holder(tmp_path, how)
    assert all(r["revision_token"] for r in _group_calls(path, tmp_path).values())
    assert "shared_member_uuids" not in board_groups.list_groups(path)["groups"][0]


def test_uuids_that_are_read_as_one_number_do_not_name_a_member(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("R1", "R2", "Q1"), (1, 2, 3), 3)
    root = write_layer.load(path)
    texts = iter(("5E1234", "6E2345"))
    for node in [n for n in root.children if not n.is_atom and n.name == "footprint"][:2]:
        node.children.remove(next(c for c in node.children if not c.is_atom and c.name == "uuid"))
        node.children.append(parse_string(f"(uuid {next(texts)})"))
    next(n for n in root.children if not n.is_atom and n.name == "group").find("members").children.append(parse_string("(m 5E1234)").children[0])
    write_layer.save(root, path)
    for what, result in _group_calls(path, tmp_path).items():
        assert result["revision_token"] is None and result["refused"], (what, result)


@pytest.mark.parametrize(("texts", "member"), [(('"10"', "1_0"), '"10"'), (("1_0", '"10"'), '"10"'), (('"10"', f'"{_uuid(2)}"'), "1_0"), (("1_0", '"10"'), r'"a\"b"'),
                                               (('"1e3"', "1E3"), '"1e3"'), (("1E3", '"1e3"'), '"1e3"'), (('"12"', f'"{_uuid(2)}"'), "0012")])
def test_a_uuid_that_reads_as_another_number_is_refused(tmp_path: Path, texts, member: str) -> None:
    """An unquoted 1_0 is parsed as the number 10, 1E3 as 1000.0; KiCad gives the first a new uuid and reads the other as it is
    written (measured, 10.0.9)."""
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("R1", "R2", "Q1"), (1, 2, 3), 3)
    root = write_layer.load(path)
    for node, text in zip([n for n in root.children if not n.is_atom and n.name == "footprint"], texts, strict=False):
        node.children.remove(next(c for c in node.children if not c.is_atom and c.name == "uuid"))
        node.children.append(parse_string(f"(uuid {text})"))
    next(n for n in root.children if not n.is_atom and n.name == "group").find("members").children.append(parse_string(f"(m {member})").children[0])
    write_layer.save(root, path)
    assert any(f" {text})" in path.read_text(encoding="utf-8") for text in ("1_0", "1E3", "0012"))
    for what, result in _group_calls(path, tmp_path).items():
        assert result["revision_token"] is None and result["refused"][0]["code"] == "ambiguous_reference", (what, result)
        assert member in ('"10"', '"1e3"') or "another value than their text" in result["refused"][0]["reason"], (what, result)


def test_the_reason_says_why_a_group_is_not_known_by_what_was_given(tmp_path: Path) -> None:
    for name in ("a", "b"):
        (tmp_path / name / "p").mkdir(parents=True)
    path = _groups(tmp_path / "a", ("R1", "R2", "Q1"), (1, 2, 3), 1, extra=[_group("G", _uuid(91), [_uuid(2)])])
    for result in _group_calls(path, tmp_path / "a").values():
        assert "use a uuid" in result["refused"][0]["reason"], result
    path = _groups(tmp_path / "b", ("R1", "R2", "Q1"), (1, 2, 3), 1)
    root = write_layer.load(path)
    next(n for n in root.children if not n.is_atom and n.name == "group").children.append(parse_string(f'(uuid "{_uuid(92)}")'))
    write_layer.save(root, path)
    for result in _group_calls(path, tmp_path / "b").values():
        assert result["revision_token"] is None and "several" in result["refused"][0]["reason"], result


def test_a_group_whose_member_has_no_reference_is_not_moved(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("", "R2", "Q1"), (1, 2, 3), 1)
    result = group_edit.propose_move_group(path, ["G"], 1.0, 1.0, tmp_path / "out")
    assert result["revision_token"] is None and "empty reference" in result["refused"][0]["reason"], result


def test_a_group_lock_says_which_namesake_it_locks(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("R1", "R1", "Q1"), (1, 2, 3), 2, 3)
    found = group_lock.propose_group_lock(path, ["G"], True, tmp_path / "out")
    [row] = found["groups"]
    assert row["footprints"] == ["Q1", "R1"] and row["which"] == [_one("R1", 2, (145.0, 30.0), _uuid(2))], found
    done = group_lock.confirm_group_lock(path, found["revision_token"])
    assert done["status"] == "locked", done
    assert [placement_anchor.is_locked(n) for n in _nodes(done["output_pcb"])] == [False, True, True]


def test_a_group_move_of_a_shared_reference_says_which(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("R1", "R1", "Q1"), (1, 2, 3), 2, 3)
    [row] = group_edit.propose_move_group(path, ["G"], 1.0, 1.0, tmp_path / "out")["refused"]
    assert row["code"] == "ambiguous_reference" and row["which"] == [_one("R1", 2, (145.0, 30.0), _uuid(2))], row


def test_a_member_zone_that_shares_its_uuid_is_not_moved(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    zones = [parse_string(tps.pour("GND", layer).replace(tps.uid(f"zoneGND{layer}"), _uuid(50))) for layer in ("F.Cu", "B.Cu")]
    path = _groups(tmp_path, ("R1", "R2", "Q1"), (1, 2, 3), 1, 50, extra=zones)
    [row] = group_edit.propose_move_group(path, ["G"], 1.0, 1.0, tmp_path / "out")["refused"]
    assert row["code"] == "ambiguous_reference" and "zone, zone" in row["reason"] and row["which"] == [], row


@pytest.mark.parametrize(("uids", "token"), [((GROUP, GROUP), "uuid"), ((HEX, CAPS), "uuid"), ((GROUP, GROUP), "id")])
def test_two_groups_with_one_uuid_are_refused(tmp_path: Path, uids, token: str) -> None:
    (tmp_path / "p").mkdir()
    path = _groups(tmp_path, ("R1", "R2", "Q1"), (1, 2, 3), 1, extra=[parse_string(f'(group "H" ({token} "{uids[1]}") (members "{_uuid(2)}"))')])
    root = write_layer.load(path)
    next(n for n in root.children if not n.is_atom and n.name == "group").find("uuid").children[0] = write_layer.string(uids[0])
    write_layer.save(root, path)
    for what, result in _group_calls(path, tmp_path).items():
        assert result["revision_token"] is None and "uuid" in result["refused"][0]["reason"], (what, result)


@pytest.mark.parametrize(("refs", "uuids"), [(("R1", "R2"), (1, 1)), (("R1", "R1"), (1, 2))])
def test_a_new_group_does_not_take_a_footprint_that_cannot_be_told_apart(tmp_path: Path, refs, uuids) -> None:
    (tmp_path / "p").mkdir()
    path = _with_uuids(board(tmp_path / "p" / "b.kicad_pcb", _chip(refs[0], 130), _chip(refs[1], 145)), *map(_uuid, uuids))
    result = group_edit.propose_create_group(path, "new", ["R1"], tmp_path / "out")
    [row] = result["refused"]
    assert result["revision_token"] is None and row["code"] == "ambiguous_reference", result
    assert [w["at_page_mm"] for w in row["which"]] == [[130.0, 30.0], [145.0, 30.0]]


def test_the_group_list_tells_namesakes_apart(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    [row] = board_groups.list_groups(_groups(tmp_path, ("R1", "R1", "Q1"), (1, 2, 3), 2, 3))["groups"]
    assert row["footprints"] == ["Q1", "R1"] and row["which"] == [_one("R1", 2, (145.0, 30.0), _uuid(2))], row
    (tmp_path / "s" / "p").mkdir(parents=True)
    [row] = board_groups.list_groups(_groups(tmp_path / "s", ("R1", "R1", "Q1"), (1, 1, 3), 1, 3))["groups"]
    assert row["shared_member_uuids"][0]["which"] == [_one("R1", 1, (130.0, 30.0), _uuid(1)), _one("R1", 2, (145.0, 30.0), _uuid(1))], row


# --- mounting holes (point 3): struck off, the plan refuses a reference the board has ----------------------------------


def test_a_mounting_hole_never_meets_a_footprint_with_its_reference(tmp_path: Path) -> None:
    (tmp_path / "p").mkdir()
    path = board(tmp_path / "p" / "b.kicad_pcb", _chip("H1", 130, 80), _chip("R1", 150, 80), _chip("R1", 170, 80))
    outline = {"x": 100.0, "y": 55.0, "width": 100.0, "height": 100.0}
    hole = {"x": 120.0, "y": 100.0, "keepout_radius_mm": 5.0}
    refused = board_outline.propose_board_outline(path, outline, [{"reference": "H1", **hole}], output_dir=tmp_path / "out")
    assert refused["revision_token"] is None and "already used on the board" in json.dumps(refused), refused
    assert board_outline.propose_board_outline(path, outline, [{"reference": "H2", **hole}], output_dir=tmp_path / "out")["revision_token"]


# --- the collision reports (points 4 and 5) ------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def tools() -> dict:
    server = MCPServer("test")
    verification.build(server)
    return {n: t.fn for n, t in server._tool_manager._tools.items()}


def _pads(ref: str, x: float, y: float = 80.0) -> str:
    return fp(ref, "F", x, y, smd(0, 0, 2.0, 2.0), courtyard("F", (-1.5, -1.5, 1.5, 1.5)))


@pytest.mark.parametrize("ref", ["R1", ""])
@pytest.mark.parametrize(("name", "listed"), [("pcb_check_collisions", "collisions"), ("pcb_check_placement", "violations")])
def test_a_finding_names_the_namesakes(tmp_path: Path, tools: dict, name: str, listed: str, ref: str) -> None:
    path = _with_uuids(board(tmp_path / "b.kicad_pcb", _pads(ref, 130), _pads(ref, 160), _pads(ref, 132), _pads("Q1", 162)), *map(_uuid, (1, 2, 2, 4)))
    out = tools[name](path, detail=True)
    yards = [f for f in out[listed] if f["type"] == "courtyard_overlap"]
    first, second, third = _one(ref, 1, (130.0, 80.0), _uuid(1), 3), _one(ref, 2, (160.0, 80.0), _uuid(2), 3), _one(ref, 3, (132.0, 80.0), _uuid(2), 3)
    assert sorted((f["components"], [w["copy"] for w in f["which"]]) for f in yards) == sorted([([ref, ref], [1, 3]), ([ref, "Q1"], [2])]), yards
    assert next(f for f in yards if f["components"] == [ref, ref])["which"] == [first, third]
    groups = [g for g in out["groups"] if g["type"] == "courtyard_overlap"]
    assert sorted([w["copy"] for w in g["which"]] for g in groups) == [[1, 3], [2]] and [g["count"] for g in groups] == [1, 1], groups
    assert next(g for g in groups if len(g["which"]) == 1)["which"] == [second]
    json.dumps(out)
    assert all(type(c) is str for f in out[listed] for c in f["components"])


def test_pairs_of_namesakes_are_groups_of_their_own(tmp_path: Path, tools: dict) -> None:
    path = board(tmp_path / "b.kicad_pcb", _pads("R1", 130), _pads("Q1", 132), _pads("R1", 160), _pads("Q1", 162))
    groups = [g for g in tools["pcb_check_collisions"](path)["groups"] if g["type"] == "courtyard_overlap"]
    assert [(g["components"], g["count"], [(w["reference"], w["copy"]) for w in g["which"]]) for g in groups] == [
        (["Q1", "R1"], 1, [("Q1", 1), ("R1", 1)]), (["Q1", "R1"], 1, [("Q1", 2), ("R1", 2)])], groups


def test_a_board_without_repeated_references_has_no_which(tmp_path: Path, tools: dict) -> None:
    path = board(tmp_path / "b.kicad_pcb", _pads("R1", 130), _pads("Q1", 132), _pads("", 134))
    out = tools["pcb_check_collisions"](path)
    assert out["collision_count"] and "which" not in json.dumps(out)


def _silk(ref: str, x: float) -> str:
    return fp(ref, "F", x, 80.0, smd(0, 0), '(fp_line (start -3 0) (end 3 0) (stroke (width 0.2) (type solid)) (layer "F.SilkS"))')


def test_silk_and_copper_findings_name_the_namesake(tmp_path: Path, tools: dict) -> None:
    path = board(tmp_path / "b.kicad_pcb", _silk("R1", 160), _silk("R1", 162), _silk("R1", placement_anchor.outline_rect(
        write_layer.load(Path(board(tmp_path / "o.kicad_pcb"))))[0].box[0]))
    out = tools["pcb_check_collisions"](path)
    lines = [o for o in out["silk_overlaps"]["overlaps"] if not o["over_approximated"]]
    assert [[w["copy"] for w in o["which"]] for o in lines] == [[1, 2]], out["silk_overlaps"]
    assert {f["which"][0]["copy"] for f in out["silk_edge"]["findings"]} == {3}, out["silk_edge"]
    assert [f["which"][0]["copy"] for f in out["copper_edge"]["findings"]] == [3], out["copper_edge"]


def test_silk_that_is_not_checked_names_the_namesake(tmp_path: Path, tools: dict) -> None:
    curve = '(fp_curve (pts (xy 0 0) (xy 1 1) (xy 2 1) (xy 3 0)) (stroke (width 0.2) (type solid)) (layer "F.SilkS"))'
    path = board(tmp_path / "b.kicad_pcb", _pads("R1", 130), fp("R1", "F", 160, 80, smd(0, 0), curve))
    rows = [r for r in tools["pcb_check_collisions"](path)["silk_overlaps"]["not_checked"] if r["kind"] == "fp_curve"]
    assert [[w["copy"] for w in r["which"]] for r in rows] == [[2]], rows


def test_a_proposed_place_for_a_shared_reference_is_refused(tmp_path: Path, tools: dict) -> None:
    path = _with_uuids(board(tmp_path / "b.kicad_pcb", _pads("R1", 130), _pads("R1", 160), _pads("Q1", 150)), *map(_uuid, (1, 2, 3)))
    check = tools["pcb_validate_proposed_placements"]
    out = check(path, {"R1": [30.0, 30.0, 0.0], "Q1": [50.0, 50.0, 0.0]})
    assert out["status"] == "error" and out["code"] == "ambiguous_reference" and "is_valid" not in out, out
    assert out["which"] == [_one("R1", 1, (130.0, 80.0), _uuid(1)), _one("R1", 2, (160.0, 80.0), _uuid(2))]
    x0, y0 = placement_anchor.outline_rect(write_layer.load(Path(path)))[0].origin
    out = check(path, {"Q1": [160.0 - x0, 81.0 - y0, 0.0]})
    assert out["is_valid"] is False and out["collisions"] and all(c["which"] == [_one("R1", 2, (160.0, 80.0), _uuid(2))] for c in out["collisions"]), out


def test_a_proposed_place_for_a_reference_the_board_does_not_have_is_refused(tmp_path: Path, tools: dict) -> None:
    path = board(tmp_path / "b.kicad_pcb", _pads("R1", 130), _pads("Q1", 150))
    check = tools["pcb_validate_proposed_placements"]
    out = check(path, {"Q1": [50.0, 50.0, 0.0], "R9": [30.0, 30.0, 0.0], "C7": [20.0, 30.0, 0.0]})
    assert out["status"] == "error" and out["code"] == "unknown_reference" and "['C7', 'R9']" in out["reason"] and "is_valid" not in out, out
    assert check(path, {"Q1": [50.0, 50.0, 0.0]})["is_valid"] is True


def test_the_nets_of_a_namesake_do_not_decide_whether_a_rule_may_change_a_finding(tmp_path: Path, tools: dict) -> None:
    """A rule for net HV may change the finding of the R1 on HV, not that of the R1 on LV."""
    nets = '(net 1 "HV")', '(net 2 "LV")'

    def part(ref: str, x: float, net: int, name: str) -> str:
        return _pads(ref, x).replace('"F.Cu" "F.Mask")', f'"F.Cu" "F.Mask") (net {net} "{name}")', 1)
    path = Path(board(tmp_path / "b.kicad_pcb", part("R1", 130, 1, "HV"), part("Q1", 132, 2, "LV"), part("R1", 160, 2, "LV"), part("Q2", 162, 2, "LV")))
    root = write_layer.load(path)
    at = next(i for i, n in enumerate(root.children) if not n.is_atom and n.name == "footprint")
    for text in nets:
        root.children.insert(at, parse_string(text))
    write_layer.save(root, path)
    write_layer.save_project({"net_settings": {"classes": [{"name": "Default", "clearance": 0.2}]}}, path.with_suffix(".kicad_pro"))
    write_layer.save_bytes(b"(version 1)\n(rule hv (condition \"A.NetName == 'HV'\") (constraint clearance (min 0.1mm)))\n", path.with_suffix(".kicad_dru"),
                           verify=lambda _p: None)
    out = tools["pcb_check_collisions"](str(path), detail=True)
    assert {tuple(f["components"]) for f in out["rule_dependent"]} == {("R1", "Q1")}, out["rule_dependent"]
    assert all(f["which"][0]["copy"] == 1 for f in out["rule_dependent"])
    assert ("R1", "Q2") in {tuple(f["components"]) for f in out["collisions"] if f["type"] == "pad_clearance"}, out["collisions"]
    placed = tools["pcb_check_placement"](str(path), detail=True)["rule_dependent"]
    assert placed and all(f["which"][0]["copy"] == 1 for f in placed), placed
    proposed = tools["pcb_validate_proposed_placements"](str(path), {"Q2": [80.0, 80.0, 0.0]})["rule_dependent"]
    assert proposed and all(c["which"][0]["copy"] == 1 for c in proposed), proposed


# --- test points (point 6) -------------------------------------------------------------------------------------------------


def test_a_test_point_found_by_its_net_is_named(tmp_path: Path) -> None:
    second = tps.tp("TP2", "SIG", (145, 94)).replace('"TP2"', '"TP1"')
    pcb = tps.board(tmp_path, tps.tp("TP1", "OTHER"), second, tps.SIGNAL)
    found = tps.propose(pcb, tmp_path, nets=["SIG"])
    [move] = found["moves"]
    assert move["which"] == [_one("TP1", 2, (145.0, 94.0), tps.uid("TP2"))], move
    everyone = tps.propose(pcb, tmp_path)
    [stays] = everyone["without_room"]
    assert [(w["copy"], w["uuid"]) for w in stays["which"]] == [(1, tps.uid("TP1"))], stays
    [named] = tps.propose(pcb, tmp_path, testpoints=["TP1"])["refused"]
    assert named["code"] == "ambiguous_reference" and [w["copy"] for w in named["which"]] == [1, 2], named
    plain = tps.propose(tps.board(tmp_path / "plain", tps.tp("TP1", "SIG"), tps.SIGNAL), tmp_path / "plain")
    assert "which" not in json.dumps(plain), plain


def test_every_kind_of_test_point_row_says_which(tmp_path: Path) -> None:
    def twin(net: str, at, **kw) -> str:
        return tps.tp("TP2", net, at, **kw).replace('"TP2"', '"TP1"')
    first, on, tight = tps.tp("TP1", "OTHER"), (145, 80), tps.keepout((144, 79, 146, 81))
    cases = {"already_on_net_copper": [twin("SIG", on)], "without_room": [twin("SIG", on), tight], "refused": [twin("SIG", (145, 94), locked=True)]}
    for listed, extra in cases.items():
        found = tps.propose(tps.board(tmp_path / listed, first, *extra, tps.seg("SIG", (138, 80), on)), tmp_path / listed, nets=["SIG"])
        assert [[w["uuid"] for w in r["which"]] for r in found[listed]] == [[tps.uid("TP2")]], (listed, found)
