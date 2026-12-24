"""The second jlcparts layout, source-db-v2 (issue 633): the reader gives the same answer for the same part as on the
older layout, and a part the index marks as no longer present is never offered. Small hand-built files, no network."""

from __future__ import annotations

import json
import sqlite3
from datetime import timedelta
from pathlib import Path

import pytest

from boardproof.sourcing import parts_index as pi
from tests._parts_index_fixture import FIXTURE_DATE, NEWEST, build_fixture, build_fixture_v2, jlc_row, use_default_place

OHM = "Ω"


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.delenv(pi.ENV_VAR, raising=False)
    monkeypatch.setattr(pi, "_now", lambda: FIXTURE_DATE + timedelta(days=1))


@pytest.fixture
def both(tmp_path):
    return str(build_fixture(tmp_path / "old.sqlite3")), str(build_fixture_v2(tmp_path / "new.sqlite3"))


def refusal(fn, *a, **kw) -> dict:
    with pytest.raises(pi.IndexRefusal) as err:
        fn(*a, **kw)
    return err.value.as_result()


def ids(result) -> list[int]:
    return [int(i["part"]["lcsc_id"][1:]) for i in result["items"]]


def _answer(fn, *a, **kw) -> dict:
    try:
        out = fn(*a, **kw)
    except pi.IndexRefusal as exc:
        out = exc.as_result()
    index = out.pop("index", None)
    if index:
        out["dates"] = (index["index_date"], index["oldest_part_date"], index["part_count"], index["index_stale"])
    return out


@pytest.mark.parametrize("query", [
    {}, {"limit": 40}, {"category": "Resistors", "limit": 40}, {"category": "resistors", "sort_by": "price", "price_quantity": 1000},
    {"category": "Capacitors", "subcategory": "Aluminum Electrolytic Capacitors - SMD"},
    {"category": "Resistors", "attributes": [{"name": "Resistance", "value": "10k"}]},
    {"category": "Resistors", "attributes": [{"name": "Resistance", "op": "ge", "value": "33k"}, {"name": "Tolerance", "op": "le", "value": "2%"}]},
    {"category": "Capacitors", "attributes": [{"name": "Capacitance", "value": "0.1uF"}], "min_stock": 1, "package": "0603"},
    {"category": "Diodes", "limit": 40}, {"category": "Diodes", "max_price": 0.045, "sort_by": "price", "sort_order": "desc"},
    {"tiers": ["basic"], "limit": 40}, {"tiers": ["preferred"]}, {"tiers": ["extended"], "limit": 40}, {"tiers": ["basic", "extended"], "limit": 40},
    {"manufacturer": "yageo"}, {"manufacturer": "Samsung Electro-Mechanics", "limit": 40}, {"text": "nexperia"}, {"text": "C1003"},
    {"text": "0603 10k"}, {"package": "nope"}, {"manufacturer": "Unknown"}, {"package": "060"}, {"manufacturer": "Pana"},
    {"category": "Nope"}, {"category": "Capacitors", "subcategory": "Nope"},
    {"category": "Resistors", "attributes": [{"name": "Capacitance", "value": "1uF"}]},
    {"category": "Resistors", "sort_by": "lcsc", "limit": 3, "offset": 4},
])
def test_filter_parts_gives_the_same_answer_on_both_layouts(both, query):
    old, new = both
    expected = _answer(pi.filter_parts, old, **query)
    assert _answer(pi.filter_parts, new, **query) == expected
    assert expected["ok"] is True or expected["reason"].startswith("unknown_")


@pytest.mark.parametrize("query", [
    {}, {"category": "Resistors"}, {"category": "Capacitors"}, {"category": "Diodes", "max_values": 1},
    {"category": "Capacitors", "subcategory": "Aluminum Electrolytic Capacitors - SMD"},
    {"category": "Resistors", "attributes": ["Resistance"]}, {"category": "Resistors", "attributes": ["Nope"]},
    {"category": "Nope"}, {"category": "Diodes", "subcategory": "Nope"},
])
def test_list_filters_gives_the_same_answer_on_both_layouts(both, query):
    old, new = both
    assert _answer(pi.list_filters, new, **query) == _answer(pi.list_filters, old, **query)


