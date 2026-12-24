"""find_overlaps kind label_on_pin and its check_project count (issue 523): under one grid pitch (1.27 mm) of wire between pin and label."""

from __future__ import annotations

from boardproof import sheet_overlaps


def test_the_kind_is_in_the_list_of_kinds():
    assert "label_on_pin" in sheet_overlaps.KINDS
