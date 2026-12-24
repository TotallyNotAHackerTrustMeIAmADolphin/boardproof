"""One project for a table of refused calls (issue 618).

A table of refused calls used to be a parametrization that built a new KiCad project for every case,
although no case may write anything. ``RefusalTable`` keeps what the parametrization gave: every case
runs, every failing case is named, and every case starts from the unchanged project, because a case that
changes a file is a failure and the files are put back after it.

    with RefusalTable(sheet.parent) as table:
        for items, code in _REFUSED:
            with table.case(items):
                assert tool(items)["code"] == code
"""

from __future__ import annotations

import os
import shutil
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest


def _tree(folder: Path) -> dict[Path, bytes | str | None]:
    """``folder`` and every path below it: a file with its bytes, a link with its target, a folder with None."""
    return {p: os.readlink(p) if p.is_symlink() else p.read_bytes() if p.is_file() else None
            for p in (folder, *sorted(folder.rglob("*"))) if os.path.lexists(p)}


# Only what ends the run, or this one test (SystemExit, GeneratorExit), leaves a table; the test is red. Everything else is a failure, inside a case and between two, whatever
# it is called: a skip that is let through makes the whole test a skip and hides what failed before it.
_LEAVES_THE_TABLE = (KeyboardInterrupt, SystemExit, GeneratorExit, pytest.exit.Exception)


class RefusalTable:
    def __init__(self, folder: Path) -> None:
        self.folder = Path(folder)
        self.start = _tree(self.folder)
        self.cases = 0
        self.failures: list[str] = []

    def __enter__(self) -> RefusalTable:
        return self

    def __exit__(self, kind: type[BaseException] | None, exc: BaseException | None, _: object) -> None:
        report = f"{len(self.failures)} of {self.cases} cases failed:\n" + "\n".join(self.failures)
        if isinstance(exc, _LEAVES_THE_TABLE):
            exc.add_note(report)
            return
        if exc is not None:
            raise AssertionError(f"{type(exc).__name__} between two cases: {exc}; {report}") from exc
        assert len(self.start) > 1 and self.cases, "a table without a project or without a case proves nothing"
        assert not self.failures, report

    @contextmanager
    def case(self, label: object) -> Iterator[None]:
        self.cases += 1
        wrong = []
        try:
            yield
        except _LEAVES_THE_TABLE:
            raise
        except BaseException as exc:  # noqa: BLE001 -- named at the end, after the other cases ran
            wrong.append(f"{type(exc).__name__}: {exc}")
        now = _tree(self.folder)
        if now != self.start:
            changed = [p for p in sorted(now.keys() | self.start.keys())
                       if p not in now or p not in self.start or now[p] != self.start[p]]
            wrong.append(f"changed {[p.relative_to(self.folder).as_posix() for p in changed]}")
        if wrong:
            self.failures.append(f"{label!r}: " + "; ".join(wrong))
        if now != self.start:
            self._put_back(changed)

    def _put_back(self, changed: list[Path]) -> None:
        for path in changed:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif os.path.lexists(path):
                path.unlink()
        for path, data in self.start.items():
            if data is None:
                path.mkdir(parents=True, exist_ok=True)
            elif not path.is_symlink() and not path.exists():
                path.symlink_to(data) if isinstance(data, str) else path.write_bytes(data)
        assert _tree(self.folder) == self.start, "the project could not be put back"