def test_the_answer_names_the_layout_and_the_dates(both):
    for path, layout in zip(both, ("components", "source-db-v2"), strict=True):
        index = pi.filter_parts(path, category="Resistors", limit=1)["index"]
        assert index["layout"] == layout and index["index_date"] == "2026-11-15" and index["oldest_part_date"] == "2026-11-11"
        assert index["path"] == path and index["path_source"] == "index_path"


def test_each_item_carries_its_own_date(both):
    for path in both:
        items = pi.filter_parts(path, category="Resistors", sort_by="lcsc", limit=2)["items"]
        assert [i["data_date"] for i in items] == ["2026-11-15", "2026-11-14"]


@pytest.mark.parametrize("stamp", [0, -5, 10**30])
def test_an_item_without_a_readable_date_says_null(tmp_path, stamp):
    p = build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9001, fetched_at=min(stamp, 2**62), mfr="ODD-1"),))
    (item,) = pi.filter_parts(str(p), text="ODD-1")["items"]
    assert item["data_date"] is None


# ------------------------------------------------------------------ present

@pytest.mark.parametrize("present", [0, 2, -1])
def test_a_part_that_is_not_present_is_left_out_everywhere_and_counted(tmp_path, present):
    gone = jlc_row(9002, present=present, mfr="GONE-1", stock=99999, category="Withdrawn", subcategory="Only gone",
                   manufacturer="Gone Inc", package="GONE-PKG")
    also = jlc_row(9003, present=present, mfr="GONE-2", stock=99999, attributes='{"Gone Attribute":"1A"}', fetched_at=NEWEST + 864000)
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(gone, also)))
    assert pi.filter_parts(p, text="GONE")["total_count"] == 0
    assert pi.filter_parts(p, text="C9002")["total_count"] == 0
    listed = pi.list_filters(p)
    assert "Withdrawn" not in [c["category"] for c in listed["categories"]]
    assert refusal(pi.filter_parts, p, category="Withdrawn")["reason"] == "unknown_category"
    assert pi.list_filters(p, category="Diodes")["parts_in_scope"] == 7
    assert refusal(pi.filter_parts, p, category="Diodes", attributes=[{"name": "Gone Attribute", "value": "1A"}])["reason"] == "unknown_attribute"
    assert listed["index"]["part_count"] == 34 and listed["index"]["withdrawn_parts"] == 2
    assert "left out" in listed["index"]["withdrawn_note"] and listed["index"]["index_date"] == "2026-11-15"
    hints = pi.filter_parts(p, package="GONE", manufacturer="Gone")["hints"]
    assert hints == {"packages_containing": [], "manufacturers_containing": []}


def test_an_index_without_withdrawn_parts_does_not_mention_them(both):
    assert all("withdrawn_parts" not in pi.list_filters(p)["index"] for p in both)


# ------------------------------------------------------------------ the value forms of this layout

@pytest.mark.parametrize("price,expected", [
    ("1-999:0.0043,1000-2999:0.0032,3000-:0.0022", [(1, 0.0043), (1000, 0.0032), (3000, 0.0022)]),
    ("1-:5e-05", [(1, 5e-05)]), ("10-:1,1-9:2", [(1, 2.0), (10, 1.0)]), ("", []), (None, []), (5, []),
    ("1-9:0.1,broken", []), ("1-9:0.1,10-:", []), ("1-9:nan", []), ("1-9:inf", []), ("1-9:-1", []), ("0-9:1", []),
    ("1:0.5", []), ("a-b:1", []), ("1-9:0.1,", [(1, 0.1)]), ("1_0-:1", []), ("1-9:" + "9" * 400, []), ("9" * 5000 + "-:1", []),
])
def test_the_price_text_is_read_whole_or_not_at_all(price, expected):
    assert pi._price_text_tiers(price) == expected


