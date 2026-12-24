"""sch_run_erc and check_project put each ERC finding on the sheet that holds its item (issue 460, item 17).

Measured with kicad-cli 10.0.9 (the project's earlier ERC measurements used 10.0.7), on a project built
through the tools: a project-local symbol library ``scbe``, a symbol from it on the root and one on
``sub.kicad_sch``, then the library file rewritten (a wider body rectangle) so the embedded copies no
longer match it:

* ``lib_symbol_mismatch`` for both symbols, and kicad-cli files BOTH under the root sheet path "/" in
  ``sheets[].violations``; the sub-sheet's symbol is not under "/Sub/". Cause, in KiCad's source
  (``eeschema/erc/erc.cpp`` ``TestLibSymbolIssues`` makes the finding without a sheet path;
  ``erc_report.cpp`` files such a finding under the first sheet of the hierarchy). The same holds for
  ``lib_symbol_issues``, ``footprint_link_issues``, ``footprint_filters``, ``simulation_model`` and others.
* ``sheet_tree`` and the raw ``(uuid ...)`` nodes tell which file holds the item: the finding's first item
  uuid is the symbol's uuid in ``sub.kicad_sch``.
* a sheet file used twice gives ONE finding (the marker is per screen), still filed under "/": the use is
  not knowable from the report, so the tool lists the candidates and picks none.
"""

from __future__ import annotations


# ---------------------------------------------------------------------------- the resolver alone


def test_grouping_sees_the_corrected_sheet_and_still_checks_alignment_against_kicad_cli():
    from boardproof import erc_groups

    def finding(uuid):
        return {"type": "isolated_pin_label", "severity": "warning", "description": "d",
                "items": [{"description": 'Label "ONLY"', "uuid": uuid}]}

    raw = {"sheets": [{"path": "/", "uuid_path": "/a", "violations": [finding("u1"), finding("u2")]}]}
    listed = [{"type_str": "isolated_pin_label", "description": "d", "sheet": "/"}] * 2
    plain = erc_groups.grouping_for(raw, listed)
    assert [g["sheets"] for g in plain["groups"]] == [["/"]]
    fixed = erc_groups.grouping_for(raw, listed, ["/", "/Sub/"])
    assert [g["sheets"] for g in fixed["groups"]] == [["/", "/Sub/"]]
    # a list that does not line up with the raw report is still refused, whatever the corrected sheets say
    assert erc_groups.grouping_for(raw, [{**listed[0], "sheet": "/Sub/"}] * 2, ["/", "/Sub/"])["status"] == "unavailable"
