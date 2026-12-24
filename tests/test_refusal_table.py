"""The table helper itself: it must not pass what the parametrized tests failed (issue 618)."""

from __future__ import annotations

import shutil
import unittest

import pytest

from tests._table import pick
from tests._refusal_table import RefusalTable


@pytest.fixture
def folder(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("a")
    (tmp_path / "sub" / "b.txt").write_text("b")
    return tmp_path


def test_every_case_runs_and_every_failing_one_is_named(folder):
    ran = []
    with pytest.raises(AssertionError) as caught, RefusalTable(folder) as table:
        for n in range(4):
            with table.case(f"case{n}"):
                ran.append(n)
                if n == 1:
                    raise KeyError("code")
                assert n != 2, "refused with another code"
    assert ran == [0, 1, 2, 3]
    text = str(caught.value)
    assert "2 of 4 cases failed" in text and "'case1': KeyError" in text and "'case2': AssertionError: refused with another code" in text
    assert "case0" not in text and "case3" not in text


def test_a_case_that_writes_fails_and_the_next_one_starts_from_the_unchanged_project(folder):
    def change():
        (folder / "a.txt").write_text("other")
        (folder / "sub" / "b.txt").unlink()
        (folder / "sub").rmdir()
        (folder / "new").mkdir()
        (folder / "new" / "c.txt").write_text("c")

    with pytest.raises(AssertionError) as caught, RefusalTable(folder) as table:
        with table.case("writes"):
            change()
        with table.case("next"):
            assert sorted(p.name for p in folder.rglob("*")) == ["a.txt", "b.txt", "sub"]
            assert (folder / "a.txt").read_text() == "a" and (folder / "sub" / "b.txt").read_text() == "b"
    assert "1 of 2 cases failed" in str(caught.value)
    assert all(name in str(caught.value) for name in ("'writes': changed", "a.txt", "b.txt", "c.txt"))


def test_a_table_without_a_case_or_without_a_project_fails(folder, tmp_path):
    with pytest.raises(AssertionError, match="proves nothing"), RefusalTable(folder):
        pass
    (tmp_path / "empty").mkdir()
    with pytest.raises(AssertionError, match="proves nothing"), RefusalTable(tmp_path / "empty") as table:
        with table.case("x"):
            pass


def test_a_table_whose_cases_all_refuse_passes(folder):
    with RefusalTable(folder) as table:
        with table.case("x"):
            assert True


def _outcome(run) -> BaseException | None:
    """What ``run`` raises, whatever it is: ``pytest.raises(AssertionError)`` lets a skip through, and the
    skip would then skip the test here instead of failing it (review round 2, B3)."""
    try:
        run()
    except BaseException as exc:  # noqa: BLE001 -- also what pytest.skip, pytest.xfail and pytest.exit raise
        return exc
    return None


class _Unknown(BaseException):
    """Stands for an outcome nobody thought of (review round 3, B4)."""


def _raise(kind):
    def leave(reason):
        raise kind(reason)
    return leave


LEAVES = [pytest.skip, pytest.fail, pytest.xfail, _raise(unittest.SkipTest), _raise(ValueError), _raise(_Unknown)]


@pytest.mark.parametrize("leave", pick(LEAVES, 0, 2, 5))
def test_a_case_that_skips_or_fails_through_pytest_stops_nothing_and_hides_nothing(folder, leave):
    """Review round 1, B1: these are no ``Exception``, so a skip hid the failures collected before it."""
    ran = []

    def run():
        with RefusalTable(folder) as table:
            with table.case("first"):
                raise AssertionError("wrong code")
            with table.case("leaves"):
                (folder / "a.txt").write_text("other")
                leave("reason given")
            with table.case("last"):
                ran.append((folder / "a.txt").read_text())

    out = _outcome(run)
    assert type(out) is AssertionError, repr(out)
    assert ran == ["a"] and "2 of 3 cases failed" in str(out)
    assert "'first': AssertionError: wrong code" in str(out) and "reason given; changed ['a.txt']" in str(out)


@pytest.mark.parametrize("leave", pick(LEAVES, 0, 5))
@pytest.mark.parametrize("first_fails", [True, False])
def test_a_skip_between_two_cases_is_a_failure_and_hides_nothing(folder, leave, first_fails):
    """Review round 2, B2. Also when nothing failed yet: the cases after it did not run."""

    def run():
        with RefusalTable(folder) as table:
            with table.case("first"):
                assert not first_fails, "wrong code"
            leave("reason given")

    out = _outcome(run)
    assert type(out) is AssertionError, repr(out)
    assert "reason given" in str(out) and ("'first': AssertionError: wrong code" in str(out)) is first_fails


@pytest.mark.parametrize("inside", [True, False])
@pytest.mark.parametrize("kind", [pytest.exit.Exception, SystemExit, GeneratorExit])
def test_what_ends_the_run_passes_and_names_what_failed(folder, kind, inside):
    """Review round 2, F3: the exception of ``pytest.exit`` is an ``Exception``."""

    def run():
        with RefusalTable(folder) as table:
            with table.case("first"):
                raise AssertionError("wrong code")
            if inside:
                with table.case("stopped"):
                    raise kind("stop")
            else:
                raise kind("stop")

    out = _outcome(run)
    assert type(out) is kind and "'first': AssertionError: wrong code" in "".join(out.__notes__)


def test_a_project_folder_replaced_by_a_link_to_its_own_content_is_a_change_and_put_back(folder):
    """Review round 3, F5."""
    project, moved = folder / "sub", folder / "moved"

    def run():
        with RefusalTable(project) as table:
            with table.case("links"):
                project.rename(moved)
                project.symlink_to(moved, target_is_directory=True)

    out = _outcome(run)
    assert type(out) is AssertionError and "'links': changed ['.']" in str(out), repr(out)
    assert not project.is_symlink() and (project / "b.txt").read_text() == "b" and (moved / "b.txt").exists()


def test_a_file_replaced_by_a_link_to_equal_bytes_is_a_change_and_put_back(folder, tmp_path_factory):
    twin = tmp_path_factory.mktemp("elsewhere") / "twin.txt"
    twin.write_text("a")

    def run():
        with RefusalTable(folder) as table:
            with table.case("links"):
                (folder / "a.txt").unlink()
                (folder / "a.txt").symlink_to(twin)

    out = _outcome(run)
    assert type(out) is AssertionError and "changed ['a.txt']" in str(out), repr(out)
    assert not (folder / "a.txt").is_symlink() and (folder / "a.txt").read_text() == "a" and twin.read_text() == "a"


@pytest.mark.parametrize("then", ["nothing", "a file"])
def test_a_case_that_removes_the_project_folder_is_named_and_the_folder_comes_back(folder, then):
    """Review round 2, F4."""
    project = folder / "sub"

    def run():
        with RefusalTable(project) as table:
            with table.case("removes"):
                shutil.rmtree(project)
                if then == "a file":
                    project.write_text("x")
            with table.case("next"):
                assert (project / "b.txt").read_text() == "b"

    out = _outcome(run)
    assert type(out) is AssertionError and "1 of 2 cases failed" in str(out) and "'removes': changed ['.', 'b.txt']" in str(out), repr(out)


def test_whatever_a_case_leaves_behind_is_put_back(folder):
    """Review round 1, F1: a file that became a folder, a folder that became a file, a dangling link."""
    with pytest.raises(AssertionError) as caught, RefusalTable(folder) as table:
        with table.case("swaps"):
            (folder / "a.txt").unlink()
            (folder / "a.txt").mkdir()
            (folder / "a.txt" / "inner").write_text("x")
            (folder / "sub" / "b.txt").unlink()
            (folder / "sub").rmdir()
            (folder / "sub").write_text("file now")
            (folder / "link").symlink_to(folder / "nowhere")
        with table.case("next"):
            assert sorted(p.name for p in folder.rglob("*")) == ["a.txt", "b.txt", "sub"]
            assert (folder / "a.txt").read_text() == "a" and (folder / "sub" / "b.txt").read_text() == "b"
    assert "1 of 2 cases failed" in str(caught.value) and "link" in str(caught.value)
