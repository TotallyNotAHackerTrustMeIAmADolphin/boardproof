"""3D model paths that do not resolve (GitHub issue 648): ``model_paths.check_board`` and the tools that report it.

Reference: ``kicad-cli pcb render`` 10.0.9. The last test renders and pins what KiCad does with a path that does not
resolve; the table in the issue holds the other measured cases.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from boardproof import kicad_cli, model_paths, part_adoption, project_check, write_layer
from kicad_tools.schema.pcb import PCB
from kicad_tools.sexp import SExp

try:
    kicad_cli.find_kicad_cli()
except Exception:  # noqa: BLE001
    pytest.skip("kicad-cli is not installed", allow_module_level=True)

WRL = "#VRML V2.0 utf8\nShape { geometry Box { size 2 2 4 } }\n"
STEP = Path("/usr/share/kicad/demos/stickhub/3dmodels/APHB1608.step")


@pytest.fixture
def home(tmp_path, monkeypatch) -> Path:
    """A KiCad settings folder of the test's own, and no path variable in the environment."""
    config = tmp_path / "config" / "10.0"
    config.mkdir(parents=True)
    monkeypatch.setenv("KICAD_CONFIG_HOME", str(config.parent))
    for name in ("KIPRJMOD", "KICAD10_3DMODEL_DIR", "KICAD6_3DMODEL_DIR", "KISYS3DMOD", "KICAD10_3RD_PARTY"):
        monkeypatch.delenv(name, raising=False)
    return config


def _settings(home: Path, **variables: str) -> None:
    (home / "kicad_common.json").write_text(json.dumps({"environment": {"vars": variables}}), encoding="utf-8")


def _project(tmp_path: Path, models: dict[str, list[str]], files: dict[str, str] | None = None, *, tail=(), board_tail=()) -> Path:
    """A board whose footprint ``Lib:X`` with reference ``ref`` carries the model paths ``models[ref]``."""
    folder = tmp_path / "project"
    folder.mkdir()
    for name, text in (files or {}).items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")
    board = PCB.create(width=30, height=30, center=False)
    for ref, paths in models.items():
        footprint = SExp.list("footprint", "Lib:X", SExp.list("layer", "F.Cu"), SExp.list("at", 15, 15),
                              SExp.list("property", "Reference", ref, SExp.list("at", 0, 0, 0), SExp.list("layer", "F.SilkS")))
        for path in paths:
            footprint.append(SExp.list("model", path, *(SExp.list(k, SExp.list("xyz", v, v, v)) for k, v in (("offset", 0), ("scale", 1), ("rotate", 0)))))
        for node in tail:
            footprint.append(node)
        board._sexp.append(footprint)
    for node in board_tail:
        board._sexp.append(node)
    target = folder / "demo.kicad_pcb"
    write_layer.save_pcb(board, target)
    return target


def _kinds(report: dict) -> dict[str, tuple[str, str]]:
    return {e["path"]: (kind, e["reason"]) for kind in ("unresolved", "not_checked", "may_be_replaced") for e in report[kind]}


