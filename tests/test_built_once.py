"""``built_once`` of tests/_fixture_copy.py (issue 675): one build per process, a copy per test, and a test that changes the kept project fails itself."""

from __future__ import annotations

import pytest

from tests import _fixture_copy


class _Request:
    """The two parts of pytest's ``request`` that ``built_once`` uses; ``end`` is the teardown of the test, where pytest reports
    an error of a finalizer as an error of that test."""

    def __init__(self, tmp_path_factory):
        self.factory, self.finalizers = tmp_path_factory, []

    def getfixturevalue(self, name):
        assert name == "tmp_path_factory"
        return self.factory

    def addfinalizer(self, call):
        self.finalizers.append(call)

    def end(self):
        while self.finalizers:
            self.finalizers.pop()()


def test_one_build_serves_every_copy_and_the_test_that_changes_it_fails_itself(tmp_path, tmp_path_factory, monkeypatch):
    monkeypatch.setattr(_fixture_copy, "_BUILT", {})
    built = []

    def build(folder):
        main = folder / "proj" / "a.txt"
        (main.parent / "sub").mkdir(parents=True)
        main.write_text("as built")
        (main.parent / "sub" / "b.txt").write_text("child")
        built.append(main)
        return main

    one, two, three = (_Request(tmp_path_factory) for _ in range(3))
    first = _fixture_copy.built_once("k", build, one, tmp_path / "one")
    first.write_text("changed by a test")  # its own copy: allowed
    one.end()
    second = _fixture_copy.built_once("k", build, two, tmp_path / "two")
    assert len(built) == 1 and second == tmp_path / "two" / "a.txt" and second.read_text() == "as built"
    assert (tmp_path / "two" / "sub" / "b.txt").read_text() == "child"
    (built[0].parent / "sub" / "b.txt").write_text("the kept project itself")
    with pytest.raises(AssertionError, match="'k' changed"):
        two.end()
    third = _fixture_copy.built_once("k", build, three, tmp_path / "three")  # the next test gets a new build, not the changed one
    assert len(built) == 2 and (third.parent / "sub" / "b.txt").read_text() == "child"
    three.end()
    _fixture_copy.built_once("other", build, three, tmp_path / "four")
    assert len(built) == 3
