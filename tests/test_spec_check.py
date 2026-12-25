"""The shared object check (issue 638): unknown keys with a close match, missing keys, values of the wrong type."""

from __future__ import annotations

import math

import pytest

from boardproof import spec_check as sc

SHAPE = {"start": sc.need(sc.point), "width_mm": sc.may(sc.positive), "layer": sc.may(sc.text), "net": sc.may(sc.text, null=True)}


def test_a_good_object_has_no_problem():
    assert sc.problem({"start": [1, 2.5], "width_mm": 0.4, "layer": "B.Cu", "net": None}, SHAPE, "s") is None
    assert sc.problems([{"start": [1, 2]}], SHAPE, "specs") is None


@pytest.mark.parametrize("given, meant", [("width", "width_mm"), ("Layer", "layer"), ("laier", "layer"), ("nett", "net"), ("strat", "start")])
def test_an_unknown_key_is_named_with_the_known_keys_and_the_close_match(given, meant):
    text = sc.problem({"start": [1, 2], given: 1}, SHAPE, "specs[3]")
    assert text == f"specs[3] has unknown key {given!r} (did you mean {meant!r}?); the keys are ['layer', 'net', 'start', 'width_mm']"


def test_a_key_nothing_is_close_to_gets_no_guess():
    text = sc.problem({"start": [1, 2], "zz_bogus": 1}, SHAPE, "s")
    assert "unknown key 'zz_bogus'; the keys are" in text and "did you mean" not in text


def test_a_short_form_of_exactly_one_key_is_matched_and_of_several_is_not():
    assert sc.close_match("exp", ["expected", "from"]) == "expected"
    assert sc.close_match("x", ["x_min", "x_max"]) is None
    assert sc.close_match("offset_mm_from_edge", ["offset", "to"]) == "offset"


def test_every_fault_of_every_object_is_in_one_reason():
    text = sc.problems([{"width": 1}, "nope", {"start": [1, 2]}, {"start": [1, "2"], "width_mm": "0.4"}], SHAPE, "specs")
    assert "specs[0] has unknown key 'width'" in text and "specs[0] lacks the required key 'start'" in text
    assert "specs[1] must be an object" in text and "specs[2]" not in text
    assert "specs[3].start must be [x, y]" in text and "specs[3].width_mm must be a finite number above 0, got '0.4' (a number sent as text; send it without quotes)" in text


def test_only_a_number_sent_as_text_is_called_that():
    note = "a number sent as text"
    assert note in sc.problem({"start": [1, "2"]}, SHAPE, "s")
    for bad in ({"start": ["R1", "x"]}, {"start": [1, 2], "width_mm": "wide"}, {"start": [1, 2], "width_mm": True}, {"start": [1, 2], "layer": 4}):
        assert note not in sc.problem(bad, SHAPE, "s"), bad
    assert sc.sent_as_text("nan", 1, None) == ""


def test_a_long_list_of_faults_is_cut_and_counted():
    text = sc.problems([{}] * 13, SHAPE, "specs")
    assert text.count("lacks the required key") == 10 and text.endswith("; and 3 more")


@pytest.mark.parametrize("values", [None, {}, "x", 3, []])
def test_a_list_that_is_none_or_empty_is_refused(values):
    assert "must be a non-empty list of objects" in sc.problems(values, SHAPE, "specs")


def test_an_empty_list_passes_only_where_the_tool_allows_it():
    assert sc.problems([], SHAPE, "specs", empty=True) is None
    assert sc.problems({}, SHAPE, "specs", empty=True) is not None


@pytest.mark.parametrize("kind, good, bad", [
    (sc.number, [0, -1.5], [10**400, "1", True, None, math.nan, math.inf, [1]]),
    (sc.positive, [0.1, 3], [0, -1, "1", True, math.inf]),
    (sc.whole, [0, 3, 3.0], [1.5, -1, "3", True, math.nan, math.inf]),
    (sc.text, ["a"], ["", 1, None, ["a"]]),
    (sc.flag, [True, False], [0, 1, "true", None]),
    (sc.point, [[1, 2], (1.0, 2)], [[1], [1, 2, 3], [1, "2"], [True, 1], "12", None, {"x": 1}]),
    (sc.texts, [["a", "b"]], [[], "ab", ["a", 1], [""], None]),
    (sc.one_of("a", "b"), ["a"], ["c", 1, None, ["a"]]),
])
def test_the_kinds(kind, good, bad):
    assert [v for v in good if kind(v) is not None] == []
    assert [v for v in bad if kind(v) is None] == []


def test_null_counts_as_not_given_only_where_the_shape_says_so():
    assert sc.problem({"start": [1, 2], "net": None}, SHAPE, "s") is None
    assert "s.layer must be" in sc.problem({"start": [1, 2], "layer": None}, SHAPE, "s")


def test_the_two_texts_for_a_tool_with_its_own_sentence():
    assert sc.unknown({"layer": 1}, SHAPE) == "" and sc.hint({"layer": 1}, SHAPE) == ""
    assert sc.hint({"width": 1, "zz": 1}, SHAPE) == "; unknown keys 'width' (did you mean 'width_mm'?), 'zz'"
    assert sc.hint("not an object", SHAPE) == "" and sc.hint({1: 2}, SHAPE) == "; unknown key '1'"