def test_each_form_of_path_is_resolved_as_kicad_does(tmp_path, home, monkeypatch) -> None:
    lib = tmp_path / "models3d"
    for name in ("L.3dshapes/m.wrl", "legacy.wrl"):
        (lib / name).parent.mkdir(parents=True, exist_ok=True)
        (lib / name).write_text(WRL)
    _settings(home, KICAD10_3DMODEL_DIR=str(lib), MINE=str(lib), KICAD_PTEMPLATES=str(lib), PROJECTNAME=str(lib), RELATIVE="project",
              WEB="x://y", **{"MY-LIB": str(lib)})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("FROM_ENV", str(lib))
    good = ["${KIPRJMOD}/a/m.wrl", "$(KIPRJMOD)\\a\\m.wrl", "a/m.wrl", "/a/m.wrl", str(lib / "legacy.wrl"), "${KICAD10_3DMODEL_DIR}/L.3dshapes/m.wrl",
            "${KICAD6_3DMODEL_DIR}/L.3dshapes/m.wrl", "${KISYS3DMOD}/L.3dshapes/m.wrl", "${MINE}/legacy.wrl", "${FROM_ENV}/legacy.wrl",
            "L.3dshapes/m.wrl", "MINE:legacy.wrl", ":KICAD10_3DMODEL_DIR:legacy.wrl", "in_library.wrl"]
    bad = {
        "${KIPRJMOD}/gone.step": ("unresolved", "no such file"),
        "/gone/m.step": ("unresolved", "no such file"),
        "gone.step": ("unresolved", "footprint's library folder"),
        "C:\\models\\m.step": ("unresolved", "Windows"),
        "MINE:gone.step": ("unresolved", "under the folder of that name"),
        "${KIPRJMOD}/empty.wrl": ("unresolved", "is empty"),
        "${NOBODY}/a/m.wrl": ("not_checked", "NOBODY is not set"),
        "NOBODY:m.wrl": ("not_checked", "NOBODY"),
        "${KICAD10_3RD_PARTY}/m.wrl": ("not_checked", "KICAD10_3RD_PARTY is not set"),
        "${KICAD_3DMODEL_DIR}/L.3dshapes/m.wrl": ("not_checked", "KICAD_3DMODEL_DIR is not set"),
        "${KIPRJMOD/a/m.wrl": ("not_checked", "a form this check does not read"),
        "${TEXT}/a/m.wrl": ("not_checked", "text variable"),
        "${MY-LIB}/legacy.wrl": ("not_checked", "not 'MY-LIB'"),
        "MY-LIB:legacy.wrl": ("not_checked", "not 'MY-LIB'"),
        "${PROJECTNAME}/legacy.wrl": ("not_checked", "from the project itself"),
        "KICAD_PTEMPLATES:legacy.wrl": ("not_checked", "does not look for models"),
        "WEB:legacy.wrl": ("not_checked", "does not look for models"),
        "FROM_ENV:legacy.wrl": ("not_checked", "not a path variable of KiCad's settings"),
        "${RELATIVE}/a/m.wrl": ("not_checked", "absolute path"),
        "${KIPRJMOD}/odd.Step": ("not_checked", "ending"),
        "${KIPRJMOD}/odd.STEP.GZ": ("not_checked", "ending"),
        "${A:B}/legacy.wrl": ("not_checked", "which KiCad may read otherwise"),
    }
    table = '(fp_lib_table\n  (version 7)\n  (lib (name "Lib")(type "KiCad")(uri "${KIPRJMOD}/Lib.pretty")(options "")(descr ""))\n)\n'
    board = _project(tmp_path, {"U1": good, "U2": list(bad), "U3": ["${KIPRJMOD}/gone.step"]}, {
        "a/m.wrl": WRL, "empty.wrl": "", "odd.Step": "x", "odd.STEP.GZ": "x", "old/empty.step": "x", "Lib.pretty/in_library.wrl": WRL, "fp-lib-table": table})
    write_layer.save_project({"text_variables": {"TEXT": str(board.parent)}}, board.with_suffix(".kicad_pro"))
    before = {f: f.read_bytes() for f in board.parent.rglob("*") if f.is_file()}

    report = model_paths.check_board(board)

    found = _kinds(report)
    assert set(found) == set(bad), report
    for path, (kind, reason) in bad.items():
        assert found[path][0] == kind and reason in found[path][1], (path, found[path])
    gone = next(e for e in report["unresolved"] if e["path"] == "${KIPRJMOD}/gone.step")
    assert gone["footprints"] == ["U2", "U3"]
    assert (report["status"], report["all_resolved"], report["models"]) == ("incomplete", False, len(good) + len(bad) + 1)
    assert f"{len(bad) + 1} of its {len(good) + len(bad) + 1}" in report["warning"] and "not reliable" in report["warning"]
    assert {f: f.read_bytes() for f in board.parent.rglob("*") if f.is_file()} == before


def test_kicads_own_model_folder_that_is_not_installed_is_not_checked(tmp_path, home, monkeypatch) -> None:
    monkeypatch.setattr(model_paths.os.path, "isdir", lambda _p: False)
    report = model_paths.check_board(_project(tmp_path, {"U1": ["${KICAD8_3DMODEL_DIR}/L.3dshapes/m.step"]}))
    assert "3D models installed" in _kinds(report)["${KICAD8_3DMODEL_DIR}/L.3dshapes/m.step"][1]


def test_a_file_only_in_the_working_directory_is_not_checked(tmp_path, home, monkeypatch) -> None:
    (tmp_path / "cwd").mkdir()
    (tmp_path / "cwd" / "m.wrl").write_text(WRL)
    monkeypatch.chdir(tmp_path / "cwd")
    report = model_paths.check_board(_project(tmp_path, {"U1": ["m.wrl"]}, {"m.wrl": WRL}))
    assert _kinds(report)["m.wrl"][0] == "not_checked" and "working directory" in _kinds(report)["m.wrl"][1]


def test_an_embedded_model_needs_its_data(tmp_path, home) -> None:
    def table(name: str, *data: SExp) -> SExp:
        return SExp.list("embedded_files", SExp.list("file", SExp.list("name", name), SExp.list("type", SExp.atom("model")), *data))

    model = "kicad-embed://{}"
    root = SExp.list("kicad_pcb", table("board.step", SExp.list("data", "x")))
    assert model_paths._embedded(root) == {"board.step"}
    assert model_paths._embedded(SExp.list("footprint", "Lib:X", table("stub.step"))) == set()
    board = _project(tmp_path, {"U1": [model.format("stub.step")]}, tail=[table("stub.step")])
    report = model_paths.check_board(board)
    assert _kinds(report)[model.format("stub.step")][0] == "unresolved"
    resolver = model_paths._Models(board, {"board.step"})
    resolver.find(model.format("board.step"), "", set())
    resolver.find(model.format("own.step"), "", {"own.step"})
    with pytest.raises(model_paths.Unproven, match="ending"):
        resolver.find(model.format("own.Step"), "", {"own.Step"})


