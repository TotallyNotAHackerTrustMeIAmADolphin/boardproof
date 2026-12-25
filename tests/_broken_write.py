"""Shared by the self-check tests of issue 669: a written revision that cannot be read back, and the shape of the
refusal a failed self-check answers with."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from boardproof import write_layer

UNREADABLE = "planted: the written file cannot be read"


def unreadable_after(monkeypatch: pytest.MonkeyPatch, module: Any, write_name: str = "_write") -> dict:
    """``module``'s write step runs as it is; from then on a load of the file it wrote raises. ``write_name`` returns the
    state its verify gets (a dict with ``pcb``) or the written board. The returned dict is filled once armed."""
    armed: dict = {}
    real_write, real_load = getattr(module, write_name), write_layer.load

    def write(*args: Any, **kwargs: Any) -> Any:
        state = real_write(*args, **kwargs)
        armed["pcb"] = Path(state["pcb"] if isinstance(state, dict) else state)
        return state

    def load(path: Any, *args: Any, **kwargs: Any) -> Any:
        if armed and Path(path) == armed["pcb"]:
            raise ValueError(UNREADABLE)
        return real_load(path, *args, **kwargs)

    monkeypatch.setattr(module, write_name, write)
    monkeypatch.setattr(write_layer, "load", load)
    return armed


def assert_refused(done: dict, source: Path, before: bytes, out: Path, *, reason: str = "", item: str = "") -> None:
    """The self-check refused: nothing was moved into place and the source is as it was. ``reason`` is in the answer's
    reason; ``item`` is named by one of its mismatches."""
    assert done.get("ok") is False and done.get("code") == "write_not_verified", done
    assert reason in done["reason"], done
    if item:
        assert any(item in m["item"] for m in done["mismatches"]["items"]), done["mismatches"]
    assert source.read_bytes() == before and not out.exists()
