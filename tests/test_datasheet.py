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
            self._chunks = body if isinstance(body, list) else [body]

        def iter_bytes(self):
            yield from self._chunks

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
