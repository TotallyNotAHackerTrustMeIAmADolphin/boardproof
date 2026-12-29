"""Tests for externally supplied 3D models and footprints in propose_adopt_parts (issue 468)."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from kicad_tools.schema import PCB
from kicad_tools.sexp import SExp
from mcp.server.mcpserver import MCPServer

from boardproof import part_adoption as pa
from boardproof import write_layer
from boardproof.sourcing.footprint_gen import generate_footprint
from boardproof.toolsets import library as library_toolset


def _cli_available() -> bool:
    try:
        from boardproof.kicad_cli import find_kicad_cli

        find_kicad_cli()
        return True
    except Exception:  # noqa: BLE001
        return False


needs_cli = pytest.mark.skipif(not _cli_available(), reason="kicad-cli not installed")

BOX = (
    "#VRML V2.0 utf8\n"
    "Transform {{ translation 0 0 {z} children [ Shape {{ appearance Appearance {{ material "
    "Material {{ diffuseColor 0.8 0.1 0.1 }} }} geometry Box {{ size 1 0.5 {h} }} }} ] }}\n"
)
COMMON = {"license": "CC-BY-SA-4.0 (as the user states)", "source": "manufacturer", "source_version": "1.0"}


def _q(value: str) -> SExp:
    return write_layer.string(value)


def _prop(key: str, value: str) -> SExp:
    return SExp.list(
        "property", _q(key), _q(value), SExp.list("at", 0, 0, 0),
        SExp.list("effects", SExp.list("font", SExp.list("size", 1.27, 1.27))),
    )  # fmt: skip


def _pin(number: str) -> SExp:
    return SExp.list(
        "pin", write_layer.symbol("passive"), write_layer.symbol("line"), SExp.list("at", 0, 0, 0),
        SExp.list("length", 2.54), SExp.list("name", _q("~")), SExp.list("number", _q(number)),
    )  # fmt: skip


def _symbol_file(path: Path, name: str, *, datasheet: str = "https://example.test/ds.pdf") -> Path:
    symbol = SExp.list(
        "symbol", _q(name),
        _prop("Reference", "R"), _prop("Value", name), _prop("Footprint", ""), _prop("Datasheet", datasheet),
        SExp.list("symbol", _q(f"{name}_1_1"), _pin("1"), _pin("2")),
    )  # fmt: skip
    root = SExp.list(
        "kicad_symbol_lib", SExp.list("version", 20241209), SExp.list("generator", _q("kicad_symbol_editor")), symbol
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    write_layer.save(root, path)
    return path


def _footprint_file(path: Path, name: str, *, model_uri: str | None = None, offset: tuple[float, float, float] | None = None) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    assert generate_footprint("chip", path, size="0402")["status"] == "ok"
    root = write_layer.load(path)
    root.children[0] = _q(name)
    for node in list(pa._model_nodes(root)):
        root.remove(node)
    if model_uri is not None:
        model = SExp.list("model", _q(model_uri))
        if offset is not None:
            model.append(SExp.list("offset", SExp.list("xyz", *offset)))
        model.append(SExp.list("scale", SExp.list("xyz", 1, 1, 1)))
        model.append(SExp.list("rotate", SExp.list("xyz", 0, 0, 90)))
        root.append(model)
    path.unlink()
    write_layer.save(root, path)
    return path


@pytest.fixture
def project(tmp_path: Path) -> Path:
    board = PCB.create(width=40.0, height=30.0, title="adopt468")
    path = tmp_path / "proj" / "adopt468.kicad_pcb"
    path.parent.mkdir()
    write_layer.save_pcb(board, path)
    return path


def _rewrite_model_path(monkeypatch, make_uri) -> None:
    real_write = pa._write

    def write_other_model(src, tmp, payload):
        state = real_write(src, tmp, payload)
        want = state["expected"][0]
        new_uri = make_uri(state, want)
        fp_file = state["paths"]["footprints"] / f"{want['footprint']}.kicad_mod"
        root = write_layer.load(fp_file)
        write_layer.set_string(pa._model_nodes(root)[0], 0, new_uri)
        write_layer.save(root, fp_file)
        want["model_uri"] = new_uri
        return state

    monkeypatch.setattr(pa, "_write", write_other_model)


def _failed_checks(result: dict) -> list[tuple[str, str]]:
    return [(p["check"], p["status"]) for p in result["problems"]]


@needs_cli
def test_manufacturer_model_file_for_footprint_without_model_is_adopted(project: Path, tmp_path: Path) -> None:
    sym = _symbol_file(tmp_path / "ext" / "R_MFR.kicad_sym", "R_MFR")
    fp = _footprint_file(tmp_path / "ext" / "R_MFR.kicad_mod", "R_MFR", model_uri=None)
    vendor_model = tmp_path / "vendor" / "R_MFR.wrl"
    vendor_model.parent.mkdir(parents=True)
    vendor_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    out = tmp_path / "rev"
    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46801", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": str(vendor_model)}],
        output_dir=out,
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    assert any("no (model ...)" in n and "${KIPRJMOD}/lib/project_parts.3dshapes/R_MFR.wrl" in n for n in proposed["parts"][0]["normalised"])

    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "adopted", result
    saved_fp = write_layer.load(out / "lib" / "project_parts.pretty" / "R_MFR.kicad_mod")
    assert pa._model_uri(saved_fp) == "${KIPRJMOD}/lib/project_parts.3dshapes/R_MFR.wrl"
    assert (out / "lib" / "project_parts.3dshapes" / "R_MFR.wrl").read_bytes() == vendor_model.read_bytes()


@needs_cli
@pytest.mark.parametrize("var_expr", ["${KICAD10_3DMODEL_DIR}", "${KISYS3DMOD}", "$(KICAD10_3DMODEL_DIR)"])
def test_kicad_standard_library_model_variable_is_resolved_and_copied(
    project: Path, tmp_path: Path, monkeypatch, var_expr: str
) -> None:
    stdlib = tmp_path / "kicad_3dmodels"
    model_file = stdlib / "Resistor_SMD.3dshapes" / "R_0402.wrl"
    model_file.parent.mkdir(parents=True)
    model_file.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(stdlib))

    sym = _symbol_file(tmp_path / "ext" / "R_STD.kicad_sym", "R_STD")
    fp = _footprint_file(tmp_path / "ext" / "R_STD.kicad_mod", "R_STD", model_uri=None)
    out = tmp_path / "rev"
    proposed = pa.propose_adopt_parts(
        project,
        [
            {
                "lcsc_id": "C46802",
                "symbol_path": str(sym),
                "footprint_path": str(fp),
                "model_path": f"{var_expr}/Resistor_SMD.3dshapes/R_0402.wrl",
            }
        ],
        output_dir=out,
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    assert proposed["parts"][0]["model"] == "R_0402.wrl"

    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "adopted", result
    saved_fp = write_layer.load(out / "lib" / "project_parts.pretty" / "R_STD.kicad_mod")
    assert pa._model_uri(saved_fp) == "${KIPRJMOD}/lib/project_parts.3dshapes/R_0402.wrl"
    assert (out / "lib" / "project_parts.3dshapes" / "R_0402.wrl").read_bytes() == model_file.read_bytes()


@needs_cli
def test_unresolvable_or_missing_kicad_variable_model_is_rejected(project: Path, tmp_path: Path, monkeypatch) -> None:
    stdlib = tmp_path / "kicad_3dmodels"
    stdlib.mkdir()
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(stdlib))
    monkeypatch.delenv("NO_SUCH_3D_VAR", raising=False)

    sym = _symbol_file(tmp_path / "ext" / "R_BAD.kicad_sym", "R_BAD")
    fp = _footprint_file(tmp_path / "ext" / "R_BAD.kicad_mod", "R_BAD", model_uri=None)

    unknown = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46803", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": "${NO_SUCH_3D_VAR}/m.wrl"}],
        output_dir=tmp_path / "rev1",
        **COMMON,
    )
    assert unknown["status"] == "blocked"
    assert any("cannot be resolved" in p for p in unknown["parts"][0]["problems"])

    missing = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46803", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": "${KICAD10_3DMODEL_DIR}/missing.wrl"}],
        output_dir=tmp_path / "rev2",
        **COMMON,
    )
    assert missing["status"] == "blocked"
    assert any("not an existing file" in p for p in missing["parts"][0]["problems"])


@needs_cli
def test_external_footprint_model_path_is_rewritten_and_transform_kept(project: Path, tmp_path: Path) -> None:
    sym = _symbol_file(tmp_path / "ext" / "R_EXT.kicad_sym", "R_EXT")
    old_uri = str(tmp_path / "fetched_elsewhere" / "R_EXT.wrl")
    fp = _footprint_file(tmp_path / "ext" / "R_EXT.kicad_mod", "R_EXT", model_uri=old_uri, offset=(0.0, 0.0, 0.05))
    ext_model = tmp_path / "vendor" / "R_EXT_v2.wrl"
    ext_model.parent.mkdir(parents=True)
    ext_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    out = tmp_path / "rev"
    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46804", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": str(ext_model)}],
        output_dir=out,
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    assert any(
        old_uri in n and "${KIPRJMOD}/lib/project_parts.3dshapes/R_EXT_v2.wrl" in n
        for n in proposed["parts"][0]["normalised"]
    ), proposed["parts"][0]["normalised"]

    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "adopted", result
    saved_fp = write_layer.load(out / "lib" / "project_parts.pretty" / "R_EXT.kicad_mod")
    model_node = pa._model_nodes(saved_fp)[0]
    assert model_node.get_string(0) == "${KIPRJMOD}/lib/project_parts.3dshapes/R_EXT_v2.wrl"
    assert model_node.find("offset") is not None
    assert [float(v) for v in model_node.find("offset").find("xyz").values] == [0.0, 0.0, 0.05]
    assert model_node.find("rotate") is not None
    assert [float(v) for v in model_node.find("rotate").find("xyz").values] == [0.0, 0.0, 90.0]


def test_expand_refuses_variables_null_bytes_and_symlink_escape(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    proj.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    secret = outside / "m.wrl"
    secret.write_text("x", encoding="utf-8")
    link = proj / "lib" / "link.wrl"
    link.parent.mkdir(parents=True)
    link.symlink_to(secret)
    dir_link = proj / "linked_models"
    dir_link.symlink_to(outside)

    for bad in (
        "${KIPRJMOD}/${OTHER}/m.wrl",
        "${KIPRJMOD}/lib/$(OTHER)/m.wrl",
        "${KIPRJMOD}/lib/\x00m.wrl",
        "${KIPRJMOD}/lib/link.wrl",
        "${KIPRJMOD}/linked_models/m.wrl",
    ):
        assert pa._expand(bad, proj) is None, bad


@needs_cli
@pytest.mark.parametrize(
    "uri_kind",
    ["abs_outside", "kicad_var", "traversal", "symlink_file", "symlink_dir"],
)
def test_saved_model_path_leaving_project_folder_is_refused(
    project: Path, tmp_path: Path, monkeypatch, uri_kind: str
) -> None:
    sym = _symbol_file(tmp_path / "ext" / "R_ESC.kicad_sym", "R_ESC")
    fp = _footprint_file(tmp_path / "ext" / "R_ESC.kicad_mod", "R_ESC", model_uri=None)
    vendor_model = tmp_path / "vendor" / "R_ESC.wrl"
    vendor_model.parent.mkdir(parents=True)
    vendor_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    outside = tmp_path / "outside"
    outside.mkdir()
    outside_model = outside / "R_ESC.wrl"
    outside_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    def mutate(state, want):
        if uri_kind == "abs_outside":
            return str(outside_model)
        if uri_kind == "kicad_var":
            return "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_ESC.wrl"
        if uri_kind == "traversal":
            return "${KIPRJMOD}/lib/project_parts.3dshapes/../../../outside/R_ESC.wrl"
        if uri_kind == "symlink_file":
            mf: Path = want["model_file"]
            mf.unlink()
            mf.symlink_to(outside_model)
            return "${KIPRJMOD}/lib/project_parts.3dshapes/R_ESC.wrl"
        assert uri_kind == "symlink_dir"
        models_dir: Path = state["paths"]["models"]
        shutil.rmtree(models_dir)
        models_dir.symlink_to(outside)
        return "${KIPRJMOD}/lib/project_parts.3dshapes/R_ESC.wrl"

    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46805", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": str(vendor_model)}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    _rewrite_model_path(monkeypatch, mutate)
    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] in ("failed", "not_verified", "error"), result
    if result["status"] == "failed":
        assert ("model_path_project_relative", "fail") in _failed_checks(result)
    assert not (tmp_path / "rev").exists()


@needs_cli
def test_relative_kicad_variable_model_is_refused(project: Path, tmp_path: Path, monkeypatch) -> None:
    rel_dir = tmp_path / "rel_models"
    rel_dir.mkdir()
    (rel_dir / "m.wrl").write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("REL_3D", "rel_models")

    sym = _symbol_file(tmp_path / "ext" / "R_REL.kicad_sym", "R_REL")
    fp = _footprint_file(tmp_path / "ext" / "R_REL.kicad_mod", "R_REL", model_uri=None)
    result = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46807", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": "${REL_3D}/m.wrl"}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert result["status"] == "blocked", result
    assert any("does not resolve to an absolute file path" in p for p in result["parts"][0]["problems"]), result


@needs_cli
@pytest.mark.parametrize("model_expr", ["${NESTED_3D}/m.wrl", "${UNCLOSED/m.wrl"])
def test_residual_dollar_variable_model_is_refused(
    project: Path, tmp_path: Path, monkeypatch, model_expr: str
) -> None:
    monkeypatch.setenv("NESTED_3D", "${INNER_3D}/sub")
    sym = _symbol_file(tmp_path / "ext" / "R_DOL.kicad_sym", "R_DOL")
    fp = _footprint_file(tmp_path / "ext" / "R_DOL.kicad_mod", "R_DOL", model_uri=None)
    result = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46808", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": model_expr}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert result["status"] == "blocked", result
    assert any("holds a $ variable form that cannot be resolved" in p for p in result["parts"][0]["problems"]), result


@needs_cli
def test_in_project_symlink_in_models_dir_is_refused(project: Path, tmp_path: Path, monkeypatch) -> None:
    sym = _symbol_file(tmp_path / "ext" / "R_SYM.kicad_sym", "R_SYM")
    fp = _footprint_file(tmp_path / "ext" / "R_SYM.kicad_mod", "R_SYM", model_uri=None)
    vendor_model = tmp_path / "vendor" / "R_SYM.wrl"
    vendor_model.parent.mkdir(parents=True)
    vendor_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    def symlink_to_sibling(state, want):
        mf: Path = want["model_file"]
        sibling = mf.parent / "R_SYM_real.wrl"
        sibling.write_bytes(mf.read_bytes())
        mf.unlink()
        mf.symlink_to(sibling)
        return "${KIPRJMOD}/lib/project_parts.3dshapes/R_SYM.wrl"

    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46809", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": str(vendor_model)}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    _rewrite_model_path(monkeypatch, symlink_to_sibling)
    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "failed", result
    assert ("model_path_project_relative", "fail") in _failed_checks(result)
    assert not (tmp_path / "rev").exists()


@needs_cli
def test_model_in_the_project_but_outside_the_models_folder_is_refused(
    project: Path, tmp_path: Path, monkeypatch
) -> None:
    sym = _symbol_file(tmp_path / "ext" / "R_DIR.kicad_sym", "R_DIR")
    fp = _footprint_file(tmp_path / "ext" / "R_DIR.kicad_mod", "R_DIR", model_uri=None)
    vendor_model = tmp_path / "vendor" / "R_DIR.wrl"
    vendor_model.parent.mkdir(parents=True)
    vendor_model.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")

    def other_folder(state, want):
        other = state["tmp"] / "other"
        other.mkdir()
        shutil.copyfile(want["model_file"], other / "R_DIR.wrl")
        return "${KIPRJMOD}/other/R_DIR.wrl"

    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46810", "symbol_path": str(sym), "footprint_path": str(fp), "model_path": str(vendor_model)}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    _rewrite_model_path(monkeypatch, other_folder)
    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "failed", result
    assert ("model_path_project_relative", "fail") in _failed_checks(result)
    assert not (tmp_path / "rev").exists()


@needs_cli
def test_relative_part_paths_name_the_proposed_files_after_a_chdir(
    project: Path, tmp_path: Path, monkeypatch
) -> None:
    for folder, height in (("first", 0.4), ("second", 0.9)):
        symbol = _symbol_file(tmp_path / folder / "R_CWD.kicad_sym", "R_CWD")
        root = write_layer.load(symbol)
        root.find("symbol").append(_prop("Folder", f"from-{folder}"))  # not a property the proposal carries
        write_layer.save(root, symbol)
        _footprint_file(
            tmp_path / folder / "R_CWD.kicad_mod", "R_CWD", model_uri=None if folder == "first" else "second.wrl"
        )
        (tmp_path / folder / "R_CWD.wrl").write_text(BOX.format(z=height / 2, h=height), encoding="utf-8")

    monkeypatch.chdir(tmp_path / "first")
    proposed = pa.propose_adopt_parts(
        project,
        [{"lcsc_id": "C46811", "symbol_path": "R_CWD.kicad_sym", "footprint_path": "R_CWD.kicad_mod",
          "model_path": "R_CWD.wrl"}],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    monkeypatch.chdir(tmp_path / "second")
    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "adopted", result
    library = tmp_path / "rev" / "lib"
    saved = library / "project_parts.3dshapes" / "R_CWD.wrl"
    assert saved.read_bytes() == (tmp_path / "first" / "R_CWD.wrl").read_bytes()
    assert "from-first" in (library / "project_parts.kicad_sym").read_text(encoding="utf-8")
    footprint = write_layer.load(library / "project_parts.pretty" / "R_CWD.kicad_mod")
    rotate = pa._model_nodes(footprint)[0].find("rotate").find("xyz").values
    assert [float(v) for v in rotate] == [0.0, 0.0, 0.0]  # the second folder's footprint turns its model by 90


@needs_cli
def test_confirm_refuses_when_kicad_variable_model_changes_after_propose(
    project: Path, tmp_path: Path, monkeypatch
) -> None:
    stdlib = tmp_path / "kicad_3dmodels"
    model_file = stdlib / "Resistor_SMD.3dshapes" / "R_0402.wrl"
    model_file.parent.mkdir(parents=True)
    model_file.write_text(BOX.format(z=0.2, h=0.4), encoding="utf-8")
    monkeypatch.setenv("KICAD10_3DMODEL_DIR", str(stdlib))

    sym = _symbol_file(tmp_path / "ext" / "R_DRIFT.kicad_sym", "R_DRIFT")
    fp = _footprint_file(tmp_path / "ext" / "R_DRIFT.kicad_mod", "R_DRIFT", model_uri=None)
    proposed = pa.propose_adopt_parts(
        project,
        [
            {
                "lcsc_id": "C46806",
                "symbol_path": str(sym),
                "footprint_path": str(fp),
                "model_path": "${KICAD10_3DMODEL_DIR}/Resistor_SMD.3dshapes/R_0402.wrl",
            }
        ],
        output_dir=tmp_path / "rev",
        **COMMON,
    )
    assert proposed["status"] == "proposed", proposed
    model_file.write_text(BOX.format(z=0.2, h=0.9), encoding="utf-8")
    result = pa.confirm_adopt_parts(project, proposed["revision_token"])
    assert result["status"] == "error"
    assert "changed" in result["reason"]


def test_tool_description_documents_external_model_and_footprint_rewriting() -> None:
    mcp = MCPServer("test")
    library_toolset.build(mcp)
    desc = {t.name: t.description for t in mcp._tool_manager.list_tools()}["propose_adopt_parts"]
    assert "KICAD*_3DMODEL_DIR" in desc or "3DMODEL_DIR" in desc
    assert "${KIPRJMOD}" in desc