def test_a_part_with_a_broken_price_text_has_no_price(tmp_path):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9004, mfr="ODDPRICE", price="1-9:0.1,x"),)))
    (item,) = pi.filter_parts(p, text="ODDPRICE")["items"]
    assert item["part"]["price_breaks"] == []
    assert pi.filter_parts(p, text="ODDPRICE", max_price=5)["excluded_without_price"] == 1


@pytest.mark.parametrize("library_type", ["", "consigned"])
def test_an_unknown_library_type_is_no_tier_not_extended(tmp_path, library_type):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9005, mfr="ODDTIER", library_type=library_type),)))
    (item,) = pi.filter_parts(p, text="ODDTIER")["items"]
    assert item["part"]["jlcpcb_class"] is None and item["part"]["jlcpcb_basic"] is None
    assert pi.filter_parts(p, text="ODDTIER", tiers=["basic", "preferred", "extended"])["total_count"] == 0


def test_the_whole_product_record_in_lcsc_components_is_not_taken_for_attributes(tmp_path):
    record = {"number": "C9006", "title": "X", "url": "https://example.invalid/x", "quantity": 5, "whs-zh": 350, "weight": "0.1"}
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9006, mfr="RECORD", attributes='{"Forward Current":"9A"}'),)))
    conn = sqlite3.connect(p)
    conn.execute("INSERT INTO lcsc_components VALUES (9006, 1, 'Nexperia', ?, NULL, NULL)", (json.dumps(record),))
    conn.commit()
    conn.close()
    (item,) = pi.filter_parts(p, text="RECORD")["items"]
    assert item["attributes"] == {"Forward Current": "9A"}
    names = {a["name"] for a in pi.list_filters(p, category="Diodes")["attributes"]}
    assert names == {"Forward Current", "Reverse Voltage"}


def test_the_jlcpcb_value_wins_and_a_dash_does_not(both):
    r = pi.filter_parts(both[1], text="OVERRIDE-1")
    assert r["items"][0]["attributes"] == {"Resistance": "33k" + OHM, "Tolerance": "±2%", "Power Watts": "2W"}
    assert pi.merged_attributes_v2('{"R":"10k"}', '{"R":"33k"}') == {"R": "33k"}


def test_a_part_missing_in_lcsc_components_is_read(tmp_path):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9007, mfr="ALONE", manufacturer=""),)))
    (item,) = pi.filter_parts(p, text="ALONE")["items"]
    assert item["part"]["manufacturer"] == "" and item["attributes"] is None


def test_parts_without_a_category_name_are_counted_not_listed(tmp_path):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9008, category="", subcategory="", mfr="NOCAT"),)))
    r = pi.list_filters(p)
    assert "" not in [c["category"] for c in r["categories"]]
    assert r["parts_without_category"]["parts"] == 1 and "text" in r["parts_without_category"]["note"]
    assert "" not in refusal(pi.filter_parts, p, category="Nope")["valid_categories"]
    assert pi.filter_parts(p, text="NOCAT")["total_count"] == 1


def test_category_names_that_differ_only_in_case_are_read_together(tmp_path):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", extra_rows=(jlc_row(9009, category="DIODES", subcategory="schottky diodes"),)))
    assert pi.filter_parts(p, category="Diodes")["total_count"] == 8
    assert pi.filter_parts(p, category="diodes", subcategory="Schottky Diodes")["total_count"] == 8


# ------------------------------------------------------------------ which layout a file has

@pytest.mark.parametrize("sql,needle", [
    ("UPDATE meta SET value = 'source-db-v3'", "source-db-v3"), ("DELETE FROM meta", "meta"), ("DROP TABLE meta", "meta"),
    ("ALTER TABLE jlc_components DROP COLUMN present", "present"), ("DROP TABLE lcsc_components", "lcsc_components"),
])
def test_a_layout_the_reader_does_not_know_is_refused(tmp_path, sql, needle):
    p = str(build_fixture_v2(tmp_path / "n.sqlite3", sql=sql))
    r = refusal(pi.filter_parts, p)
    assert r["reason"] == "index_schema_unsupported" and needle in r["message"]


