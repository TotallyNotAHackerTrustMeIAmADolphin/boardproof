"""Short default answers of place_footprints, lock_footprints, propose_board_outline and
confirm_board_outline (GitHub issue 230, slice 1): counts and the first 20 items that need
attention by default, every item with ``detail=true``; the safety fields stay in both."""

from __future__ import annotations

import pytest

from boardproof import output_detail

@pytest.mark.parametrize("n", [0, 20, 21])
@pytest.mark.parametrize("detail", [False, True])
def test_listing_and_counted_at_the_limit(n, detail) -> None:
    items = list(range(n))
    got = output_detail.listing("x", items, detail)
    assert got["x_count"] == n
    assert got["x"] == (items if detail else items[:20])
    assert ("x_truncated" in got) == (n == 21 and not detail)  # exactly 20 is whole, 21 is cut
    counted = output_detail.counted("x", items, detail)
    assert counted["x_count"] == n and (counted.get("x") == items if detail else "x" not in counted)