def test_a_hidden_model_is_counted_and_not_listed() -> None:
    shown, false, hidden, bare = (SExp.list("model", "x.step", *more) for more in (
        [SExp.list("hide", SExp.atom("no"))], [SExp.list("hide", SExp.atom("false"))], [SExp.list("hide", SExp.atom("yes"))], [SExp.atom("hide")]))
    assert [model_paths._hidden(m) for m in (shown, false, hidden, bare)] == [False, False, True, True]


def test_a_board_that_cannot_be_read_never_has_all_paths_resolved(tmp_path, home) -> None:
    report = model_paths.check_board(tmp_path / "absent.kicad_pcb")
    assert (report["status"], report["all_resolved"]) == ("incomplete", False) and "not reliable" in report["warning"]


def test_without_kicad_cli_nothing_is_resolved(tmp_path, home, monkeypatch) -> None:
    board = _project(tmp_path, {"U1": ["${KIPRJMOD}/m.wrl"]}, {"m.wrl": WRL})
    clean = model_paths.check_board(board)
    assert (clean["status"], clean["all_resolved"]) == ("ok", True) and "warning" not in clean
    monkeypatch.setattr(model_paths._Models, "_version", lambda self: "11.0.0")
    report = model_paths.check_board(board)
    assert report["all_resolved"] is False and "not reliable" in report["warning"]
    assert report["not_checked_count"] == 1 and "KiCad 10 only" in report["not_checked"][0]["reason"]


def test_check_project_reports_the_paths_of_the_projects_board(tmp_path, home) -> None:
    from boardproof.toolsets import project as project_toolset

    sch = Path(project_toolset._project_create(str(tmp_path / "made"), "demo")["schematic_path"])

    def connectivity(_sheet: str) -> dict:
        return {"status": "ok", "unconnected_pins": [], "no_connect_pins": [], "connection_issues": [], "missing_from_netlist": []}

    sch.with_suffix(".kicad_pcb").unlink(missing_ok=True)
    without = project_check.check_project(str(sch), None, None, connectivity)
    assert "model_paths" not in without and without["no_findings"] is True

    shutil.copyfile(_project(tmp_path, {"U1": ["${KIPRJMOD}/libraries/m.wrl"]}), sch.with_suffix(".kicad_pcb"))
    result = project_check.check_project(str(sch), None, None, connectivity)
    assert (result["status"], result["covered"], result["no_findings"]) == ("ok", True, False)
    assert result["totals"]["model_paths_unresolved"] == 1 and result["totals"]["model_paths_not_checked"] == 0
    assert result["model_paths"]["unresolved"][0]["footprints"] == ["U1"] and "not reliable" in result["model_paths"]["warning"]


@pytest.mark.parametrize("kind", ["may_be_replaced", "unresolved", "not_checked"])
def test_the_side_view_of_a_part_is_not_rendered_with_a_path_that_is_not_resolved(tmp_path, home, monkeypatch, kind) -> None:
    project = _project(tmp_path, {}).parent
    file = project / "X.kicad_mod"
    monkeypatch.setattr(part_adoption.write_layer, "load", lambda _p: SExp.list("footprint", "X", SExp.list("layer", "F.Cu")))
    monkeypatch.setattr(part_adoption, "_scratch_board", lambda *_a, **_k: (tmp_path / "scratch.kicad_pcb", 1.6))
    monkeypatch.setattr(model_paths, "check_board", lambda *_a: {"all_resolved": False, kind: [{"path": "p", "reason": "no such file"}]})

    def render(*_args) -> dict:
        raise AssertionError("rendered")

    check, evidence = part_adoption._render_check(project, "C1", file, render)
    assert check["status"] == "incomplete" and "no such file" in check["detail"] and evidence["model_paths"]["all_resolved"] is False


