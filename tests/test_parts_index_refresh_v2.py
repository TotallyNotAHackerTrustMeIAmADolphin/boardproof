"""Issue 633: what a dry run finds before the download (size, segments, format, table layout, disk space), zip64
archives, the search index of a source-db-v2 copy and the default place. Offline, on small hand-built archives."""

from __future__ import annotations

import os
import shutil
import sqlite3
import struct
import urllib.error
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

from boardproof.sourcing import parts_index as pi
from boardproof.sourcing import parts_index_refresh as pr
from tests._parts_index_fixture import (
    FIXTURE_DATE,
    NEWEST,
    build_fixture,
    build_fixture_v2,
    ignore_ancestors_of,
    use_default_place,
)
from tests._parts_index_zip import FakeOpener, FakeResponse, single_files, split_zip, zip64_files
from tests._parts_index_fixture import insert_jlc
from tests._parts_index_fixture import jlc_row

OLD = b"old index bytes, untouched"


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    ignore_ancestors_of(monkeypatch, tmp_path)
    monkeypatch.setattr(pi, "_now", lambda: FIXTURE_DATE + timedelta(days=1))


@pytest.fixture
def place(tmp_path, monkeypatch) -> Path:
    return use_default_place(monkeypatch, tmp_path)


@pytest.fixture
def target(place, tmp_path) -> Path:
    folder = tmp_path / "cache"
    folder.mkdir()
    (folder / "cache.sqlite3").write_bytes(OLD)
    return folder


@pytest.fixture(scope="module")
def v2(tmp_path_factory) -> bytes:
    return build_fixture_v2(tmp_path_factory.mktemp("v2") / "cache.sqlite3").read_bytes()


def _plan(target: Path, opener: FakeOpener) -> dict:
    before = sorted(p.name for p in target.iterdir())
    result = pr.run(str(target), dry_run=True, opener=opener)
    assert (target / "cache.sqlite3").read_bytes() == OLD and sorted(p.name for p in target.iterdir()) == before
    assert all(method != "GET" for method, _ in opener.calls), "a dry run asked for a whole segment"
    return result


def _refused_both_ways(target: Path, files: dict, reason: str) -> dict:
    """The dry run says a real run would fail, and the real run refuses for that reason without a download."""
    plan = _plan(target, FakeOpener(files))
    assert plan["ok"] is False and plan["status"] == "refused" and plan["would_fail"] is True, plan
    assert plan["reason"] == reason and "next_step" not in plan
    opener = FakeOpener(files)
    real = pr.run(str(target), dry_run=False, opener=opener)
    assert real["ok"] is False and real["status"] == "refused" and real["reason"] == reason, real
    assert real["downloaded_bytes"] == 0 and all(method != "GET" for method, _ in opener.calls)
    assert (target / "cache.sqlite3").read_bytes() == OLD and [p.name for p in target.iterdir()] == ["cache.sqlite3"]
    # ... and the check after the download alone refuses it too, when no range can be read
    late = pr.run(str(target), dry_run=False, opener=FakeOpener(files, ranges=False))
    assert late["ok"] is False and late["reason"] == reason and late["status"] == "failed", late
    assert (target / "cache.sqlite3").read_bytes() == OLD and [p.name for p in target.iterdir()] == ["cache.sqlite3"]
    return plan


def test_the_new_layout_is_planned_downloaded_indexed_and_read(target, v2):
    files = split_zip("cache.sqlite3", v2, 4000)
    plan = _plan(target, FakeOpener(files))
    assert plan["ok"] is True and plan["status"] == "planned" and plan["would_fail"] is False
    assert plan["archive"] == {"unpacked_bytes": len(v2), "layout": "source-db-v2", "source": plan["archive"]["source"]}
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(files))
    assert result["ok"] is True and result["search_index_added"] is True and result["unpacked_bytes"] == len(v2)
    new = target / "cache.sqlite3"
    assert result["index_bytes"] == new.stat().st_size > len(v2) and result["index"]["layout"] == "source-db-v2"
    assert [p.name for p in target.iterdir()] == ["cache.sqlite3"]
    out = pi.filter_parts(str(new), category="Resistors", attributes=[{"name": "Resistance", "value": "10k"}])
    assert [i["part"]["lcsc_id"] for i in out["items"]] == ["C1003", "C1001", "C1006"]


