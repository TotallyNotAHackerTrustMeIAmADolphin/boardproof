"""Tests for archived backlog P1-08 (datasheet fetch + inspection).

No test needs the network.
"""

from __future__ import annotations

from pathlib import Path

from boardproof.sourcing.datasheet import inspect_datasheet

FIXTURES = Path(__file__).parent / "fixtures" / "datasheets"


def test_inspect_datasheet_missing_file_is_incomplete_not_an_exception():
    result = inspect_datasheet(FIXTURES / "does_not_exist.pdf")
    assert result["status"] == "incomplete"
    assert "not found" in result["reason"]


def test_inspect_datasheet_non_pdf_file_reports_incomplete_not_exception(tmp_path):
    bogus = tmp_path / "not_a_pdf.pdf"
    bogus.write_text("this is not a pdf")
    result = inspect_datasheet(bogus)
    assert result["status"] == "incomplete"