def test_a_file_of_neither_layout_names_both(tmp_path):
    p = tmp_path / "t.sqlite3"
    conn = sqlite3.connect(p)
    conn.execute("CREATE TABLE other (x INTEGER)")
    conn.commit()
    conn.close()
    r = refusal(pi.filter_parts, str(p))
    assert r["reason"] == "index_schema_unsupported" and "jlc_components" in r["message"] and "components" in r["missing"]


# ------------------------------------------------------------------ large scopes

def test_the_candidate_limit_holds_the_largest_real_subcategory():
    """The published file of 2026-12-22 has 867,615 chip resistors in one subcategory; they cannot be narrowed further."""
    assert pi.MAX_CANDIDATES >= 1_000_000


def test_a_refused_scope_names_the_subcategories_to_choose_from(both, monkeypatch):
    monkeypatch.setattr(pi, "MAX_CANDIDATES", 12)
    for path in both:
        r = refusal(pi.list_filters, path, category="Capacitors")
        assert r["reason"] == "too_many_candidates" and r["candidates"] == 14
        assert r["subcategories"] == [{"name": "Aluminum Electrolytic Capacitors - SMD", "parts": 4},
                                      {"name": "Multilayer Ceramic Capacitors MLCC - SMD/SMT", "parts": 10}]


@pytest.mark.parametrize("query,count", [({"category": "Resistors", "min_stock": 1}, 12), ({"text": "schottky"}, 7), ({"tiers": ["basic"]}, 17)])
def test_a_filtered_query_over_the_limit_is_refused_with_its_count(both, monkeypatch, query, count):
    for path in both:
        monkeypatch.setattr(pi, "MAX_CANDIDATES", count)
        assert pi.filter_parts(path, **query)["total_count"] == count
        monkeypatch.setattr(pi, "MAX_CANDIDATES", count - 1)
        r = refusal(pi.filter_parts, path, **query)
        assert r["reason"] == "too_many_candidates" and r["candidates"] == count


@pytest.mark.parametrize("more", [{}, {"min_stock": 1}])
def test_filter_parts_names_the_subcategories_of_a_category_over_the_limit(both, monkeypatch, more):
    monkeypatch.setattr(pi, "MAX_CANDIDATES", 5)
    for path in both:
        r = refusal(pi.filter_parts, path, category="Capacitors", **more)
        assert r["reason"] == "too_many_candidates" and [s["parts"] for s in r["subcategories"]] == [4, 10]
        one = refusal(pi.filter_parts, path, category="Capacitors", subcategory="Multilayer Ceramic Capacitors MLCC - SMD/SMT")
        assert "subcategories" not in one


def test_a_filter_narrows_a_scope_that_is_too_large_as_a_whole(both, monkeypatch):
    monkeypatch.setattr(pi, "MAX_CANDIDATES", 12)
    query = {"category": "Resistors", "package": "0402", "attributes": [{"name": "Resistance", "value": "10k"}]}
    for path in both:
        assert ids(pi.filter_parts(path, **query)) == [1001]
        # the name is not among the narrowed parts, and the whole scope is too large to look it up: refused, not "no results"
        r = refusal(pi.filter_parts, path, **{**query, "attributes": [{"name": "Resistence", "value": "10k"}]})
        assert r["reason"] == "too_many_candidates"


def test_a_valid_name_absent_from_the_narrowed_parts_is_no_result_not_unknown(both):
    for path in both:
        r = pi.filter_parts(path, category="Diodes", text="NOATTR-1", attributes=[{"name": "Forward Current", "value": "1A"}])
        assert r["status"] == "no_results" and r["excluded_without_attribute"] == {"Forward Current": 1}