# ------------------------------------------------------------------ the new layout, end to end

def test_the_search_index_is_the_one_the_category_query_uses_and_changes_no_answer(target, v2, tmp_path):
    pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    plain = tmp_path / "plain.sqlite3"
    plain.write_bytes(v2)
    query = {"category": "Capacitors", "min_stock": 1, "package": "0603", "sort_by": "price"}
    with_index, without = (pi.filter_parts(str(p), **query) for p in (target / "cache.sqlite3", plain))
    assert with_index["items"] == without["items"] and with_index["total_count"] == 5
    conn, layout = pi.open_index(str(target / "cache.sqlite3"))
    try:
        groups = [g for g in pi.summarise(conn, layout).groups if g.category == "Capacitors"]
        clause, params = layout.scope(groups)
        steps = [r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN SELECT c.price{layout.from_sql}{pi._where(layout, [clause])}", params)]
    finally:
        conn.close()
    assert any("USING INDEX boardproof_parts_search (category=? AND subcategory=?)" in s for s in steps), steps


def test_the_older_layout_is_installed_byte_for_byte(target, tmp_path):
    data = build_fixture(tmp_path / "old.sqlite3").read_bytes()
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", data)))
    assert result["ok"] is True and result["search_index_added"] is False and (target / "cache.sqlite3").read_bytes() == data


def test_a_search_index_that_cannot_be_built_keeps_the_old_file(target, v2, monkeypatch):
    monkeypatch.setattr(pr, "SEARCH_INDEX", "CREATE INDEX x ON jlc_components (no_such_column)")
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["ok"] is False and result["reason"] == "search_index_failed" and result["old_index_kept"]
    assert (target / "cache.sqlite3").read_bytes() == OLD and [p.name for p in target.iterdir()] == ["cache.sqlite3"]


def test_the_copy_is_checked_after_the_search_index_was_added(target, v2, monkeypatch):
    order = []
    add, validate = pr._add_search_index, pr._validate
    monkeypatch.setattr(pr, "_add_search_index", lambda p: (order.append("index"), add(p))[1])
    monkeypatch.setattr(pr, "_validate", lambda p: (order.append("check"), validate(p))[1])
    assert pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))["ok"] is True
    assert order == ["index", "check"]


def test_an_index_with_only_withdrawn_parts_is_empty(target, tmp_path):
    data = build_fixture_v2(tmp_path / "gone.sqlite3", sql="UPDATE jlc_components SET present = 0").read_bytes()
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", data)))
    assert result["reason"] == "index_empty" and (target / "cache.sqlite3").read_bytes() == OLD


# ------------------------------------------------------------------ what the preflight refuses

def test_a_member_over_the_cap_is_found_before_the_download(target, v2, monkeypatch):
    monkeypatch.setattr(pr, "MAX_MEMBER_BYTES", len(v2) - 1)
    plan = _refused_both_ways(target, split_zip("cache.sqlite3", v2, 4000), "member_too_large")
    assert str(len(v2)) in plan["message"]


def test_the_cap_holds_the_real_file_and_room_to_grow():
    assert pr.MAX_MEMBER_BYTES >= 2 * 4_118_228_992


def test_a_missing_segment_is_found_before_the_download(target, v2):
    files = split_zip("cache.sqlite3", v2, 2000)
    del files[f"cache.z{len(files) - 1:02d}"]
    _refused_both_ways(target, files, "segment_count_mismatch")


@pytest.mark.parametrize("sql", ["ALTER TABLE jlc_components RENAME COLUMN price TO prices", "UPDATE meta SET value = 'source-db-v3'",
                                 "DROP TABLE lcsc_components"])
