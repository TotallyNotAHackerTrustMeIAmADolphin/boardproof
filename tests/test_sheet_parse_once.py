"""Each schematic sheet file is parsed at most once per tool call (issue 71).

A sheet-tree tool call (``propose_schematic_import``, the BOM, ``verify_board``'s annotation
and netlist-count checks) used to re-parse the same sheet files about eight times: 296
``parse_file`` calls on the 36 sheet files of the vme-wren demo. The parsed sheets now travel
through the call, in the ``parsed`` memo of the ``SheetTree`` (or the dict a caller passes to
``walk`` and ``_annotation_problems``). The memo is owned by one call: nothing is module-level,
so a file edited between two calls is read fresh by the second.
"""
from __future__ import annotations


from boardproof import schematic_import as si
from boardproof import sheet_tree
from boardproof import verify_board as gate


def test_no_module_level_parse_cache() -> None:
    """The memo lives on the tree or in a dict the call passes: no module-level dict of parses."""
    for module in (sheet_tree, si, gate):
        holders = [
            name
            for name, value in vars(module).items()
            if isinstance(value, dict) and not name.startswith("__") and "pars" in name.lower()
        ]
        assert holders == [], (module.__name__, holders)
