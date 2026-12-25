"""list_part_filters and filter_parts through the MCP surface (issue 199): registration, annotations, argument
refusals, the skill paragraph and its wording pins. The reader itself is tested in test_parts_index.py."""

from __future__ import annotations

import ast
import json
from datetime import timedelta
from pathlib import Path

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof import argument_hints
from boardproof.sourcing import parts_index as pi
from boardproof.sourcing import parts_index_refresh as pir
from boardproof.toolsets import sourcing as sourcing_toolset
from tests._parts_index_fixture import FIXTURE_DATE, build_fixture, build_fixture_v2, ignore_ancestors_of, use_default_place
from tests._parts_index_zip import FakeOpener, single_files

REPO = Path(__file__).resolve().parents[1]
SKILL = " ".join((REPO / ".claude" / "skills" / "kicad-sourcing" / "SKILL.md").read_text(encoding="utf-8").split())


@pytest.fixture
def mcp() -> MCPServer:
    server = MCPServer("test")
    argument_hints.install(server)  # as build_server does: it refuses unknown arguments
    sourcing_toolset.build(server)
    return server


@pytest.fixture(autouse=True)
def _no_ancestor_scan(tmp_path, monkeypatch):
    ignore_ancestors_of(monkeypatch, tmp_path)
    use_default_place(monkeypatch, tmp_path)


@pytest.fixture
def idx(tmp_path, monkeypatch):
    monkeypatch.delenv(pi.ENV_VAR, raising=False)
    monkeypatch.setattr(pi, "_now", lambda: FIXTURE_DATE + timedelta(days=1))
    return str(build_fixture(tmp_path / "cache.sqlite3"))


async def _call(mcp: MCPServer, name: str, arguments: dict) -> dict:
    result = await mcp.call_tool(name, arguments)
    return json.loads(result.content[0].text)


def _strings(name: str = "sourcing.py") -> list[str]:
    tree = ast.parse((REPO / "src" / "boardproof" / "toolsets" / name).read_text(encoding="utf-8"))
    return [" ".join(n.value.split()) for n in ast.walk(tree) if isinstance(n, ast.Constant) and isinstance(n.value, str)]


def _having(*needles: str) -> list[str]:
    return [s for s in _strings() if all(n in s for n in needles)]


@pytest.mark.asyncio
async def test_a_corrupt_index_is_refused_not_raised(mcp, tmp_path):
    import sqlite3
    p = tmp_path / "half.sqlite3"
    conn = sqlite3.connect(p)
    conn.executescript("CREATE TABLE components (lcsc INTEGER, category_id INTEGER, mfr TEXT, package TEXT, manufacturer_id INTEGER,"
                       " basic INTEGER, description TEXT, datasheet TEXT, stock INTEGER, price TEXT, last_update INTEGER);"
                       "CREATE TABLE categories (id INTEGER, category TEXT, subcategory TEXT);"
                       "CREATE TABLE manufacturers (id INTEGER, name TEXT);"
                       "INSERT INTO categories VALUES (1, 'A', 'B');")
    conn.commit()
    conn.close()
    # Emptied tables are a valid, empty index: no crash, no parts, an unknown date flagged.
    r = await _call(mcp, "filter_parts", {"index_path": str(p)})
    assert r["ok"] is True and r["total_count"] == 0 and r["index"]["index_stale"] is True


# ------------------------------------------------------------------ the tool text and the skill

def test_skill_pins_the_parts_index_paragraph():
    assert "7. **Find parts by parameters in a local index**" in SKILL
    assert "call `list_part_filters(category)` first" in SKILL
    assert "never guess an attribute name, a misspelled filter is refused with the valid names" in SKILL
    assert "nothing is downloaded or shipped with this server" in SKILL
    assert "Every answer states `index.index_date` and `index.index_stale`: an index more than 7 days old is flagged" in SKILL
    assert "a hit with `attributes` null has no parameter data in the index and no attribute filter can match it" in SKILL
    assert "A hit is a candidate only: verify it against its datasheet (step 3)" in SKILL


def test_skill_and_descriptions_agree_on_the_stale_days():
    assert pi.STALE_AFTER_DAYS == 7 and "more than 7 days old" in SKILL