def test_an_unknown_layout_is_found_before_the_download(target, tmp_path, sql):
    data = build_fixture_v2(tmp_path / "x.sqlite3", sql=sql).read_bytes()
    _refused_both_ways(target, split_zip("cache.sqlite3", data, 4000), "index_schema_unsupported")


def test_a_member_that_is_no_database_is_found_before_the_download(target):
    _refused_both_ways(target, single_files("cache.sqlite3", b"this is not a database" * 100), "index_unreadable")


def test_an_empty_segment_is_found_before_the_download(target, v2):
    files = split_zip("cache.sqlite3", v2, 4000)
    files["cache.z02"] = b""
    assert _plan(target, FakeOpener(files))["reason"] == "truncated_download"
    real = pr.run(str(target), dry_run=False, opener=FakeOpener(files))
    assert real["reason"] == "truncated_download" and real["downloaded_bytes"] == 0 and (target / "cache.sqlite3").read_bytes() == OLD


def test_a_layout_is_read_from_the_first_pages_of_a_long_file(target, tmp_path, monkeypatch):
    """Only the first pages are fetched, as with the real file: the rest of the database is not there to be read."""
    path = build_fixture_v2(tmp_path / "long.sqlite3")
    conn = sqlite3.connect(path)
    insert_jlc(conn, *(jlc_row(20_000 + n, description=os.urandom(300).hex()) for n in range(1500)))
    conn.commit()
    conn.close()
    data = path.read_bytes()
    assert len(data) > 1_000_000
    monkeypatch.setattr(pr, "PROBE_PACKED_BYTES", 40_000)
    opener = FakeOpener(split_zip("cache.sqlite3", data, 30_000))
    plan = _plan(target, opener)
    assert plan["ok"] is True and plan["archive"]["layout"] == "source-db-v2"
    assert opener.range_bytes < 200_000


def test_table_definitions_beyond_the_first_pages_are_not_checked_rather_than_refused(target, tmp_path, monkeypatch):
    path = tmp_path / "wide.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript("".join(f"CREATE TABLE filler_{n} (a TEXT DEFAULT '{'x' * 900}');" for n in range(60)))
    conn.close()
    monkeypatch.setattr(pr, "PROBE_INFLATED_BYTES", 8192)
    plan = _plan(target, FakeOpener(single_files("cache.sqlite3", path.read_bytes())))
    assert plan["ok"] is False and plan["status"] == "check_incomplete" and plan["would_fail"] is None
    assert "table definitions" in plan["message"] and plan["archive"]["unpacked_bytes"] == path.stat().st_size


# ------------------------------------------------------------------ what the preflight cannot read

def _unreadable(kind: str, v2: bytes) -> FakeOpener:
    files = split_zip("cache.sqlite3", v2, 4000)
    if kind == "ranges ignored":
        return FakeOpener(files, ranges=False)

    def answer(url, method, body):
        if method == "HEAD":
            return FakeResponse(url, b"", declared=len(body))
        if kind == "http error":
            raise urllib.error.HTTPError(url, 416, "Range Not Satisfiable", {}, None)
        if kind == "another range":
            return FakeResponse(url, body, content_range=f"bytes 0-{len(body) - 1}/{len(body) + 1}")
        if kind == "short":
            return FakeResponse(url, b"abc", declared=None, content_range=f"bytes 0-{len(body) - 1}/{len(body)}")
        return FakeResponse(url, body, declared=None, fail_after=5, content_range=f"bytes 0-{len(body) - 1}/{len(body)}")

    return FakeOpener(files, overrides={"cache.zip": answer})


@pytest.mark.parametrize("kind", ["ranges ignored", "http error", "another range", "short", "broken off"])
def test_a_directory_that_cannot_be_read_is_said_so_and_is_no_pass(target, v2, kind):
    opener = _unreadable(kind, v2)
    plan = pr.run(str(target), dry_run=True, opener=opener)
    assert plan["ok"] is False and plan["status"] == "check_incomplete" and plan["would_fail"] is None
    assert plan["reason"] == "not_checked" and "could be checked" in plan["message"] and "user" in plan["next_step"]
    assert plan["archive"]["unpacked_bytes"] is None and plan["archive"]["layout"] is None
    assert "hundreds of MB" in plan["notes"][0]


