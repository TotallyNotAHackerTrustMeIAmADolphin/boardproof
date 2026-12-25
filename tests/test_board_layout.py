"""A board the write layer writes keeps KiCad 10's layout and adds nothing (GitHub issue 226).

Oracle: the installed pic_programmer demo (KiCad 10, version 20260206) is KiCad's own text.
"""

from __future__ import annotations


from pathlib import Path
from kicad_tools.sexp import parse_string

from boardproof import write_layer as wl
from tests.test_write_layer import _copy_demo


def _lf(path: Path) -> str:
    return path.read_bytes().decode("utf-8").replace("\r\n", "\n")


def _demo(tmp_path: Path) -> Path:
    return _copy_demo("pic_programmer/pic_programmer.kicad_pcb", tmp_path)


def test_noop_write_is_byte_for_byte(tmp_path: Path) -> None:
    pcb = _demo(tmp_path)
    before = _lf(pcb)
    wl.save_pcb(wl.load_pcb(pcb), pcb)
    assert _lf(pcb) == before


# --------------------------------------------------------------------------- long atom lists


def _lines(text: str) -> list[str]:
    return wl.serialise(parse_string(text)).split("\n")


def test_pins_list_wraps_at_72_characters_and_not_at_71() -> None:
    # the line before the next atom holds 71 / 72 characters (a tab counts one): measured with kicad-cli 10.0.7
    for before, wraps in ((71, False), (72, True)):
        first = '"' + "a" * (before - 9) + '"'
        lines = _lines(f'(kicad_pcb (pins {first} "Z"))')
        if wraps:
            assert len(lines[1]) == before and lines[2:] == ['\t\t"Z"', "\t)", ")"]
        else:
            assert len(lines) == 3 and len(lines[1]) == before + 5 and lines[1].endswith('"Z")')


def test_group_members_wrap_two_uuids_to_a_line() -> None:
    ids = [f'"{i}' + "0" * 35 + '"' for i in range(1, 6)]
    for n, rows in ((1, 1), (2, 1), (3, 2), (5, 3)):
        lines = _lines(f"(kicad_pcb (members {' '.join(ids[:n])}))")
        assert len(lines) == (3 if n < 3 else 2 + rows + 1), (n, lines)
        if n >= 3:
            assert lines[1].count('"') == 4 and lines[-2] == "\t)"
