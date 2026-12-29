"""Tests for archived backlog P1-08 (datasheet fetch + inspection).

inspect_datasheet is tested against real, saved datasheet PDFs (see
tests/fixtures/datasheets/) rather than synthetic ones, per docs/TESTING.md
level 3 -- real vendor PDFs exercise real formatting quirks a hand-built
minimal PDF wouldn't. fetch_datasheet is tested against a live URL when
network access is available (set NETWORK_TESTS=1), skipped by default so
the fast test run doesn't depend on external connectivity.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from boardproof.sourcing.datasheet import fetch_datasheet, inspect_datasheet

FIXTURES = Path(__file__).parent / "fixtures" / "datasheets"

NETWORK_TESTS = os.environ.get("NETWORK_TESTS") == "1"

# The vendor PDFs are third-party files and are left out of the public export (publish-prep ticket 03);
# the tests that read them skip there, and the export adds a matching entry to scripts/known-skips.toml.
requires_vendor_pdfs = pytest.mark.skipif(
    not (FIXTURES / "lm358_opamp.pdf").is_file(),
    reason="the vendor datasheet PDFs are third-party files and are not in the public export",
)


@requires_vendor_pdfs
def test_inspect_opamp_datasheet_finds_pin_and_ratings_tables():
    result = inspect_datasheet(FIXTURES / "lm358_opamp.pdf")
    assert result["status"] in ("ok", "no_structured_tables_found")
    assert result["page_count"] > 0
    # A real op-amp datasheet has both a pin-out table and an absolute
    # maximum ratings table -- if extraction can't find either, the
    # heuristics are too weak to be useful and that's a real failure.
    assert result["pin_tables"] or result["absolute_max_ratings_tables"]


@requires_vendor_pdfs
def test_inspect_ldo_datasheet_finds_something_structured():
    result = inspect_datasheet(FIXTURES / "ncv7691_ldo.pdf")
    assert result["page_count"] > 0
    assert result["status"] == "ok"
    assert result["pin_tables"] or result["absolute_max_ratings_tables"] or result["package_dimension_tables"]


@requires_vendor_pdfs
def test_inspect_diode_datasheet_finds_something_structured():
    result = inspect_datasheet(FIXTURES / "pmeg2005ej_diode.pdf")
    assert result["page_count"] > 0
    assert result["status"] == "ok"
    assert result["pin_tables"] or result["absolute_max_ratings_tables"] or result["package_dimension_tables"]


@requires_vendor_pdfs
def test_inspect_datasheet_query_filters_tables():
    unfiltered = inspect_datasheet(FIXTURES / "ncv7691_ldo.pdf")
    total_unfiltered = (
        len(unfiltered["pin_tables"])
        + len(unfiltered["absolute_max_ratings_tables"])
        + len(unfiltered["package_dimension_tables"])
    )
    filtered = inspect_datasheet(FIXTURES / "ncv7691_ldo.pdf", query="a-string-unlikely-to-appear-xyzzy")
    total_filtered = (
        len(filtered["pin_tables"])
        + len(filtered["absolute_max_ratings_tables"])
        + len(filtered["package_dimension_tables"])
    )
    assert total_filtered == 0
    assert total_unfiltered > 0


def test_inspect_datasheet_missing_file_is_incomplete_not_an_exception():
    result = inspect_datasheet(FIXTURES / "does_not_exist.pdf")
    assert result["status"] == "incomplete"
    assert "not found" in result["reason"]


def test_inspect_datasheet_non_pdf_file_reports_incomplete_not_exception(tmp_path):
    bogus = tmp_path / "not_a_pdf.pdf"
    bogus.write_text("this is not a pdf")
    result = inspect_datasheet(bogus)
    assert result["status"] == "incomplete"


def test_fetch_datasheet_rejects_non_pdf_response_without_writing_garbage(tmp_path):
    # A URL that returns HTML (bot-block/redirect page) should be reported
    # explicitly, not silently saved as a ".pdf" file full of HTML.
    result = fetch_datasheet("https://example.com/", tmp_path)
    if result["status"] == "incomplete" and "request failed" in result.get("reason", ""):
        pytest.skip("no network access in this sandbox")
    assert result["status"] == "incomplete"
    assert not any(tmp_path.iterdir())


@pytest.mark.skipif(not NETWORK_TESTS, reason="set NETWORK_TESTS=1 to run live-network fetch tests")
def test_fetch_datasheet_real_pdf(tmp_path):
    result = fetch_datasheet("https://www.ti.com/lit/ds/symlink/lm358.pdf", tmp_path)
    assert result["status"] == "ok"
    assert Path(result["path"]).exists()
    assert result["bytes"] > 1000


def _flight_html(
    lcsc: str,
    mpn: str,
    brand: str,
    signed_url: str,
    *,
    t_id: str = "21",
    t_len_override: int | None = None,
    prefix_t_record: str = "",
    ref_id: str | None = None,
) -> str:
    """Build a minimal Next.js Flight HTML payload matching the measured JLCPCB partdetail framing."""
    import json

    t_len = t_len_override if t_len_override is not None else len(signed_url.encode("utf-8"))
    ref = t_id if ref_id is None else ref_id
    payload = (
        f"{prefix_t_record}"
        f"{t_id}:T{t_len:x},{signed_url}:"
        f'{{"componentCode":"{lcsc}","componentModelEn":"{mpn}","componentBrandEn":"{brand}",'
        f'"dataManualFileAccessIdUrl":"${ref}"}}'
    )
    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


def _fake_stream(routes: dict[str, tuple[int, str, bytes] | list[bytes] | Exception]):
    from contextlib import contextmanager

    class _Resp:
        def __init__(self, status_code: int, content_type: str, body: bytes | list[bytes]) -> None:
            self.status_code = status_code
            self.headers = {"content-type": content_type}
            self._chunks = [body] if isinstance(body, bytes) else body

        def iter_bytes(self):
            for chunk in self._chunks:
                if chunk == "cut":
                    import httpx

                    raise httpx.ReadError("connection cut")
                yield chunk

    @contextmanager
    def _stream(method, url, **kwargs):
        if url not in routes:
            raise AssertionError(f"unexpected URL requested: {url}")
        entry = routes[url]
        if isinstance(entry, Exception):
            raise entry
        yield _Resp(*entry)

    return _stream


def test_fetch_datasheet_by_lcsc_downloads_pdf_and_redacts_signed_url(tmp_path, monkeypatch):
    import httpx

    signed = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/12345-C20069112.pdf?x-oss-signature=secret"
    pdf_bytes = b"%PDF-1.7\nfake datasheet bytes\n"
    routes = {
        "https://jlcpcb.com/partdetail/C20069112": (
            200,
            "text/html",
            _flight_html("C20069112", "MPR2617-150K", "COILMX", signed).encode("utf-8"),
        ),
        signed: (200, "application/octet-stream", pdf_bytes),
    }
    monkeypatch.setattr(httpx, "stream", _fake_stream(routes))

    res = fetch_datasheet("c20069112", tmp_path)
    assert res["status"] == "ok"
    assert res["source"] == "jlcpcb_partdetail"
    assert res["lcsc_id"] == "C20069112"
    assert res["part_number"] == "MPR2617-150K"
    assert res["manufacturer"] == "COILMX"
    assert Path(res["path"]).name == "C20069112.pdf"
    assert Path(res["path"]).read_bytes() == pdf_bytes
    assert "url" not in res
    assert "secret" not in str(res)


def test_fetch_datasheet_batch_mixed_items_and_partial_status(tmp_path, monkeypatch):
    import httpx

    signed = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/999-C20069112.pdf?sig=tok"
    direct = "https://example.org/docs/part.pdf"
    routes = {
        "https://jlcpcb.com/partdetail/C20069112": (
            200,
            "text/html",
            _flight_html("C20069112", "MPR2617-150K", "COILMX", signed).encode("utf-8"),
        ),
        signed: (200, "application/octet-stream", b"%PDF-1.4 ok"),
        direct: (200, "text/html", b"<html>blocked</html>"),
    }
    monkeypatch.setattr(httpx, "stream", _fake_stream(routes))

    res = fetch_datasheet(output_dir=tmp_path, items=["C20069112", direct, "not-an-id"])
    assert res["status"] == "partial"
    assert res["counts"] == {"ok": 1, "incomplete": 2}
    assert [r["status"] for r in res["results"]] == ["ok", "incomplete", "incomplete"]
    assert res["results"][0]["part_number"] == "MPR2617-150K"
    assert "tok" not in str(res)
    assert list(p.name for p in tmp_path.iterdir()) == ["C20069112.pdf"]


@pytest.mark.parametrize(
    ("html_fn", "pdf_resp", "match"),
    [
        (lambda: "<html>changed layout</html>", None, "Flight"),
        (
            lambda: _flight_html(
                "C99999999",
                "WRONG-PART",
                "OTHER",
                "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C99999999.pdf?sig=x",
            ),
            None,
            "C99999999",
        ),
        (
            lambda: _flight_html(
                "C20069112",
                "MPR2617-150K",
                "COILMX",
                "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C11111111.pdf?sig=x",
            ),
            None,
            "C11111111",
        ),
        (
            lambda: _flight_html(
                "C20069112",
                "MPR2617-150K",
                "COILMX",
                "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C20069112.pdf?sig=x",
            ),
            (200, "text/html", b"<html>not a pdf</html>"),
            "not a PDF",
        ),
    ],
)
def test_fetch_datasheet_lcsc_failures_are_incomplete_and_write_nothing(tmp_path, monkeypatch, html_fn, pdf_resp, match):
    import httpx

    routes = {"https://jlcpcb.com/partdetail/C20069112": (200, "text/html", html_fn().encode("utf-8"))}
    if pdf_resp is not None:
        routes["https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C20069112.pdf?sig=x"] = pdf_resp
    monkeypatch.setattr(httpx, "stream", _fake_stream(routes))

    res = fetch_datasheet("C20069112", tmp_path)
    assert res["status"] == "incomplete"
    assert match in res["reason"]
    assert not any(tmp_path.iterdir())


def test_fetch_datasheet_rejects_empty_200_response_without_writing_file(tmp_path, monkeypatch):
    """Issue 587 review B2: 0-byte HTTP 200 must be incomplete and leave no file on disk."""
    import httpx

    url = "https://example.org/empty.pdf"
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", [])}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert not any(tmp_path.iterdir())


def test_fetch_datasheet_accepts_split_pdf_magic_header(tmp_path, monkeypatch):
    """Issue 587 review follow-up 2: first chunk shorter than 5 bytes must still pass."""
    import httpx

    url = "https://example.org/split.pdf"
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", [b"%P", b"DF-1.7\nok"])}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "ok"
    assert Path(res["path"]).read_bytes() == b"%PDF-1.7\nok"


def test_fetch_datasheet_lcsc_request_error_redacts_signed_url(tmp_path, monkeypatch):
    """Issue 587 review B3: RequestError carrying the signed URL must not leak it in reason."""
    import httpx

    signed = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C20069112.pdf?x-oss-signature=secret"
    routes = {
        "https://jlcpcb.com/partdetail/C20069112": (
            200,
            "text/html",
            _flight_html("C20069112", "MPR2617-150K", "COILMX", signed).encode("utf-8"),
        ),
        signed: httpx.ConnectError(f"failed connecting to {signed}"),
    }
    monkeypatch.setattr(httpx, "stream", _fake_stream(routes))
    res = fetch_datasheet("C20069112", tmp_path)
    assert res["status"] == "incomplete"
    assert "secret" not in str(res)
    assert "x-oss-signature" not in str(res)


def test_parse_jlcpcb_partdetail_rejects_truncated_t_record():
    """Issue 587 review B4: truncated T-record whose declared byte length exceeds available bytes must fail."""
    from boardproof.sourcing.datasheet import _parse_jlcpcb_partdetail

    signed = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/1-C20069112.pdf?sig=x"
    html = _flight_html("C20069112", "MPR2617-150K", "COILMX", signed, t_len_override=len(signed) + 500)
    res = _parse_jlcpcb_partdetail(html, "C20069112")
    assert res["status"] == "incomplete"


def test_parse_jlcpcb_partdetail_selects_t_record_referenced_by_component():
    """Issue 587 review B5: must use the T-record referenced by dataManualFileAccessIdUrl, not an earlier unrelated one."""
    from boardproof.sourcing.datasheet import _parse_jlcpcb_partdetail

    wrong = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/other.pdf?sig=wrong"
    right = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/smtDataManualFile/2-C20069112.pdf?sig=right"
    prefix = f"10:T{len(wrong.encode('utf-8')):x},{wrong}\n"
    html = _flight_html("C20069112", "MPR2617-150K", "COILMX", right, t_id="20", prefix_t_record=prefix, ref_id="20")
    res = _parse_jlcpcb_partdetail(html, "C20069112")
    assert res["status"] == "ok"
    assert res["signed_url"] == right


def test_parse_jlcpcb_partdetail_rejects_non_aliyuncs_oss_host():
    """Issue 587 review B6: spoofed jlc-prod-smt.oss-attacker.example host must be rejected."""
    from boardproof.sourcing.datasheet import _parse_jlcpcb_partdetail

    spoofed = "https://jlc-prod-smt.oss-attacker.example/1-C20069112.pdf?sig=x"
    html = _flight_html("C20069112", "MPR2617-150K", "COILMX", spoofed)
    res = _parse_jlcpcb_partdetail(html, "C20069112")
    assert res["status"] == "incomplete"


def test_fetch_datasheet_batch_limits_and_argument_validation(tmp_path):
    assert fetch_datasheet(url="C20069112", output_dir=tmp_path, items=["C2040"])["status"] == "incomplete"
    assert fetch_datasheet(output_dir=tmp_path, items=[])["status"] == "incomplete"
    assert fetch_datasheet(output_dir=tmp_path, items=[f"C{i}" for i in range(21)])["status"] == "incomplete"
    assert fetch_datasheet(output_dir=tmp_path)["status"] == "incomplete"
    assert fetch_datasheet(url="https://example.org/a.pdf", output_dir="")["status"] == "incomplete"


@pytest.mark.network
def test_fetch_datasheet_live_lcsc_c20069112(tmp_path):
    res = fetch_datasheet("C20069112", tmp_path)
    assert res["status"] == "ok", res
    assert res["source"] == "jlcpcb_partdetail"
    assert res["lcsc_id"] == "C20069112"
    assert res["bytes"] > 100_000
    assert Path(res["path"]).read_bytes().startswith(b"%PDF-")
    assert "url" not in res


# --------------------------------------------------------------------------- audit (issue 763)


@pytest.fixture(autouse=True)
def _offline_dns(request, monkeypatch):
    """Names resolve to one public address without the network; address literals and ``localhost`` stay what they are."""
    if request.node.get_closest_marker("network") or "real_pdf" in request.node.name:
        return
    import socket

    real = socket.getaddrinfo

    def fake(host, port, *args, **kwargs):
        if host == "localhost" or host.replace(".", "").isdigit() or ":" in host:
            return real(host, port, *args, **kwargs)
        address = "10.0.0.7" if host.endswith(".internal") else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake)


def test_batch_items_with_the_same_file_name_keep_both_documents(tmp_path, monkeypatch):
    import httpx

    a, b = "https://a.example.org/ds.pdf", "https://b.example.org/ds.pdf"
    monkeypatch.setattr(
        httpx, "stream", _fake_stream({a: (200, "application/pdf", b"%PDF-A"), b: (200, "application/pdf", b"%PDF-B")})
    )
    res = fetch_datasheet(output_dir=tmp_path, items=[a, b])
    assert [Path(r["path"]).read_bytes() for r in res["results"]] == [b"%PDF-A", b"%PDF-B"]
    (tmp_path / "plain").write_bytes(b"")  # a download gets the mode of any new file, not the 0600 of a temporary one
    assert {Path(r["path"]).stat().st_mode for r in res["results"]} == {(tmp_path / "plain").stat().st_mode}


@pytest.mark.parametrize("body", [b"<html>blocked</html>", [b"%PDF-part", "cut"]], ids=["not_a_pdf", "cut_off"])
def test_a_failed_download_writes_nothing_and_keeps_the_existing_file(tmp_path, monkeypatch, body):
    import httpx

    url = "https://example.org/ds.pdf"
    (tmp_path / "ds.pdf").write_bytes(b"%PDF-earlier")
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", body)}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert {p.name: p.read_bytes() for p in tmp_path.iterdir()} == {"ds.pdf": b"%PDF-earlier"}


@pytest.mark.parametrize("bad", ["https://example.org/" + "n" * 300 + ".pdf", "http://[bad"], ids=["long_name", "bad_url"])
def test_one_item_that_raises_does_not_lose_the_batch(tmp_path, monkeypatch, bad):
    import httpx

    good = "https://example.org/a.pdf"
    real = _fake_stream({good: (200, "application/pdf", b"%PDF-A"), bad: (200, "application/pdf", b"%PDF-B")})

    def stream(method, url, **kwargs):
        if url.startswith("http://["):
            raise httpx.InvalidURL("Invalid IPv6 URL")
        return real(method, url, **kwargs)

    monkeypatch.setattr(httpx, "stream", stream)
    res = fetch_datasheet(output_dir=tmp_path, items=[bad, good])
    assert [r["status"] for r in res["results"]] == ["incomplete", "ok"]


@pytest.mark.parametrize(
    "url",
    ["http://127.0.0.1/a.pdf", "http://localhost/a.pdf", "http://[::1]/a.pdf", "http://169.254.169.254/a.pdf", "https://nas.internal/a.pdf"],
)
def test_addresses_in_the_local_network_are_refused_before_a_request(tmp_path, monkeypatch, url):
    import httpx

    monkeypatch.setattr(httpx, "stream", _fake_stream({}))  # any request fails the test
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert "public address" in res["reason"]


def test_a_redirect_into_the_local_network_is_refused(tmp_path, monkeypatch):
    import httpx

    url = "https://example.org/a.pdf"
    real = _fake_stream({url: (302, "text/html", b"")})

    @__import__("contextlib").contextmanager
    def stream(method, u, **kwargs):
        assert kwargs["follow_redirects"] is False
        with real(method, u, **kwargs) as response:
            response.headers["location"] = "http://192.168.1.1/a.pdf"
            yield response

    monkeypatch.setattr(httpx, "stream", stream)
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert "public address" in res["reason"]


def test_a_download_past_the_time_limit_is_incomplete(tmp_path, monkeypatch):
    import httpx

    from boardproof.sourcing import datasheet

    url = "https://example.org/slow.pdf"
    monkeypatch.setattr(datasheet, "_TOTAL_TIMEOUT_S", -1.0)
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", b"%PDF-slow")}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert "time limit" in res["reason"]
    assert not any(tmp_path.iterdir())


def _page(payload: str) -> str:
    import json

    return f"<script>self.__next_f.push([1,{json.dumps(payload)}])</script>"


@pytest.mark.parametrize(
    "objects",
    [
        # the part has no datasheet of its own, a related part has one
        '{"componentCode":"C1","dataManualFileAccessIdUrl":null}{"componentCode":"C2","dataManualFileAccessIdUrl":"$21"}',
        # the related part comes after a price tier that names the requested number
        '{"componentCode":"C1","startNumber":1}{"componentCode":"C2","dataManualFileAccessIdUrl":"$21"}',
        # two records of the requested part that point to different documents
        '{"componentCode":"C1","dataManualFileAccessIdUrl":"$21"}{"componentCode":"C1","dataManualFileAccessIdUrl":"$22"}',
    ],
    ids=["no_own_datasheet", "tier_then_related", "two_documents"],
)
def test_parse_takes_the_document_only_from_the_record_of_the_requested_part(objects):
    from boardproof.sourcing.datasheet import _parse_jlcpcb_partdetail

    one = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/a/one.pdf"
    two = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/a/two.pdf"
    payload = f"21:T{len(one):x},{one}\n22:T{len(two):x},{two}\n{objects}"
    assert _parse_jlcpcb_partdetail(_page(payload), "C1")["status"] == "incomplete"


@pytest.mark.parametrize(
    ("cap", "value", "item", "match"),
    [
        ("_MAX_DATASHEET_BYTES", 6, "https://example.org/big.pdf", "byte cap"),
        ("_MAX_PAGE_BYTES", 6, "C1", "byte cap"),
    ],
)
def test_size_caps(tmp_path, monkeypatch, cap, value, item, match):
    import httpx

    from boardproof.sourcing import datasheet

    monkeypatch.setattr(datasheet, cap, value)
    url = item if "://" in item else f"https://jlcpcb.com/partdetail/{item}"
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", b"%PDF-too-long")}))
    res = fetch_datasheet(item, tmp_path)
    assert res["status"] == "incomplete"
    assert match in res["reason"]
    assert not any(tmp_path.iterdir())


def test_the_time_limit_is_checked_between_chunks(tmp_path, monkeypatch):
    import httpx

    from boardproof.sourcing import datasheet

    clock = [0.0]
    monkeypatch.setattr(datasheet.time, "monotonic", lambda: clock[0])

    def chunks():
        yield b"%PDF-first"
        clock[0] = 1000.0
        yield b"late"

    url = "https://example.org/slow.pdf"
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", chunks())}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert "during the download" in res["reason"]
    assert not any(tmp_path.iterdir())


@pytest.mark.parametrize(
    "records",
    [
        '{"componentCode":"C1","dataManualFileAccessIdUrl":"$21"}{"componentCode":"C1","dataManualFileAccessIdUrl":"$99"}',
        '{"componentCode":"C1","dataManualFileAccessIdUrl":"$22"}',
    ],
    ids=["one_record_without_text", "not_https"],
)
def test_parse_refuses_a_missing_text_record_and_a_plain_http_link(records):
    from boardproof.sourcing.datasheet import _parse_jlcpcb_partdetail

    one = "https://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/a/one.pdf"
    plain = "http://jlc-prod-smt.oss-eu-central-1.aliyuncs.com/a/one.pdf"
    payload = f"21:T{len(one):x},{one}\n22:T{len(plain):x},{plain}\n{records}"
    assert _parse_jlcpcb_partdetail(_page(payload), "C1")["status"] == "incomplete"


def test_refused_arguments_request_nothing(tmp_path, monkeypatch):
    import httpx

    monkeypatch.setattr(httpx, "stream", _fake_stream({}))  # any request fails the test
    assert "too many items" in fetch_datasheet(output_dir=tmp_path, items=[f"C{i}" for i in range(21)])["reason"]
    assert "output_dir" in fetch_datasheet("https://example.org/a.pdf", "")["reason"]


@pytest.mark.parametrize("broken", ["output_dir", "payload"])
def test_an_unforeseen_error_is_an_incomplete_item(tmp_path, monkeypatch, broken):
    import httpx

    from boardproof.sourcing import datasheet

    if broken == "payload":
        monkeypatch.setattr(datasheet, "_parse_jlcpcb_partdetail", lambda *a: (_ for _ in ()).throw(RecursionError()))
    good = "https://example.org/a.pdf"
    routes = {
        "https://jlcpcb.com/partdetail/C1": (200, "text/html", b"x"),
        good: (200, "application/pdf", b"%PDF-A"),
    }
    monkeypatch.setattr(httpx, "stream", _fake_stream(routes))
    out = f"{tmp_path}\x00" if broken == "output_dir" else tmp_path
    res = fetch_datasheet(output_dir=out, items=["C1", good])
    assert [r["status"] for r in res["results"]] == ["incomplete", "incomplete" if broken == "output_dir" else "ok"]


def test_a_nat64_address_is_judged_by_the_address_inside_it():
    from boardproof.sourcing.datasheet import _address_problem

    assert _address_problem("http://[64:ff9b::7f00:1]/a.pdf")
    assert _address_problem("http://[64:ff9b::5db8:d822]/a.pdf") is None


def _redirecting(routes, location):
    """``_fake_stream`` whose answers carry a ``location`` header."""
    from contextlib import contextmanager

    real = _fake_stream(routes)

    @contextmanager
    def stream(method, url, **kwargs):
        with real(method, url, **kwargs) as response:
            response.headers["location"] = location
            yield response

    return stream


def test_an_error_text_that_holds_the_signed_link_is_not_passed_on(tmp_path, monkeypatch):
    from boardproof.sourcing import datasheet

    def boom(*args, **kwargs):
        raise RuntimeError("https://host/a.pdf?x-oss-signature=secret")

    monkeypatch.setattr(datasheet, "_fetch_by_lcsc", boom)
    res = fetch_datasheet("C1", tmp_path)
    assert res["status"] == "incomplete"
    assert "secret" not in str(res)


@pytest.mark.parametrize("item", ["https://example.org/gone.pdf", "C1"], ids=["pdf", "partdetail"])
def test_an_answer_that_is_not_200_is_incomplete(tmp_path, monkeypatch, item):
    import httpx

    url = item if "://" in item else f"https://jlcpcb.com/partdetail/{item}"
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (404, "application/pdf", b"%PDF-not-found")}))
    res = fetch_datasheet(item, tmp_path)
    assert res["status"] == "incomplete"
    assert "HTTP 404" in res["reason"]
    assert not any(tmp_path.iterdir())


def test_a_redirect_loop_ends(tmp_path, monkeypatch):
    import httpx

    url = "https://example.org/loop.pdf"
    calls = []
    real = _redirecting({url: (302, "text/html", b"")}, url)

    def stream(method, u, **kwargs):
        calls.append(u)
        assert len(calls) < 20, "the redirects do not end"
        return real(method, u, **kwargs)

    monkeypatch.setattr(httpx, "stream", stream)
    res = fetch_datasheet(url, tmp_path)
    assert "redirects" in res["reason"]
    assert len(calls) == 6


@pytest.mark.parametrize("url", ["http://224.0.0.1/a.pdf", "ftp://example.org/a.pdf"], ids=["multicast", "scheme"])
def test_multicast_and_other_schemes_are_refused(url):
    from boardproof.sourcing.datasheet import _address_problem

    assert _address_problem(url)


def test_names_that_differ_in_case_only_are_one_file_name(tmp_path, monkeypatch):
    import httpx

    a, b = "https://a.example.org/ds.pdf", "https://b.example.org/DS.pdf"
    monkeypatch.setattr(
        httpx, "stream", _fake_stream({a: (200, "application/pdf", b"%PDF-A"), b: (200, "application/pdf", b"%PDF-B")})
    )
    res = fetch_datasheet(output_dir=tmp_path, items=[a, b])
    assert len({Path(r["path"]).name.casefold() for r in res["results"]}) == 2


@pytest.mark.parametrize("items", [None, ["https://example.org/a.pdf"]], ids=["single", "batch"])
def test_nothing_is_requested_after_the_time_limit(tmp_path, monkeypatch, items):
    import httpx

    from boardproof.sourcing import datasheet

    monkeypatch.setattr(datasheet, "_TOTAL_TIMEOUT_S", -1.0)
    monkeypatch.setattr(httpx, "stream", _fake_stream({}))  # any request fails the test
    res = fetch_datasheet(None if items else "https://example.org/a.pdf", tmp_path, items=items)
    result = res["results"][0] if items else res
    assert ("batch time limit" if items else "time limit") in result["reason"]


@pytest.mark.parametrize("tail", [r"..\..\evil.pdf", "C:evil.pdf"], ids=["backslashes", "drive"])
def test_a_file_name_from_the_web_cannot_leave_the_folder(tail):
    from boardproof.sourcing.datasheet import _filename_from_url

    assert _filename_from_url(f"https://example.org/a/{tail}") == "evil.pdf"


def test_a_numbered_name_still_ends_in_pdf(tmp_path, monkeypatch):
    import httpx

    a, b = "https://a.example.org/.pdf", "https://b.example.org/.pdf"
    monkeypatch.setattr(
        httpx, "stream", _fake_stream({a: (200, "application/pdf", b"%PDF-A"), b: (200, "application/pdf", b"%PDF-B")})
    )
    res = fetch_datasheet(output_dir=tmp_path, items=[a, b])
    assert [Path(r["path"]).name for r in res["results"]] == [".pdf", "-2.pdf"]


def test_a_read_only_file_is_not_replaced(tmp_path, monkeypatch):
    import httpx

    url = "https://example.org/ds.pdf"
    (tmp_path / "ds.pdf").write_bytes(b"%PDF-kept")
    # what the process may not write, not the mode: another user's 0644 file has the owner's write bit
    real = os.access
    monkeypatch.setattr(os, "access", lambda path, mode, **kw: Path(path).name != "ds.pdf" and real(path, mode, **kw))
    monkeypatch.setattr(httpx, "stream", _fake_stream({url: (200, "application/pdf", b"%PDF-new")}))
    res = fetch_datasheet(url, tmp_path)
    assert res["status"] == "incomplete"
    assert "read-only" in res["reason"]
    assert [p.name for p in tmp_path.iterdir()] == ["ds.pdf"]
    assert (tmp_path / "ds.pdf").read_bytes() == b"%PDF-kept"


def test_component_records_stop_at_the_object_around_the_key():
    """Issue 774: without the ``break`` an outer object is listed once more for each key in an object inside it."""
    from boardproof.sourcing.datasheet import _component_records

    payload = '{"componentCode":"C1","dataManualFileAccessIdUrl":"$21","other":{"dataManualFileAccessIdUrl":"$22"}}'
    assert [r["dataManualFileAccessIdUrl"] for r in _component_records(payload)] == ["$21"]
