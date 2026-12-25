"""Writes every test's result as it arrives, so that ``scripts/run_tests.py`` can name what passed, what failed
and what did not run when a run is stopped (issue 713). It also shortens how long xdist waits, after the last
result, for its workers to exit before it kills them: 10 s by default, and a run at its time limit was killed in that
wait with all tests passed. ``run_tests.py`` loads it with ``-p``; one JSON line each, to
the file that ``BOARDPROOF_PROGRESS`` names. Only the process that reports for the run writes, not an xdist worker."""

from __future__ import annotations

import contextlib
import json
import os

import pytest

ENV = "BOARDPROOF_PROGRESS"
EXIT_WAIT_S = 2.0
_open = open  # a test that patches ``open`` must not break a run without xdist
_path: str | None = None


def _write(**entry) -> None:
    if _path:
        with _open(_path, "a", encoding="utf-8") as out:
            out.write(json.dumps(entry) + "\n")


def pytest_configure(config):
    global _path
    _path = None if hasattr(config, "workerinput") else os.environ.get(ENV)
    with contextlib.suppress(ImportError):
        from xdist.workermanage import NodeManager

        NodeManager.EXIT_TIMEOUT = EXIT_WAIT_S


def pytest_collection_finish(session):
    if session.items:  # empty in the xdist controller, which does not collect
        _write(selected=[item.nodeid for item in session.items])


@pytest.hookimpl(optionalhook=True)
def pytest_xdist_node_collection_finished(node, ids):
    _write(selected=list(ids))


def pytest_runtest_logreport(report):
    text = report.longreprtext[-4000:] if report.failed else ""
    _write(id=report.nodeid, when=report.when, outcome=report.outcome, text=text)
