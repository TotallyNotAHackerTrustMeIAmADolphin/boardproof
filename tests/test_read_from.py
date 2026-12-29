"""Tests for centralized ``read_from`` provenance field (issue 649).

Covers:
* Unit behavior of ``boardproof.read_from`` (path resolution, short sha256,
  missing/directory handling, pre-call capture, sync/async).
* Every single registered MCP tool (core + all lazy toolsets): every tool must
  either be wrapped by ``read_from`` or explicitly classified as non-reporting,
  so no new reporting tool can slip through without it.
* End-to-end MCP call verification for single-file and
  multi-file reporting tools.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import json
from pathlib import Path

import pytest

from boardproof import read_from
from boardproof.server import build_server

ALL_TOOLSETS = (
    "project",
    "verification",
    "sourcing",
    "diagnostics",
    "library",
    "schematic",
    "placement",
    "manufacturing",
    "routing",
    "copilot",
    "simulation",
)

# Every registered tool that is NOT wrapped by read_from, with a short reason.
# Any newly added tool that is not read-only with a PATH_ARGS parameter (or in
# EXTRA_REPORTING_TOOLS) must be classified here or wrapped by read_from.
NON_REPORTING_READ_ONLY: dict[str, str] = {
    "check_project_portability": "takes project_dir (directory, not a single board/schematic file)",
    "compare_drc_results": "compares in-memory DRC JSON dicts; reads no file",
    "copilot_get_selection": "queries live KiCad IPC selection; no file path arg",
    "copilot_propose_moves": "computes live IPC move proposals; no file path arg",
    "copilot_status": "queries live KiCad IPC connection status; no file path arg",
    "filter_parts": "filters parts index CSV/JSON, not a board or schematic",
    "get_manufacturer_design_rules": "returns built-in fab profile rules",
    "jlcpcb_library_status": "reports local JLCPCB index status",
    "list_manufacturer_profiles": "lists built-in fab profiles",
    "list_package_types": "lists built-in footprint generator package types",
    "list_part_filters": "lists parts index filter values",
    "list_sourcing_providers": "lists registered sourcing providers",
    "lookup_jlcpcb_part_tiers": "looks up JLCPCB part tiers by LCSC number",
    "propose_component_match": "matches parts in memory; no file path arg",
    "resolve_jlcpcb_assets": "resolves JLCPCB assets by LCSC number",
    "search_parts": "queries sourcing providers; no file path arg",
    "select_component": "scores sourcing candidates in memory; no file path arg",
}

NON_REPORTING_META_AND_WRITERS: frozenset[str] = frozenset({
    # Server meta-tools
    "list_toolsets",
    "load_toolset",
    "unload_toolset",
    # Project creation
    "project_create",
    # Sourcing / library generators & writers (non-board/schematic reporters)
    "confirm_component_match",
    "fetch_datasheet",
    "fetch_part_assets",
    "generate_footprint",
    "inspect_datasheet",
    "refresh_parts_index",
    "derive_symbols",
    "register_library_asset",
    # Core confirm_* writers
    "confirm_apply_revision",
    "confirm_board_outline",
    "confirm_board_rules",
    "confirm_input_preparation",
    "confirm_keepouts_and_slots",
    "confirm_orphan_footprint_removal",
    "confirm_pour_step",
    "confirm_schematic_import",
    "confirm_silkscreen_minimums",
    # Verification confirm_* writer
    "confirm_stitching_vias",
    # Library confirm_* writers
    "confirm_adopt_parts",
    "confirm_board_courtyard_rewrite",
    "confirm_courtyard_rewrite",
    "confirm_library_footprint_update",
    "confirm_library_model_paths",
    "confirm_library_pad_sizes",
    "confirm_library_removal",
    "confirm_silk_trim",
    "confirm_thermal_via_pads",
    # Manufacturing confirm_* writer
    "confirm_fab_rules",
    # Schematic writers & confirm_*
    "add_junctions",
    "add_labels",
    "add_no_connects",
    "add_sheet_pins",
    "add_sheet_symbols",
    "add_symbols",
    "add_text",
    "add_wires",
    "align_items",
    "assign_footprints",
    "confirm_assembly_variants",
    "confirm_label_stubs",
    "confirm_move_region",
    "confirm_rename_project",
    "confirm_rename_property",
    "connect_pins",
    "create_sheets",
    "delete_junctions",
    "delete_labels",
    "delete_no_connects",
    "delete_symbols",
    "delete_text",
    "delete_wires",
    "distribute_items",
    "fix_annotation",
    "mirror_items",
    "move_labels",
    "move_nets_to_pins",
    "move_sheet_pins",
    "move_sheet_symbols",
    "move_symbols",
    "move_text",
    "refresh_lib_symbols",
    "remove_sheet_pins",
    "rename_net",
    "rename_ref",
    "rename_sheet",
    "replace_symbols",
    "replicate_group",
    "rotate_items",
    "set_paper",
    "set_properties",
    "set_property_positions",
    "set_symbol_flags",
    "set_text",
    "set_title_block",
    "snap_to_grid",
    "sync_sheet_pins",
    # Placement writers & confirm_*
    "align_footprints",
    "confirm_autoplacement",
    "confirm_board_texts",
    "confirm_board_title_block",
    "confirm_connector_pin_labels",
    "confirm_create_group",
    "confirm_decoupling_placement",
    "confirm_group_lock",
    "confirm_move_group",
    "confirm_passive_placement",
    "confirm_placement_optimization",
    "confirm_reference_text_placement",
    "confirm_remove_graphic_items",
    "confirm_testpoint_placement",
    "distribute_footprints",
    "lock_footprints",
    "move_reference_designators_to_layer",
    "pack_footprints_densely",
    "place_footprints",
    "place_footprints_at_edge",
    "snap_footprints_to_grid",
    # Routing writers & confirm_*
    "add_traces",
    "confirm_dangling_copper_removal",
    "confirm_guided_route",
    "confirm_jog_straightening",
    "confirm_pad_stitching_vias",
    "confirm_route",
    "confirm_track_cleanup",
    "confirm_track_edit",
    "confirm_track_end_snaps",
    "confirm_track_widening",
    "confirm_via_fill_moves",
    "confirm_via_reduction",
    "confirm_zone_outline_edits",
    "confirm_zone_refill",
    # Live IPC writers
    "copilot_add_tracks",
    "copilot_apply_proposal",
    "copilot_connect",
    "copilot_disconnect",
    "copilot_highlight",
    "copilot_move_symbols",
})


def _sha12(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[: read_from.SHA_LEN]


def _load_full_server():
    mcp = build_server()

    async def _load():
        for ts in ALL_TOOLSETS:
            await mcp.call_tool("load_toolset", {"name": ts})
        return await mcp.list_tools()

    tools = asyncio.run(_load())
    return mcp, tools


def _parse_call_result(res) -> dict:
    """Extract the JSON dict from an MCPServer.call_tool result."""
    if isinstance(res, dict):
        return res
    if hasattr(res, "content"):
        blocks = res.content
    elif isinstance(res, tuple) and len(res) == 2 and isinstance(res[1], dict):
        return res[1]
    else:
        blocks = res[0] if isinstance(res, tuple) else res
    for block in blocks:
        text = getattr(block, "text", None)
        if isinstance(text, str):
            return json.loads(text)
    raise AssertionError(f"Could not parse JSON dict from call_tool result: {res!r}")


# --------------------------------------------------------------------------- unit tests


def test_file_entry_resolves_path_and_hashes_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    target = tmp_path / "sample.bin"
    payload = b"sample-content-bytes\n"
    target.write_bytes(payload)
    monkeypatch.chdir(tmp_path)

    entry = read_from.file_entry("sample.bin")
    assert entry == {"path": str(target.resolve()), "sha256": _sha12(payload)}


def test_file_entry_returns_none_hash_for_missing_or_directory(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist.kicad_pcb"
    assert read_from.file_entry(str(missing)) == {"path": str(missing.resolve()), "sha256": None}
    assert read_from.file_entry(str(tmp_path)) == {"path": str(tmp_path.resolve()), "sha256": None}


def test_snapshot_single_multiple_and_dedup(tmp_path: Path) -> None:
    a = tmp_path / "a.bin"
    b = tmp_path / "b.bin"
    a.write_bytes(b"alpha")
    b.write_bytes(b"beta")

    assert read_from.snapshot({}) is None
    assert read_from.snapshot({"pcb_path": str(a)}) == {"path": str(a.resolve()), "sha256": _sha12(b"alpha")}
    assert read_from.snapshot({"before_pcb_path": str(a), "after_pcb_path": str(b)}) == [
        {"path": str(a.resolve()), "sha256": _sha12(b"alpha")},
        {"path": str(b.resolve()), "sha256": _sha12(b"beta")},
    ]
    # Duplicate path (same resolved file passed twice) collapses to one entry.
    assert read_from.snapshot({"sch_path": str(a), "root_sch": str(a)}) == {
        "path": str(a.resolve()),
        "sha256": _sha12(b"alpha"),
    }


    # List/tuple parameter (pcb_paths) yields multiple entries.
    assert read_from.snapshot({"pcb_paths": [str(a), str(b)]}) == [
        {"path": str(a.resolve()), "sha256": _sha12(b"alpha")},
        {"path": str(b.resolve()), "sha256": _sha12(b"beta")},
    ]
    assert read_from.snapshot({"pcb_paths": (str(a), str(b))}) == [
        {"path": str(a.resolve()), "sha256": _sha12(b"alpha")},
        {"path": str(b.resolve()), "sha256": _sha12(b"beta")},
    ]


def test_wrap_tool_captures_sha_before_call_and_preserves_signature(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.bin"
    sample_file.write_bytes(b"before")

    def sample(pcb_path: str, detail: bool = False) -> dict:
        """Docstring preserved."""
        sample_file.write_bytes(b"after")
        return {"ok": True}

    wrapped = read_from.wrap_tool(sample, name="sample", annotations={"readOnlyHint": True})
    assert inspect.signature(wrapped) == inspect.signature(sample)
    assert wrapped.__doc__ == sample.__doc__
    assert wrapped.__name__ == sample.__name__

    out = wrapped(str(sample_file))
    assert out["ok"] is True
    assert out["read_from"] == {"path": str(sample_file.resolve()), "sha256": _sha12(b"before"), "changed": True}


def test_wrap_tool_async_and_non_dict_and_existing_key(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.bin"
    sample_file.write_bytes(b"before-async")

    async def async_tool(pcb_path: str) -> dict:
        sample_file.write_bytes(b"after-async")
        return {"ok": True}

    wrapped_async = read_from.wrap_tool(async_tool, name="async_tool", annotations={"readOnlyHint": True})
    out = asyncio.run(wrapped_async(str(sample_file)))
    assert out["read_from"] == {"path": str(sample_file.resolve()), "sha256": _sha12(b"before-async"), "changed": True}

    # Empty/None path arg yields no read_from key at all.
    def maybe_path(pcb_path: str | None = None) -> dict:
        return {"ok": True}

    wrapped_maybe = read_from.wrap_tool(maybe_path, name="maybe_path", annotations={"readOnlyHint": True})
    assert "read_from" not in wrapped_maybe("")
    assert "read_from" not in wrapped_maybe(None)

    def returns_list(pcb_path: str) -> list:
        return [1, 2]

    wrapped_list = read_from.wrap_tool(returns_list, name="returns_list", annotations={"readOnlyHint": True})
    assert wrapped_list(str(sample_file)) == [1, 2]

    def custom_read_from(pcb_path: str) -> dict:
        return {"read_from": {"custom": True}}

    wrapped_custom = read_from.wrap_tool(custom_read_from, name="custom_read_from", annotations={"readOnlyHint": True})
    assert wrapped_custom(str(sample_file)) == {"read_from": {"custom": True}}


def test_wrap_tool_propagates_exceptions(tmp_path: Path) -> None:
    sample_file = tmp_path / "sample.bin"
    sample_file.write_bytes(b"data")

    def boom(pcb_path: str) -> dict:
        raise RuntimeError("kaboom")

    wrapped = read_from.wrap_tool(boom, name="boom", annotations={"readOnlyHint": True})
    with pytest.raises(RuntimeError, match="kaboom"):
        wrapped(str(sample_file))


def test_snapshot_covers_additional_input_path_args(tmp_path: Path) -> None:
    """B1, B3, F3: before/after, spice_netlist, schematic_path, revision_pcb_path, baseline_path, krt_log_path."""
    f1 = tmp_path / "one.bin"
    f2 = tmp_path / "two.bin"
    f1.write_bytes(b"one")
    f2.write_bytes(b"two")

    for arg_a, arg_b in (
        ("before", "after"),
        ("sch_path", "spice_netlist"),
        ("pcb_path", "schematic_path"),
        ("pcb_path", "revision_pcb_path"),
        ("pcb_path", "baseline_path"),
        ("pcb_path", "krt_log_path"),
    ):
        assert read_from.snapshot({arg_a: str(f1), arg_b: str(f2)}) == [
            {"path": str(f1.resolve()), "sha256": _sha12(b"one")},
            {"path": str(f2.resolve()), "sha256": _sha12(b"two")},
        ]


def test_a_file_changed_during_the_call_is_marked(tmp_path: Path) -> None:
    target = tmp_path / "sample.bin"
    target.write_bytes(b"before")

    def reads_after_an_edit(pcb_path: str) -> dict:
        target.write_bytes(b"after")
        return {"seen": target.read_bytes().decode()}

    wrapped = read_from.wrap_tool(reads_after_an_edit, name="t", annotations={"readOnlyHint": True})
    assert wrapped(str(target))["read_from"] == {"path": str(target.resolve()), "sha256": _sha12(b"before"), "changed": True}


def test_a_path_the_system_refuses_still_reaches_the_tool(tmp_path: Path) -> None:
    def refuses(pcb_path: str) -> dict:
        return {"status": "incomplete"}

    wrapped = read_from.wrap_tool(refuses, name="t", annotations={"readOnlyHint": True})
    out = wrapped("bad\x00name")
    assert out["status"] == "incomplete"
    assert out["read_from"]["sha256"] is None


def test_the_rule_baseline_file_is_named() -> None:
    assert [e["path"] for e in read_from.snapshot({"pcb_path": "/x/a.bin", "baseline": "/x/b.bin"})] == ["/x/a.bin", "/x/b.bin"]


def test_a_git_state_is_named_by_the_commit_the_tool_read(tmp_path: Path) -> None:
    for name in ("a", "root", "ignored"):
        (tmp_path / name).write_bytes(name.encode())

    def diff_schematic(before: str, after: str | None = None, before_revision: str | None = None,
                       after_revision: str | None = None, root_sch: str | None = None,
                       after_root_sch: str | None = None) -> dict:
        return {"states": [{"label": "before", "commit": "1" * 12}, {"label": "after", "commit": "2" * 12}]}

    wrapped = read_from.wrap_tool(diff_schematic, name="diff_schematic", annotations={"readOnlyHint": True})
    out = wrapped(str(tmp_path / "a"), before_revision="HEAD~1", after_revision="HEAD",
                  root_sch=str(tmp_path / "root"), after_root_sch=str(tmp_path / "ignored"))["read_from"]
    assert [(Path(e["path"]).name, e["sha256"], e["commit"]) for e in out] == [
        ("root", None, "111111111111,222222222222"), ("a", None, "111111111111,222222222222")
    ]


def test_a_parameter_that_takes_no_string_names_no_file() -> None:
    def compare(baseline: dict, current: dict) -> dict:
        return {}

    assert read_from.wrap_tool(compare, name="compare", annotations={"readOnlyHint": True}) is compare


def test_a_writing_tool_is_not_wrapped() -> None:
    def writes(pcb_path: str) -> dict:
        return {}

    assert read_from.wrap_tool(writes, name="writes", annotations={"readOnlyHint": False}) is writes


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"before_revision": "HEAD~1", "after_revision": "HEAD"}, [("a", False, "HEAD~1,HEAD")]),
        ({"before_revision": "HEAD~1"}, [("a", True, "HEAD~1")]),
        ({"after": "b", "before_revision": "HEAD~1"}, [("a", False, "HEAD~1"), ("b", True, None)]),
    ],
    ids=["two_revisions", "revision_against_working", "two_paths"],
)
def test_a_state_read_from_git_is_not_given_the_working_files_hash(tmp_path: Path, arguments: dict, expected: list) -> None:
    for name in ("a", "b"):
        (tmp_path / name).write_bytes(name.encode())

    def diff_schematic(before: str, after: str | None = None, before_revision: str | None = None,
                       after_revision: str | None = None) -> dict:
        return {}

    wrapped = read_from.wrap_tool(diff_schematic, name="diff_schematic", annotations={"readOnlyHint": True})
    given = dict(arguments, before=str(tmp_path / "a"))
    if "after" in given:
        given["after"] = str(tmp_path / given["after"])
    out = wrapped(**given)["read_from"]
    entries = out if isinstance(out, list) else [out]
    assert [(Path(e["path"]).name, e["sha256"] is not None, e.get("revision")) for e in entries] == expected
    assert not any("changed" in e for e in entries)


# --------------------------------------------------------------------------- full registry coverage


def test_every_registered_tool_is_wrapped_or_explicitly_classified() -> None:
    mcp, tools = _load_full_server()
    registered = {t.name for t in tools}

    wrapped: set[str] = set()
    unwrapped: set[str] = set()
    unwrapped_ro: set[str] = set()
    for tool in tools:
        entry = mcp._tool_manager.get_tool(tool.name)  # type: ignore[attr-defined]
        assert entry is not None
        if getattr(entry.fn, "_read_from_wrapped", False):
            wrapped.add(tool.name)
        else:
            unwrapped.add(tool.name)
            if tool.annotations and tool.annotations.read_only_hint:
                unwrapped_ro.add(tool.name)

    # Every unwrapped read-only tool must be in NON_REPORTING_READ_ONLY (and vice versa).
    assert unwrapped_ro == set(NON_REPORTING_READ_ONLY), (
        f"Unclassified read-only: {sorted(unwrapped_ro - set(NON_REPORTING_READ_ONLY))}; "
        f"stale: {sorted(set(NON_REPORTING_READ_ONLY) - unwrapped_ro)}"
    )

    # Every unwrapped non-read-only tool must be in NON_REPORTING_META_AND_WRITERS (and vice versa).
    unwrapped_non_ro = unwrapped - unwrapped_ro
    assert unwrapped_non_ro == set(NON_REPORTING_META_AND_WRITERS), (
        f"Unclassified non-read-only: {sorted(unwrapped_non_ro - set(NON_REPORTING_META_AND_WRITERS))}; "
        f"stale: {sorted(set(NON_REPORTING_META_AND_WRITERS) - unwrapped_non_ro)}"
    )

    # No overlap between wrapped and non-reporting sets.
    assert not (wrapped & set(NON_REPORTING_READ_ONLY))
    assert not (wrapped & set(NON_REPORTING_META_AND_WRITERS))
    assert wrapped | unwrapped == registered


def test_all_extra_reporting_tools_are_wrapped() -> None:
    mcp, tools = _load_full_server()
    registered = {t.name for t in tools}

    for name in sorted(read_from.EXTRA_REPORTING_TOOLS):
        assert name in registered, f"unknown EXTRA_REPORTING_TOOLS entry: {name}"
        entry = mcp._tool_manager.get_tool(name)  # type: ignore[attr-defined]
        assert getattr(entry.fn, "_read_from_wrapped", False), f"{name} not wrapped"


# --------------------------------------------------------------------------- end-to-end MCP calls


def test_mcp_calls_attach_read_from_for_gate_drc_erc_render_and_compare(tmp_path: Path) -> None:
    mcp, _ = _load_full_server()
    missing_pcb = tmp_path / "missing.kicad_pcb"
    missing_sch = tmp_path / "missing.kicad_sch"
    out_dir = tmp_path / "out"
    file_a = tmp_path / "a.bin"
    file_b = tmp_path / "b.bin"
    file_a.write_bytes(b"board-a")
    file_b.write_bytes(b"board-b")
    spice_file = tmp_path / "net.cir"
    spice_file.write_bytes(b"* spice\n")

    async def _run():
        v = await mcp.call_tool("verify_board", {"pcb_path": str(missing_pcb), "parity": "not_applicable", "parity_reason": "test"})
        drc = await mcp.call_tool("pcb_run_drc", {"pcb_path": str(missing_pcb)})
        erc = await mcp.call_tool("sch_run_erc", {"sch_path": str(missing_sch)})
        ren = await mcp.call_tool("render_board_region", {"pcb_path": str(missing_pcb), "regions": [[0, 0, 1, 1]], "output_dir": str(out_dir)})
        cmp = await mcp.call_tool("compare_board_revisions", {"before_pcb_path": str(file_a), "after_pcb_path": str(file_b)})
        diff_sch = await mcp.call_tool("diff_schematic", {"before": str(file_a), "after": str(file_b)})
        chk = await mcp.call_tool("check_project", {"sch_path": str(missing_sch)})
        spice = await mcp.call_tool("compare_spice_netlist", {"sch_path": str(missing_sch), "spice_netlist": str(spice_file)})
        pre = await mcp.call_tool(
            "run_pre_order_check",
            {
                "pcb_path": str(missing_pcb),
                "output_dir": str(out_dir),
                "parity": "not_applicable",
                "parity_reason": "test",
                "schematic_path": str(missing_sch),
            },
        )
        return v, drc, erc, ren, cmp, diff_sch, chk, spice, pre

    v, drc, erc, ren, cmp, diff_sch, chk, spice, pre = (_parse_call_result(r) for r in asyncio.run(_run()))

    assert v["read_from"] == {"path": str(missing_pcb.resolve()), "sha256": None}
    assert drc["read_from"] == {"path": str(missing_pcb.resolve()), "sha256": None}
    assert erc["read_from"] == {"path": str(missing_sch.resolve()), "sha256": None}
    assert ren["read_from"] == {"path": str(missing_pcb.resolve()), "sha256": None}
    assert cmp["read_from"] == [
        {"path": str(file_a.resolve()), "sha256": _sha12(b"board-a")},
        {"path": str(file_b.resolve()), "sha256": _sha12(b"board-b")},
    ]
    assert diff_sch["read_from"] == [
        {"path": str(file_a.resolve()), "sha256": _sha12(b"board-a")},
        {"path": str(file_b.resolve()), "sha256": _sha12(b"board-b")},
    ]
    assert chk["read_from"] == {"path": str(missing_sch.resolve()), "sha256": None}
    assert spice["read_from"] == [
        {"path": str(missing_sch.resolve()), "sha256": None},
        {"path": str(spice_file.resolve()), "sha256": _sha12(b"* spice\n")},
    ]
    assert pre["read_from"] == [
        {"path": str(missing_pcb.resolve()), "sha256": None},
        {"path": str(missing_sch.resolve()), "sha256": None},
    ]
