"""The per-test START/END timestamps the batch gate asks pytest for (issue 65).

The hook lives in ``tests/_test_times.py`` and is re-exported by ``tests/conftest.py``; it writes only
when ``BOARDPROOF_TEST_TIMES`` names a file. Each case runs a tiny test file in a subprocess pytest.
"""

from __future__ import annotations

def test_the_committed_conftest_carries_the_hooks():
    from tests import _test_times, conftest
    assert conftest.pytest_runtest_logstart is _test_times.pytest_runtest_logstart
    assert conftest.pytest_runtest_logfinish is _test_times.pytest_runtest_logfinish
