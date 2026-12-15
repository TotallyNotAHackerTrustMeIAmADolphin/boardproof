"""Issue 447: a helper defined inside the schematic toolset's ``build`` with a leading underscore is not a tool."""

import functools

from boardproof.toolsets.schematic import _tool_functions


def build():
    def add_thing():
        pass

    def _helper():
        pass

    @functools.wraps(add_thing)
    def _wrapped():  # __name__ and __qualname__ are copied from add_thing; the binding name is "_wrapped"
        pass

    return locals()


def test_a_leading_underscore_function_in_build_is_not_registered():
    names = [fn.__name__ for fn in _tool_functions(build())]
    assert names == ["add_thing"]


def test_a_wrapped_helper_follows_its_binding_name_not_its_copied_name():
    build_locals = build()
    assert _tool_functions(build_locals) == [build_locals["add_thing"]]
