"""The sanctioned fault-injection helper for tests (build ticket 74, ``tests/_kicad_faults.py``).

Each helper must change exactly the one thing it names, and nothing else, or a test that uses
it proves a fault it did not isolate. The oracle is the write layer's own save of the same tree
(``write_layer.save``, parse-checked by ``kicad-cli``) and its reader.
"""

from __future__ import annotations

import shutil
from pathlib import Path


from boardproof import write_layer as wl
from tests import _kicad_faults as faults

FIXTURES = Path(__file__).parent / "fixtures"


def _board(tmp_path: Path) -> Path:
    src = tmp_path / "board.kicad_pcb"
    shutil.copyfile(FIXTURES / "simple_led.kicad_pcb", src)
    return src


def test_drift_changes_the_bytes_and_keeps_the_tokens(tmp_path: Path) -> None:
    src = _board(tmp_path)
    before_bytes, before_tree = src.read_bytes(), wl.serialise(wl.load(src))
    faults.drift(src)
    assert src.read_bytes() != before_bytes
    assert src.read_bytes().startswith(before_bytes)
    assert wl.serialise(wl.load(src)) == before_tree


def test_rewrite_bytes_writes_exactly_the_changed_bytes(tmp_path: Path) -> None:
    src = _board(tmp_path)
    before = src.read_bytes()
    seen: list[bytes] = []

    def change(data: bytes) -> bytes:
        seen.append(data)
        return data.replace(b"(", b"(\r", 1)

    assert faults.rewrite_bytes(src, change) == src
    assert seen == [before]  # the change sees the file's bytes, unconverted
    assert src.read_bytes() == before.replace(b"(", b"(\r", 1)  # a lone CR stays a lone CR