def test_a_replaced_file_is_read_anew(tmp_path):
    p = tmp_path / "n.sqlite3"
    build_fixture_v2(p)
    assert pi.list_filters(str(p))["index"]["part_count"] == 34
    other = build_fixture_v2(tmp_path / "o.sqlite3", extra_rows=(jlc_row(9010),))
    other.replace(p)
    assert pi.list_filters(str(p))["index"]["part_count"] == 35


# ------------------------------------------------------------------ the default place of refresh_parts_index

@pytest.fixture
def place(monkeypatch, tmp_path):
    return use_default_place(monkeypatch, tmp_path)


def test_the_default_place_is_read_without_a_setting_and_named(place):
    place.parent.mkdir(parents=True)
    build_fixture_v2(place)
    for result in (pi.filter_parts(None, category="Resistors"), pi.list_filters(None)):
        assert result["ok"] is True
        assert result["index"]["path"] == str(place) and result["index"]["path_source"] == "default place"


def test_no_index_anywhere_names_the_place_that_was_looked_at(place):
    r = refusal(pi.filter_parts, None)
    assert r["reason"] == "index_not_configured" and str(place) in r["message"].replace("\\\\", "\\") and r["default_path"] == str(place)
    assert "refresh_parts_index" in r["how_to_get"]


def test_the_variable_and_the_argument_win_over_the_default_place(place, tmp_path, monkeypatch):
    place.parent.mkdir(parents=True)
    build_fixture_v2(place)
    other = build_fixture(tmp_path / "other.sqlite3")
    monkeypatch.setenv(pi.ENV_VAR, str(other))
    index = pi.list_filters(None)["index"]
    assert index["path"] == str(other) and index["path_source"] == pi.ENV_VAR
    index = pi.list_filters(str(place))["index"]
    assert index["path"] == str(place) and index["path_source"] == "index_path"


def test_a_variable_that_names_no_file_is_refused_not_replaced_by_the_default(place, tmp_path, monkeypatch):
    place.parent.mkdir(parents=True)
    build_fixture_v2(place)
    monkeypatch.setenv(pi.ENV_VAR, str(tmp_path / "gone.sqlite3"))
    r = refusal(pi.list_filters, None)
    assert r["reason"] == "index_not_found" and pi.ENV_VAR in r["message"] and "default place" in r["message"]


def test_a_default_place_on_a_network_share_is_refused_unread(monkeypatch):
    monkeypatch.setattr(pi, "default_target_dir", lambda: Path("//server/share"))
    if not str(pi.default_target_dir()).startswith(("//", "\\\\")):
        pytest.skip("this platform folds the leading slashes")
    assert refusal(pi.list_filters, None)["reason"] == "index_path_refused"


def test_no_home_folder_is_a_refusal_not_a_crash(monkeypatch):
    def nowhere():
        raise RuntimeError("Could not determine home directory.")

    monkeypatch.setattr(pi, "default_target_dir", nowhere)
    r = refusal(pi.list_filters, None)
    assert r["reason"] == "index_not_configured" and r["default_path"] is None


@pytest.mark.parametrize("when", ["before connect", "after connect"])
def test_a_file_replaced_while_it_is_opened_is_not_remembered_under_the_new_key(tmp_path, monkeypatch, when):
    p = build_fixture_v2(tmp_path / "n.sqlite3")
    other = build_fixture_v2(tmp_path / "o.sqlite3", extra_rows=(jlc_row(9010),))
    real = sqlite3.connect

    def connect(*a, **kw):
        if when == "before connect":
            other.replace(p)
        conn = real(*a, **kw)
        if when == "after connect":
            conn.execute("SELECT * FROM meta").fetchall()
            other.replace(p)
        return conn

    monkeypatch.setattr(sqlite3, "connect", connect)
    try:
        conn, layout = pi.open_index(str(p))
    except PermissionError:
        pytest.skip("this system does not replace an open file")
    monkeypatch.setattr(sqlite3, "connect", real)
    assert layout.file_key is None  # which of the two files was opened is not known
    pi.summarise(conn, layout)
    conn.close()
    assert pi.list_filters(str(p))["index"]["part_count"] == 35