def test_skill_does_not_claim_a_data_licence():
    for word in ("licen", "permitted", "legal"):
        assert word not in SKILL.lower().split("7. **find parts by parameters")[1].split("never hand-write")[0]
    for text in _strings():
        if "jlcparts" in text:
            assert "licen" not in text.lower()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["list_part_filters", "filter_parts"])
async def test_a_sqlite_failure_during_the_read_is_a_refusal(mcp, idx, monkeypatch, name):
    import sqlite3

    def boom(*a, **kw):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(pi, "list_filters" if name == "list_part_filters" else "filter_parts", boom)
    r = await _call(mcp, name, {"index_path": idx})
    assert r["ok"] is False and r["reason"] == "index_unreadable" and "malformed" in r["message"]


# ---------------------------------------------------------------- refresh_parts_index (issue 200)


def test_refresh_description_pins_the_wording():
    (text,) = _having("on the user's say-so")
    for needle in ("never automatic", "downloads the data to their own disk", "nothing ships with this server",
                   "no claim about the terms the data is published under", "The download is large", "tell the user the sizes the dry run reports", "dry_run is true by default",
                   "does not download the data", "dry_run=false", "old_index_kept", "does not change BOARDPROOF_PARTS_INDEX",
                   "path inside a git repository or a KiCad project folder is refused", "Writes no KiCad file"):
        assert needle in text, needle
    assert "ensure" not in text.lower() and "guarantee" not in text.lower()


def test_the_read_tools_name_the_refresh_tool_when_there_is_no_index():
    assert "refresh_parts_index" in pi.HOW_TO_GET and "dry run first" in pi.HOW_TO_GET


def test_no_test_seam_is_reachable_from_the_tool_surface():
    """The registered function passes only target_dir and dry_run; the opener is a module-level seam, not an argument."""
    tree = ast.parse((REPO / "src" / "boardproof" / "toolsets" / "sourcing.py").read_text(encoding="utf-8"))
    (fn,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "refresh_parts_index"]
    assert [a.arg for a in fn.args.args] == ["target_dir", "dry_run"]
    calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)]
    assert len(calls) == 1 and [k.arg for k in calls[0].keywords] == [] and len(calls[0].args) == 2


def test_the_skill_paragraph_and_its_wording_pins():
    (item,) = [p for p in SKILL.split(" 8. **") if p.startswith("Getting or updating")]
    for needle in ("only when the user asks for it or agrees", "the download is large", "make no statement about the terms it is published under",
                   "default `dry_run=true`", "downloads nothing and writes nothing", "only after they agree", "old_index_kept", "means do not proceed",
                   "never changes `BOARDPROOF_PARTS_INDEX`", "target_path", "never start a refresh on your own"):
        assert needle in item, needle


def test_refresh_description_says_what_a_dry_run_finds():
    (text,) = _having("on the user's say-so")
    assert "ok false with would_fail true: a real run would fail or refuse" in text and "probe failed" in text
    for needle in ("a size over a cap, segments, zip format, unknown table layout, disk space", "status check_incomplete and would_fail null",
                   "archive.unpacked_bytes", "disk.needed_bytes", "adds a search index to this copy", "read_without_setting"):
        assert needle in text, needle


def test_no_text_names_a_fixed_download_size_that_grows_out_of_date():
    """Issue 633: "about 316 MB" was wrong a month later; the dry run names the size."""
    texts = [*_having("jlcparts"), pi.HOW_TO_GET, SKILL.split(" 8. **Getting or updating")[1].split("Never hand-write")[0]]
    assert len(texts) >= 4
    for text in texts:
        assert "316" not in text and "495" not in text


@pytest.mark.asyncio
async def test_after_a_refresh_into_the_default_place_the_search_works_without_a_setting(mcp, tmp_path, monkeypatch):
    monkeypatch.setattr(pi, "_now", lambda: FIXTURE_DATE + timedelta(days=1))
    data = build_fixture_v2(tmp_path / "new.sqlite3").read_bytes()
    monkeypatch.setattr(pir, "build_opener", lambda: FakeOpener(single_files("cache.sqlite3", data)))
    r = await _call(mcp, "refresh_parts_index", {"dry_run": False})
    assert r["ok"] is True and r["read_without_setting"] is True
    out = await _call(mcp, "filter_parts", {"category": "Resistors", "attributes": [{"name": "Resistance", "value": "10k"}]})
    assert out["total_count"] == 3 and out["index"]["path"] == r["target_path"] and out["index"]["layout"] == "source-db-v2"