def test_a_real_run_still_works_when_nothing_could_be_checked_before(target, v2):
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(split_zip("cache.sqlite3", v2, 4000), ranges=False))
    assert result["ok"] is True and any("Not checked before the download" in n for n in result["notes"])


def test_segments_without_an_announced_size_are_not_checked(target, v2):
    files = single_files("cache.sqlite3", v2)
    opener = FakeOpener(files, overrides={"cache.zip": lambda url, m, body: FakeResponse(url, body, declared=None)})
    plan = pr.run(str(target), dry_run=True, opener=opener)
    assert plan["status"] == "check_incomplete" and plan["ok"] is False and "announce" in plan["message"]


def test_the_preflight_reads_a_bounded_amount(target, v2, monkeypatch):
    monkeypatch.setattr(pr, "PROBE_TOTAL_BYTES", 100)
    opener = FakeOpener(split_zip("cache.sqlite3", v2, 4000))
    plan = pr.run(str(target), dry_run=True, opener=opener)
    assert plan["status"] == "check_incomplete" and opener.range_bytes <= 100


# ------------------------------------------------------------------ free disk space

def _disk(monkeypatch, free) -> list:
    asked = []

    def usage(path):
        asked.append(Path(path))
        if isinstance(free, Exception):
            raise free
        return SimpleNamespace(total=10**15, used=0, free=free)

    monkeypatch.setattr(shutil, "disk_usage", usage)
    return asked


def test_the_download_the_unpacked_file_and_the_index_must_fit_together(target, v2, monkeypatch):
    files = split_zip("cache.sqlite3", v2, 4000)
    needed = sum(len(f) for f in files.values()) + len(v2) + len(v2) // 4
    _disk(monkeypatch, needed)
    assert _plan(target, FakeOpener(files))["ok"] is True
    _disk(monkeypatch, needed - 1)
    plan = _plan(target, FakeOpener(files))
    assert plan["ok"] is False and plan["reason"] == "disk_space" and plan["would_fail"] is True
    assert plan["disk"] == {"needed_bytes": needed, "free_bytes": needed - 1}
    opener = FakeOpener(files)
    real = pr.run(str(target), dry_run=False, opener=opener)
    assert real["reason"] == "disk_space" and real["status"] == "refused" and real["needed_bytes"] == needed
    assert all(method != "GET" for method, _ in opener.calls) and (target / "cache.sqlite3").read_bytes() == OLD


def test_without_a_readable_directory_the_download_alone_must_fit_and_the_rest_is_checked_before_unpacking(target, v2, monkeypatch):
    files = split_zip("cache.sqlite3", v2, 4000)
    packed = sum(len(f) for f in files.values())
    _disk(monkeypatch, packed - 1)
    assert pr.run(str(target), dry_run=True, opener=FakeOpener(files, ranges=False))["reason"] == "disk_space"
    _disk(monkeypatch, len(v2) + len(v2) // 4 - 1)
    inflated = []
    monkeypatch.setattr(pr, "_inflate", lambda *a: inflated.append(a))
    real = pr.run(str(target), dry_run=False, opener=FakeOpener(files, ranges=False))
    assert real["reason"] == "disk_space" and real["status"] == "failed" and inflated == []


def test_the_free_space_is_asked_of_the_nearest_existing_folder(tmp_path, monkeypatch):
    asked = _disk(monkeypatch, 5)
    assert pr._free_bytes(tmp_path / "a" / "b") == 5 and asked == [tmp_path]


def test_an_unknown_free_space_is_not_a_pass(target, v2, monkeypatch):
    _disk(monkeypatch, OSError("no answer"))
    plan = _plan(target, FakeOpener(single_files("cache.sqlite3", v2)))
    assert plan["ok"] is False and plan["status"] == "check_incomplete" and "disk space" in plan["message"]


# ------------------------------------------------------------------ zip64

@pytest.mark.parametrize("segment", [None, 4000])
@pytest.mark.parametrize("end64,member64", [(True, True), (True, False), (False, True)])
def test_a_zip64_archive_is_read(target, v2, segment, end64, member64):
    files = zip64_files("cache.sqlite3", v2, segment, end64=end64, member64=member64)
    assert _plan(target, FakeOpener(files))["archive"]["unpacked_bytes"] == len(v2)
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(files))
    assert result["ok"] is True and result["unpacked_bytes"] == len(v2)


