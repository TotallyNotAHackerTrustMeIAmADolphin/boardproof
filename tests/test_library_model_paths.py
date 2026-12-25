"""The 3D model paths of the project's library footprints (src/boardproof/library_model_paths.py; GitHub issue 719)."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from kicad_tools.sexp import SExp
from mcp.client.client import Client

from boardproof import footprint_library_update as flu
from boardproof import kicad_cli, library_model_paths as lm, project_check, write_layer
from boardproof.server import build_server
from boardproof.toolsets import project as project_toolset
from tests._fixture_copy import copy_fixture
from tests.test_thermal_via_pad import files, project

try:
    kicad_cli.find_kicad_cli()
except Exception:  # noqa: BLE001
    pytest.skip("kicad-cli is not installed", allow_module_level=True)

WRL = "#VRML V2.0 utf8\nShape { geometry Box { size 2 2 4 } }\n"
GOOD = "${KIPRJMOD}/lib/3d/a.wrl"
DOUBLED = "${KIPRJMOD}/project/lib/3d/a.wrl"
OTHER = "${KIPRJMOD}/lib/3d/b.wrl"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    config = tmp_path / "config" / "10.0"
    config.mkdir(parents=True)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(config.parent))
    for name in ("KIPRJMOD", "KICAD10_3DMODEL_DIR"):
        monkeypatch.delenv(name, raising=False)
    return config


def model(path: str, offset: float = 0.0, turn: float = 0.0, hidden: bool = False) -> SExp:
    def xyz(name: str, *v: float) -> SExp:
        return SExp.list(name, SExp.list("xyz", *(write_layer.number(n) for n in v)))

    out = SExp.list("model", write_layer.string(path), *([SExp.list("hide", write_layer.symbol("yes"))] if hidden else []),
                    xyz("offset", offset, 0, 0), xyz("scale", 1, 1, 2), xyz("rotate", 0, 0, turn))
    return out


def make(tmp_path: Path, library: list[SExp], board: list[SExp] | None = None) -> Path:
    """Project "project" with footprint EP (library and copy U1) carrying these models, and the model files a and b."""
    pcb = project(tmp_path)
    for name in ("a.wrl", "b.wrl"):
        (pcb.parent / "lib" / "3d").mkdir(exist_ok=True)
        put(pcb.parent / "lib" / "3d" / name)
    add(footprint_file(pcb), library)
    root = write_layer.load(pcb)
    for node in root.find_children("footprint"):
        for m in board or []:
            node.append(m)
    write_layer.save(root, pcb)
    return pcb


def put(model_file: Path, text: str = WRL) -> None:
    model_file.write_text(text, encoding="utf-8")


def sub(tmp_path: Path, name: str) -> Path:
    (tmp_path / name).mkdir()
    return tmp_path / name


def add(file: Path, models: list[SExp]) -> None:
    root = write_layer.load(file)
    for m in models:
        root.append(m)
    write_layer.save(root, file)


def footprint_file(pcb: Path) -> Path:
    return pcb.parent / "lib" / "project_parts.pretty" / "EP.kicad_mod"


def propose(pcb: Path, tmp_path: Path, *entries: dict) -> dict:
    return lm.propose_library_model_paths(pcb, [{"footprint": "EP", **e} for e in entries], output_dir=tmp_path / "out")


def confirm(pcb: Path, found: dict) -> dict:
    assert found["status"] == "proposed", found
    result = lm.confirm_library_model_paths(pcb, found["revision_token"])
    assert result["status"] == "written", result
    return result


def texts(file: Path) -> list[str]:
    return [write_layer.serialise(n, compact=True) for n in write_layer.load(file).children]


def saved(result: dict) -> Path:
    return footprint_file(Path(result["output_pcb"]))


def test_check_names_what_does_not_resolve_per_library_and_footprint(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED), model(GOOD), model("${NOBODY}/x.wrl"), model("${KIPRJMOD}/gone.wrl", hidden=True)])
    report = lm.check_libraries(pcb.parent, pcb)
    assert report["status"] == "incomplete" and report["all_resolved"] is False and report["warning"]
    [row] = report["libraries"]
    assert (row["library"], row["footprints"], row["models"], row["hidden_models"]) == ("lib/project_parts.pretty", 1, 3, 1)
    assert [(e["footprint"], e["path"]) for e in row["unresolved"]] == [("EP", DOUBLED)]
    assert [(e["footprint"], e["path"]) for e in row["not_checked"]] == [("EP", "${NOBODY}/x.wrl")] and "NOBODY" in row["not_checked"][0]["reason"]


def test_a_relative_path_is_found_below_the_library_folder(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model("near.wrl")])
    put(footprint_file(pcb).parent / "near.wrl")
    assert lm.check_libraries(pcb.parent, pcb)["all_resolved"] is True


def test_check_without_kicad_cli_finds_nothing(tmp_path: Path, monkeypatch) -> None:
    pcb = make(tmp_path, [model(GOOD)])
    monkeypatch.setattr(lm, "_resolver", lambda *a: (_ for _ in ()).throw(RuntimeError("no kicad-cli")))
    report = lm.check_libraries(pcb.parent, pcb)
    assert report["all_resolved"] is False and report["libraries"][0]["not_checked"][0]["reason"] == "no kicad-cli"


def test_check_names_what_it_could_not_read(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(GOOD)])
    footprint_file(pcb).with_name("broken.kicad_mod").mkdir()  # cannot be read as a file
    footprint_file(pcb).with_name("broken.kicad_mod").joinpath("x").mkdir()
    sub = pcb.parent / "sub"
    (sub / "other.pretty").mkdir(parents=True)
    shutil.copyfile(footprint_file(pcb), sub / "other.pretty" / "EP.kicad_mod")
    write_layer.save_project({}, sub / "sub.kicad_pro")
    report = lm.check_libraries(pcb.parent, pcb)
    assert report["all_resolved"] is False and report["status"] == "incomplete"
    assert report["libraries"][0]["not_checked"][0]["footprint"] == "broken"
    assert [g["library"] for g in report["libraries_not_checked"]] == ["sub/other.pretty"]


def test_a_project_without_a_library_has_no_report(tmp_path: Path) -> None:
    assert lm.check_libraries(tmp_path, tmp_path / "x.kicad_pcb") is None


def test_check_project_reports_the_libraries(tmp_path: Path) -> None:
    sch = Path(project_toolset._project_create(str(tmp_path / "made"), "demo")["schematic_path"])
    pretty = sch.parent / "lib.pretty"
    pretty.mkdir()
    root = SExp.list("footprint", write_layer.string("X"), SExp.list("layer", write_layer.string("F.Cu")))
    root.append(model("${KIPRJMOD}/gone.wrl"))
    write_layer.save(root, pretty / "X.kicad_mod")
    def connectivity(_sheet: str) -> dict:
        return {"status": "ok", "unconnected_pins": [], "no_connect_pins": [], "connection_issues": [], "missing_from_netlist": []}

    result = project_check.check_project(str(sch), None, None, connectivity)
    assert result["library_model_paths"]["libraries"][0]["unresolved"][0]["footprint"] == "X"
    assert result["totals"]["library_model_paths_unresolved"] == 1 and result["no_findings"] is False


def test_correct_the_path_and_nothing_else_changes(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED, offset=1.5, turn=90)], [model(GOOD, offset=1.5, turn=90)])
    before, old = files(pcb.parent), texts(footprint_file(pcb))
    found = propose(pcb, tmp_path, {"path": "lib/3d/a.wrl"})
    [row] = found["models"]
    assert row["action"] == "set" and row["old"]["resolves"] is False and row["new"] == {"path": GOOD, "resolves": True}
    assert (row["offset"], row["scale"], row["rotate"], row["hidden"]) == ([1.5, 0, 0], [1, 1, 2], [0, 0, 90], False)
    assert found["placed_copies"]["EP"] == [{"board": pcb.name, "equal_after": ["U1"]}]  # U1 differs from the library now
    assert files(pcb.parent) == before
    result = confirm(pcb, found)
    assert texts(saved(result)) == [t.replace(DOUBLED, GOOD) for t in old]
    after = files(Path(result["output_pcb"]).parent)
    assert {n for n in before if after.get(n) != before[n]} == {"lib/project_parts.pretty/EP.kicad_mod"} and files(pcb.parent) == before
    assert lm.confirm_library_model_paths(pcb, found["revision_token"])["status"] == "error"


def test_a_hidden_model_stays_hidden(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED, hidden=True)])
    old = texts(footprint_file(pcb))
    result = confirm(pcb, propose(pcb, tmp_path, {"path": GOOD}))
    assert result["models"][0]["hidden"] is True and texts(saved(result)) == [t.replace(DOUBLED, GOOD) for t in old]


def test_copies_that_differ_are_named(tmp_path: Path) -> None:
    """The copy equals the library before the change and not after it."""
    pcb = make(tmp_path, [model(GOOD)], [model(GOOD)])
    found = propose(pcb, tmp_path, {"path": str(pcb.parent / "lib" / "3d" / "b.wrl")})
    assert found["placed_copies"]["EP"] == [{"board": pcb.name, "differ_now": ["U1"]}] and found["models"][0]["new"]["path"] == OTHER
    again = make(sub(tmp_path, "two"), [model(GOOD)], [model(GOOD, offset=2)])
    assert propose(again, tmp_path / "two", {"path": OTHER})["placed_copies"]["EP"] == [{"board": again.name, "differed_before_too": ["U1"]}]


def test_of_several_models_only_the_named_one_changes(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(GOOD, offset=1), model(DOUBLED, offset=2), model(DOUBLED, offset=3)])
    for entry, why in (({"path": OTHER}, "3 models"), ({"path": OTHER, "model": DOUBLED}, "2 models have"),
                       ({"path": OTHER, "model": GOOD, "index": 2}, "is not that model"), ({"path": OTHER, "index": 4}, "is not that model")):
        found = propose(pcb, tmp_path, entry)
        assert found["status"] == "nothing_to_do" and why in found["refused"][0]["reason"], found
    old = texts(footprint_file(pcb))
    result = confirm(pcb, propose(pcb, tmp_path, {"path": OTHER, "index": 3}, {"remove": True, "model": GOOD}))
    first, second, third = [t for t in old if t.startswith("(model")]
    assert [t for t in texts(saved(result)) if t.startswith("(model")] == [second, third.replace(DOUBLED, OTHER)]
    assert [t for t in texts(saved(result)) if not t.startswith("(model")] == [t for t in old if t != first and not t.startswith("(model")]


def test_add_the_first_model_and_remove_the_only_one(tmp_path: Path) -> None:
    pcb = make(tmp_path, [])
    result = confirm(pcb, propose(pcb, tmp_path, {"path": "lib/3d/a.wrl"}))
    [new] = [t for t in texts(saved(result)) if t.startswith("(model")]
    assert new == f'(model "{GOOD}" (offset (xyz 0 0 0)) (scale (xyz 1 1 1)) (rotate (xyz 0 0 0)))'
    other = make(sub(tmp_path, "two"), [model(DOUBLED)])
    found = lm.propose_library_model_paths(other, [{"footprint": "EP", "remove": True}], output_dir=tmp_path / "out2")
    assert found["models"][0]["new"] is None
    assert not [t for t in texts(saved(confirm(other, found))) if t.startswith("(model")]


@pytest.mark.parametrize(("path", "why"), [
    ("lib/3d/gone.wrl", "no file"),
    ("lib/3d/A.wrl", "no file"),
    ("../a.wrl", "without '..'"),
    ("/etc/hostname", "not below the project folder"),
    ("${OTHERDIR}/a.wrl", "without another variable"),  # any variable but KIPRJMOD (the home one trips the ratchet)
    ("lib/3d/empty.wrl", "is empty"),
    ("lib/3d/text.txt", "ending"),
    ("linked/a.wrl", "through a link"),
    ("demo-backups/a.wrl", "leaves out"),
])  # fmt: skip
def test_what_is_refused_changes_nothing(tmp_path: Path, path: str, why: str) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    put(pcb.parent / "lib" / "3d" / "empty.wrl", "")
    put(pcb.parent / "lib" / "3d" / "text.txt", "x")
    (tmp_path / "outside").mkdir()
    put(tmp_path / "outside" / "a.wrl")
    os.symlink(tmp_path / "outside", pcb.parent / "linked")
    (pcb.parent / "demo-backups").mkdir()
    put(pcb.parent / "demo-backups" / "a.wrl")
    before = files(pcb.parent)
    found = propose(pcb, tmp_path, {"path": path})
    assert found["status"] == "nothing_to_do" and why in found["refused"][0]["reason"], found
    assert files(pcb.parent) == before and not (tmp_path / "out").exists()


def test_a_library_outside_or_through_a_link_is_not_written(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    shutil.move(pcb.parent / "lib", tmp_path / "shared")
    os.symlink(tmp_path / "shared", pcb.parent / "lib")
    found = propose(pcb, tmp_path, {"path": GOOD})
    assert found["status"] == "error" and "link" in found["reason"], found


def test_bad_entries(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    for entry in ({}, {"path": GOOD, "remove": True}, {"path": ""}, {"remove": "yes"}, {"path": GOOD, "index": 0}, {"path": GOOD, "offset": 1}):
        assert propose(pcb, tmp_path, entry)["status"] == "error", entry
    found = propose(pcb, tmp_path, {"path": GOOD}, {"path": OTHER})
    assert "another entry" in found["refused"][0]["reason"] and len(found["models"]) == 1


def test_a_model_file_that_goes_away_makes_the_proposal_stale(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    found = propose(pcb, tmp_path, {"path": GOOD})
    (pcb.parent / "lib" / "3d" / "a.wrl").unlink()
    result = lm.confirm_library_model_paths(pcb, found["revision_token"])
    assert result["status"] == "error" and not (tmp_path / "out").exists(), result


@pytest.mark.parametrize("corrupt", ["offset", "node", "path", "model"])
def test_a_write_that_is_not_the_plan_is_caught(tmp_path: Path, monkeypatch, corrupt: str) -> None:
    pcb = make(tmp_path, [model(DOUBLED, offset=1), model(GOOD)])
    found = propose(pcb, tmp_path, {"path": OTHER, "index": 1})
    real = write_layer.save

    def broken(root, path, **kw):
        if Path(path).name == "EP.kicad_mod":
            models = root.find_children("model")
            if corrupt == "offset":
                write_layer.set_number(models[0].find("offset").find("xyz"), 0, 9)
            elif corrupt == "node":
                write_layer.set_string(root, 0, "EPX")
            elif corrupt == "path":
                write_layer.set_string(models[0], 0, GOOD)
            else:
                root.children[:] = [c for c in root.children if c is not models[1]]
        return real(root, path, **kw)

    monkeypatch.setattr(write_layer, "save", broken)
    result = lm.confirm_library_model_paths(pcb, found["revision_token"])
    assert result["ok"] is False and not (tmp_path / "out").exists(), result


def test_the_footprint_update_warns_about_a_library_path_that_does_not_resolve(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)], [model(GOOD)])
    found = flu.propose_library_footprint_update(pcb, output_dir=tmp_path / "out")
    [warning] = found["model_path_warnings"]
    assert warning["reference"] == "U1" and warning["board_paths"] == [GOOD]
    assert (warning["library_paths"][0]["path"], warning["library_paths"][0]["resolves"]) == (DOUBLED, False)
    for library, board in (([model(GOOD)], [model(GOOD, offset=1)]), ([model(OTHER)], [model(GOOD)]), ([model(GOOD)], [model(DOUBLED)])):
        other = make(sub(tmp_path, f"n{len(list(tmp_path.iterdir()))}"), library, board)
        assert "model_path_warnings" not in flu.propose_library_footprint_update(other, output_dir=tmp_path / "out")


def test_through_the_mcp_client(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])

    async def run() -> tuple:
        async with Client(build_server()) as client:
            await client.call_tool("load_toolset", {"name": "library"})
            found = await client.call_tool("propose_library_model_paths", {"pcb_path": str(pcb), "models": [{"footprint": "EP", "path": GOOD}],
                                                                           "output_dir": str(tmp_path / "out")})
            found = found.structured_content or json.loads(found.content[0].text)
            done = await client.call_tool("confirm_library_model_paths", {"pcb_path": str(pcb), "revision_token": found["revision_token"]})
            return found, done.structured_content or json.loads(done.content[0].text)

    found, done = asyncio.run(run())
    assert found["status"] == "proposed" and done["status"] == "written" and done["source_pcb"] == str(pcb), done


def test_a_model_file_with_new_content_makes_the_proposal_stale(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    found = propose(pcb, tmp_path, {"path": GOOD})
    put(pcb.parent / "lib" / "3d" / "a.wrl", WRL + "# another part\n")
    result = lm.confirm_library_model_paths(pcb, found["revision_token"])
    assert result["status"] == "error" and not (tmp_path / "out").exists(), result


@pytest.mark.parametrize("broken", ["kicad_reads", "resolves"])
def test_the_revision_is_checked_by_kicad_and_by_the_resolver(tmp_path: Path, monkeypatch, broken: str) -> None:
    """Only what is read in the new revision is made wrong: the plan from the source stays good."""
    pcb = make(tmp_path, [model(DOUBLED)])
    found = propose(pcb, tmp_path, {"path": GOOD})
    kicad, state = lm._library_as_kicad_reads, lm._state

    def reads(file):
        root = kicad(file)
        if not Path(file).is_relative_to(pcb.parent):
            write_layer.set_number(root.find_children("model")[0].find("offset").find("xyz"), 0, 9)
        return root

    def resolves(resolver, text, library, embedded):
        return state(resolver, text, library, embedded) if Path(library).is_relative_to(pcb.parent) else {"resolves": False, "reason": "gone"}

    monkeypatch.setattr(lm, *(("_library_as_kicad_reads", reads) if broken == "kicad_reads" else ("_state", resolves)))
    result = lm.confirm_library_model_paths(pcb, found["revision_token"])
    assert result["ok"] is False and not (tmp_path / "out").exists(), result


def test_a_model_kicad_reads_differently_is_not_planned(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model("")])
    found = propose(pcb, tmp_path, {"path": GOOD})
    assert found["status"] == "nothing_to_do" and "KiCad reads its models differently" in found["refused"][0]["reason"], found


def test_a_library_of_another_project_folder_is_not_changed(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(DOUBLED)])
    (pcb.parent / "sub").mkdir()
    copy_fixture(footprint_file(pcb).parent, pcb.parent / "sub" / "project_parts.pretty")
    write_layer.save_project({}, pcb.parent / "sub" / "sub.kicad_pro")
    found = lm.propose_library_model_paths(pcb, [{"footprint": "EP", "path": GOOD}], library_dir="sub", output_dir=tmp_path / "out")
    assert found["status"] == "error" and ".kicad_pro" in found["reason"], found


def test_a_project_named_through_a_link_and_an_upper_case_library(tmp_path: Path) -> None:
    pcb = make(tmp_path, [model(GOOD)])
    copy_fixture(footprint_file(pcb).parent, pcb.parent / "UP.PRETTY")
    os.symlink(pcb.parent, tmp_path / "lnk")
    report = lm.check_libraries(tmp_path / "lnk", tmp_path / "lnk" / pcb.name)
    assert [r["library"] for r in report["libraries"]] == ["UP.PRETTY", "lib/project_parts.pretty"]
    assert report["all_resolved"] is True and "libraries_not_checked" not in report, report