@pytest.mark.skipif(not STEP.is_file(), reason="KiCad's demos are not installed")
def test_kicad_draws_a_step_of_the_same_name_for_a_missing_wrl_and_the_report_names_it(tmp_path, home) -> None:
    board = _project(tmp_path, {"U1": ["${KIPRJMOD}/libraries/My-Part.wrl"], "U2": ["${KIPRJMOD}/libraries/my_part.step"]})
    empty = tmp_path / "empty.png"
    assert part_adoption.kicad_cli_render(board, empty, "front") == {"status": "ok"}
    other = board.parent / "old" / "MY_PART.STEP"
    other.parent.mkdir()
    shutil.copyfile(STEP, other)
    drawn = tmp_path / "drawn.png"
    assert part_adoption.kicad_cli_render(board, drawn, "front") == {"status": "ok"}
    assert part_adoption._silhouette(drawn)[0] < part_adoption._silhouette(empty)[0]

    report = model_paths.check_board(board)
    assert [e["path"] for e in report["unresolved"]] == ["${KIPRJMOD}/libraries/my_part.step"]  # left out, never replaced
    (entry,) = report["may_be_replaced"]
    assert (entry["path"], entry["state"], entry["files"]) == ("${KIPRJMOD}/libraries/My-Part.wrl", "unresolved", [str(other)])
    assert (report["all_resolved"], entry["footprints"]) == (False, ["U1"])


def test_more_than_one_replacement_is_not_known_and_a_folder_of_the_same_name_wins(tmp_path, home) -> None:
    paths = ["${KIPRJMOD}/gone/s.wrl", "${NOBODY}/B/s.wrl"]
    board = _project(tmp_path, {"U1": paths}, {"A/s.step": "x", "B/S.stp": "x"})
    entries = {e["path"]: e for e in model_paths.check_board(board)["may_be_replaced"]}
    assert sorted(entries) == sorted(paths)
    both, one = entries[paths[0]], entries[paths[1]]
    assert (sorted(Path(f).name for f in both["files"]), both["state"]) == (["S.stp", "s.step"], "unresolved") and "not known which" in both["which"]
    assert ([Path(f).name for f in one["files"]], one["state"]) == (["S.stp"], "not_checked")


def test_what_kicad_does_not_search_is_no_replacement_and_what_was_not_searched_is_a_gap(tmp_path, home, monkeypatch) -> None:
    for name in ("KICAD10_3DMODEL_DIR", *(f"KICAD10_{s}" for s in model_paths._SEARCHED), "KICAD_USER_TEMPLATE_DIR"):
        (tmp_path / "none").mkdir(exist_ok=True)
        monkeypatch.setenv(name, str(tmp_path / "none"))
    wrl, swapped = "${KIPRJMOD}/B/s.wrl", "${KIPRJMOD}\\B\\s.wrl"
    board = _project(tmp_path, {"U1": [wrl, swapped, "${KIPRJMOD}/B/.s.wrl"]}, {".history/B/s.step": "x", "q/.s.step": "x", "q/s.step": "x"})
    report = model_paths.check_board(board)
    assert "replacement_search_gaps" not in report
    assert "${KIPRJMOD}/B/.s.wrl" in {e["path"] for e in report["unresolved"]}
    (entry,) = report["may_be_replaced"] if model_paths.os.sep == "/" else report["may_be_replaced"][:1]
    assert entry["files"] == [str(board.parent / "q" / "s.step")] and entry["which"] == "kicad-cli may draw this file"

    (board.parent / ".hidden_link").symlink_to(tmp_path / "none", target_is_directory=True)
    (board.parent / "link").symlink_to(tmp_path / "none", target_is_directory=True)
    monkeypatch.delenv("KICAD10_3RD_PARTY")
    report = model_paths.check_board(board)
    assert report["replacement_search_gaps"] == ["KICAD10_3RD_PARTY", f"the linked folder {board.parent / 'link'}"]
    assert "not known" in report["may_be_replaced"][0]["which"]


def test_a_library_folder_is_enough_without_kicads_own_models(tmp_path, home, monkeypatch) -> None:
    monkeypatch.setattr(model_paths._Models, "_library_folder", lambda self, _nick: str(tmp_path / "project" / "Lib.pretty"))
    monkeypatch.setattr(model_paths.os.path, "isdir", lambda _p: False)
    assert model_paths.check_board(_project(tmp_path, {"U1": ["m.wrl"]}, {"Lib.pretty/m.wrl": WRL}))["all_resolved"] is True


def test_a_file_present_in_one_library_does_not_hide_the_replacement_for_another(tmp_path, home, monkeypatch) -> None:
    board = _project(tmp_path, {"U1": ["z.wrl"], "U2": ["z.wrl"]}, {"Lib.pretty/z.wrl": "", "q/z.step": "x"})
    root = write_layer.load(board)
    root.find_children("footprint")[1].children[0].value = "Oth:X"
    write_layer.save(root, board)
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(tmp_path))
    monkeypatch.setattr(model_paths._Models, "_library_folder", lambda self, nick: str(tmp_path / "project" / f"{nick}.pretty"))
    report = model_paths.check_board(board)
    assert [(e["footprints"], "empty" in e["reason"]) for e in report["unresolved"]] == [(["U1"], True)]
    assert [(e["footprints"], e["files"]) for e in report["may_be_replaced"]] == [(["U2"], [str(board.parent / "q" / "z.step")])]