@pytest.mark.parametrize("change,reason", [
    ({"size": 13_000_000_000, "local_size": 13_000_000_000}, "member_too_large"),
    ({"size": 2**64 - 1, "local_size": 2**64 - 1}, "member_too_large"),
    ({"local_size": 5}, "archive_invalid"), ({"packed": 2**63}, "archive_invalid"), ({"offset": 2**64 - 1}, "archive_invalid"),
    ({"offset": 10}, "archive_invalid"), ({"extra_id": 7}, "archive_invalid"), ({"cut_extra": 8}, "archive_invalid"),
    ({"disk": 3}, "segment_count_mismatch"), ({"entries": 2**40}, "too_many_members"), ({"entries": 2}, "archive_invalid"),
    ({"entries": 0}, "unexpected_member"), ({"cd_size": 2**40}, "archive_invalid"), ({"cd_offset": 2**64 - 1}, "archive_invalid"),
    ({"no_locator": True}, "archive_invalid"), ({"locator_disk": 2**31}, "archive_invalid"), ({"locator_offset": 2**64 - 1}, "archive_invalid"),
    ({"locator_offset": 1}, "archive_invalid"),
])
def test_a_wrong_zip64_value_is_refused_with_the_same_checks(target, v2, change, reason):
    _refused_both_ways(target, zip64_files("cache.sqlite3", v2, change=change), reason)


def test_a_local_header_whose_sizes_differ_from_the_directory_is_refused(target, v2):
    data = bytearray(single_files("cache.sqlite3", v2)["cache.zip"])
    struct.pack_into("<I", data, 22, len(v2) - 1)
    _refused_both_ways(target, {"cache.zip": bytes(data)}, "archive_invalid")


def test_a_local_header_that_leaves_the_sizes_to_a_data_descriptor_is_read(target, v2):
    data = bytearray(single_files("cache.sqlite3", v2, flags=8)["cache.zip"])
    struct.pack_into("<II", data, 18, 0, 0)
    assert pr.run(str(target), dry_run=False, opener=FakeOpener({"cache.zip": bytes(data)}))["ok"] is True


# ------------------------------------------------------------------ after a refresh: is the new file read?

def test_a_refresh_into_the_default_place_needs_no_setting(place, v2):
    result = pr.run(None, dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["target_path"] == str(place.resolve()) and result["read_without_setting"] is True
    assert "set_env" not in result and "nothing has to be set" in result["message"]
    assert pi.filter_parts(None, category="Diodes")["index"]["path_source"] == "default place"


def test_a_refresh_elsewhere_names_the_variable_to_set(target, v2):
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["read_without_setting"] is False and result["set_env"] == {pi.ENV_VAR: str(target / "cache.sqlite3")}


def test_a_variable_that_names_another_file_is_said_even_for_the_default_place(place, v2, monkeypatch, tmp_path):
    monkeypatch.setenv(pi.ENV_VAR, str(build_fixture(tmp_path / "other.sqlite3")))
    result = pr.run(None, dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["read_without_setting"] is False and pi.ENV_VAR in result["message"]


def test_a_variable_that_already_names_the_new_file_needs_nothing(target, v2, monkeypatch):
    monkeypatch.setenv(pi.ENV_VAR, str(target / "cache.sqlite3"))
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["read_without_setting"] is True and "set_env" not in result


def test_the_result_does_not_name_the_temporary_file(target, v2):
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert pr.TEMP_PREFIX not in repr(result) and result["index"]["file"] == "cache.sqlite3"
    assert result["index"]["index_date"] == FIXTURE_DATE.date().isoformat() and NEWEST > 0


# ------------------------------------------------------------------ review round 1

@pytest.mark.parametrize("reason", ["too_many_segments", "archive_missing"])
def test_what_the_probe_refuses_is_refused_before_the_download(target, v2, monkeypatch, reason):
    files = split_zip("cache.sqlite3", v2, 4000)
    if reason == "archive_missing":
        del files["cache.zip"]
    else:
        monkeypatch.setattr(pr, "MAX_SEGMENTS", 2)
    opener = FakeOpener(files)
    real = pr.run(str(target), dry_run=False, opener=opener)
    assert real["reason"] == reason and real["status"] == "refused" and real["downloaded_bytes"] == 0
    assert all(method != "GET" for method, _ in opener.calls) and (target / "cache.sqlite3").read_bytes() == OLD


def test_a_passing_probe_error_does_not_stop_a_real_run(target, v2):
    def answer(url, method, body):
        if method == "HEAD":
            raise urllib.error.HTTPError(url, 503, "Unavailable", {}, None)
        return FakeResponse(url, body)

    real = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2), overrides={"cache.zip": answer}))
    assert real["ok"] is True and any("503" in n for n in real["notes"])


def test_the_search_index_is_sorted_in_memory_not_on_an_unchecked_disk(tmp_path, v2, monkeypatch):
    """SQLite sorts in the system's temp folder otherwise, which may be a small disk nobody asked about."""
    path = tmp_path / "copy.sqlite3"
    path.write_bytes(v2)
    done = []
    real = sqlite3.connect

    class Spy:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *a):
            if sql == pr.SEARCH_INDEX:
                done.append(self.conn.execute("PRAGMA temp_store").fetchone()[0])
            return self.conn.execute(sql, *a)

        def close(self):
            self.conn.close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: Spy(real(*a, **kw)))
    assert pr._add_search_index(path) is True and done == [2]  # 2 = MEMORY


def test_too_little_memory_for_the_search_index_keeps_the_old_file(target, v2, monkeypatch):
    real = sqlite3.connect

    class Full:
        def __init__(self, conn):
            self.conn = conn

        def execute(self, sql, *a):
            if sql == pr.SEARCH_INDEX:
                raise MemoryError
            return self.conn.execute(sql, *a)

        def close(self):
            self.conn.close()

    monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: Full(real(*a, **kw)) if "mode=rw" in str(a[0]) else real(*a, **kw))
    result = pr.run(str(target), dry_run=False, opener=FakeOpener(single_files("cache.sqlite3", v2)))
    assert result["reason"] == "search_index_failed" and "memory" in result["message"]
    assert (target / "cache.sqlite3").read_bytes() == OLD and [p.name for p in target.iterdir()] == ["cache.sqlite3"]


def test_the_layout_of_a_wal_mode_file_is_read(target, v2):
    data = bytearray(v2)
    data[18:20] = b"\x02\x02"
    assert _plan(target, FakeOpener(single_files("cache.sqlite3", bytes(data))))["archive"]["layout"] == "source-db-v2"


def test_a_range_header_without_status_206_is_not_trusted(target, v2):
    class Says200(FakeOpener):
        def open(self, request, timeout=None):
            response = super().open(request, timeout)
            response.status = 200
            return response

    plan = _plan(target, Says200(single_files("cache.sqlite3", v2)))
    assert plan["status"] == "check_incomplete" and "did not answer the range request" in plan["message"]


def test_a_probe_that_ends_on_another_host_stops_a_real_run_before_the_download(target, v2):
    opener = FakeOpener(single_files("cache.sqlite3", v2), overrides={
        "cache.zip": lambda url, method, body: FakeResponse(url, body, final_url="https://evil.example/x")})
    real = pr.run(str(target), dry_run=False, opener=opener)
    assert real["reason"] == "url_refused" and real["downloaded_bytes"] == 0
    assert all(method != "GET" for method, _ in opener.calls) and (target / "cache.sqlite3").read_bytes() == OLD
