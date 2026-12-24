"""Unit tests for the sourcing toolset's search_parts/list_sourcing_providers,
calling the registered functions directly (see docs/TESTING.md level 1), plus a
protocol-level check (level 2) that the toolset actually loads via the
running server -- registered as a fake provider so this doesn't depend on
any real network call or credentials.
"""

from __future__ import annotations

import pytest
from mcp.server.mcpserver import MCPServer

from boardproof.sourcing import PROVIDER_REGISTRY, PartResult
from boardproof.sourcing.registry import _dedupe
from boardproof.toolsets import sourcing as sourcing_toolset


class _FakeProvider:
    name = "fake"

    def __init__(self, results: list[PartResult]) -> None:
        self._results = results

    def search(self, query: str, *, limit: int = 20) -> list[PartResult]:
        return self._results


class _FailingProvider:
    name = "flaky"

    def search(self, query: str, *, limit: int = 20) -> list[PartResult]:
        raise RuntimeError("provider unreachable")


@pytest.fixture(autouse=True)
def _clean_registry():
    # PROVIDER_REGISTRY is a module-level singleton -- isolate each test.
    original = dict(PROVIDER_REGISTRY._providers)
    PROVIDER_REGISTRY._providers.clear()
    yield
    PROVIDER_REGISTRY._providers.clear()
    PROVIDER_REGISTRY._providers.update(original)


@pytest.fixture(autouse=True)
def _clean_pending_matches():
    # sourcing_toolset._PENDING_MATCHES is module-level state -- isolate each test.
    sourcing_toolset._PENDING_MATCHES.clear()
    yield
    sourcing_toolset._PENDING_MATCHES.clear()


def _part(mpn: str, **kwargs) -> PartResult:
    return PartResult(manufacturer="Acme", mpn=mpn, provider=kwargs.pop("provider", "fake"), **kwargs)


def test_search_parts_dedupes_same_manufacturer_and_mpn():
    PROVIDER_REGISTRY.register(_FakeProvider([_part("R1", datasheet_url=None)]))
    PROVIDER_REGISTRY.register(
        type("Other", (), {"name": "other", "search": lambda self, q, limit=20: [_part("R1", provider="other", datasheet_url="http://x/ds.pdf")]})()
    )
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    result = tools["search_parts"]("resistor")
    assert result["count"] == 1
    assert result["items"][0]["datasheet_url"] == "http://x/ds.pdf"


def test_dedupe_merges_missing_fields_without_dropping_existing():
    a = _part("R1", lcsc_id="C1")
    b = _part("R1", provider="other")
    merged = _dedupe([a, b])
    assert len(merged) == 1
    assert merged[0].lcsc_id == "C1"


def test_confirm_with_out_of_range_index_keeps_proposal_pending():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    token = tools["propose_component_match"]([{"mpn": "R1"}])["revision_token"]

    bad = tools["confirm_component_match"](token, 5)
    assert bad["status"] == "error"

    # proposal should still be usable after an out-of-range attempt
    good = tools["confirm_component_match"](token, 0)
    assert good["status"] == "confirmed"


def test_is_match_ambiguous_single_candidate_is_not_ambiguous():
    assert sourcing_toolset.is_match_ambiguous([_part("R1")]) is False


def test_is_match_ambiguous_true_on_incomplete_datasheet_inspection():
    assert sourcing_toolset.is_match_ambiguous(
        [_part("R1")], datasheet_inspection={"status": "incomplete", "reason": "no text"}
    ) is True


def test_is_match_ambiguous_true_for_multiple_distinct_parts_with_no_verification():
    # Fixed 2026-09-02 (archived backlog P1-16): stock quantity is not a real
    # disambiguating signal -- two different parts are ambiguous regardless
    # of which one happens to have more stock, until one is verified.
    a = _part("R1", stock_qty=10000)
    b = _part("R2", stock_qty=5)
    assert sourcing_toolset.is_match_ambiguous([a, b]) is True


def test_is_match_ambiguous_false_for_duplicate_listings_of_the_same_part():
    # Same (manufacturer, mpn) from two providers is not "ambiguous" -- that's
    # just search_parts' own dedup working as intended, not a real choice.
    a = _part("R1", provider="fake")
    b = _part("R1", provider="other")
    assert sourcing_toolset.is_match_ambiguous([a, b]) is False


def test_is_match_ambiguous_false_when_datasheet_verified_despite_multiple_candidates():
    a = _part("R1")
    b = _part("R2")
    verified = {"status": "ok", "pin_tables": [{"page": 1, "rows": []}]}
    assert sourcing_toolset.is_match_ambiguous([a, b], datasheet_inspection=verified) is False


def test_select_component_rejects_malformed_candidates():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    result = tools["select_component"]([{"not": "a part result"}])
    assert result["status"] == "error"


# --- JLCPCB Basic-vs-Extended cost tiebreak (archived backlog P1-22) -------------
#
# The rule under test: cost is a tiebreaker between electrically-equivalent
# candidates, NEVER a reason to pick an electrically-worse part. These tests
# exist mostly to pin down where the cost signal is *not* allowed to act --
# regressing toward "cheapest wins" would repeat the mistake P1-16 removed.


def test_cost_preference_is_decisive_only_with_one_fee_exempt_and_rest_extended():
    basic = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    extended = _part("R2", jlcpcb_class="extended", jlcpcb_basic=False)
    pref = sourcing_toolset.jlcpcb_cost_preference([basic, extended])
    assert pref["decisive"] is True
    assert pref["chosen_index"] == 0
    assert "feeder loading fee" in pref["reason"]


def test_cost_preference_prefers_a_preferred_part_over_an_extended_one():
    # Preferred Extended is fee-exempt for Economic PCBA even though it is
    # not "Basic" -- jlcpcb_basic is False here and that must not disqualify it.
    preferred = _part("R1", jlcpcb_class="preferred", jlcpcb_basic=False)
    extended = _part("R2", jlcpcb_class="extended", jlcpcb_basic=False)
    pref = sourcing_toolset.jlcpcb_cost_preference([preferred, extended])
    assert pref["decisive"] is True
    assert pref["chosen_index"] == 0


def test_cost_preference_is_not_decisive_when_any_tier_is_unknown():
    basic = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    unknown = _part("R2")  # never looked up
    pref = sourcing_toolset.jlcpcb_cost_preference([basic, unknown])
    assert pref["decisive"] is False
    assert "unknown JLCPCB tier" in pref["reason"]


def test_cost_preference_is_not_decisive_when_two_candidates_are_fee_exempt():
    a = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    b = _part("R2", jlcpcb_class="preferred", jlcpcb_basic=False)
    pref = sourcing_toolset.jlcpcb_cost_preference([a, b])
    assert pref["decisive"] is False
    assert "no single fee-exempt candidate" in pref["reason"]


def test_cost_preference_ignores_duplicate_listings_of_the_same_part():
    a = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True, provider="fake")
    dup = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True, provider="other")
    pref = sourcing_toolset.jlcpcb_cost_preference([a, dup])
    assert pref["decisive"] is False
    assert pref["reason"] == "only one distinct candidate"


def test_basic_over_extended_resolves_an_otherwise_ambiguous_match():
    basic = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    extended = _part("R2", jlcpcb_class="extended", jlcpcb_basic=False)
    assert sourcing_toolset.is_match_ambiguous([basic, extended]) is False


def test_cost_does_not_resolve_ambiguity_when_a_tier_is_unknown():
    basic = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    unknown = _part("R2")
    assert sourcing_toolset.is_match_ambiguous([basic, unknown]) is True


def test_cost_never_overrides_an_inconclusive_datasheet_inspection():
    # Rule 1 beats rule 4: if we cannot tell whether a candidate even fits,
    # a price advantage is irrelevant.
    basic = _part("R1", jlcpcb_class="basic", jlcpcb_basic=True)
    extended = _part("R2", jlcpcb_class="extended", jlcpcb_basic=False)
    assert (
        sourcing_toolset.is_match_ambiguous(
            [basic, extended], datasheet_inspection={"status": "incomplete", "reason": "scanned pdf"}
        )
        is True
    )


def test_cost_never_displaces_a_datasheet_verified_leader():
    """The load-bearing guard: the verified leader is the *expensive* part
    here, and it must still win. Cost is a tiebreaker, not a veto on
    electrical evidence."""
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    verified_extended = _part("EXPENSIVE", jlcpcb_class="extended", jlcpcb_basic=False).model_dump(mode="json")
    cheap_basic = _part("CHEAP", jlcpcb_class="basic", jlcpcb_basic=True).model_dump(mode="json")
    result = tools["select_component"](
        [verified_extended, cheap_basic],
        datasheet_inspection={"status": "ok", "pin_tables": [{"page": 1, "rows": []}]},
    )
    assert result["status"] == "selected"
    assert result["chosen"]["mpn"] == "EXPENSIVE"
    assert result["chosen_index"] == 0
    assert result["selection_basis"] == "datasheet_verified"


def test_select_component_annotates_unknown_tiers_from_the_local_index():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    # C7955 (LM393DR2G) is Basic upstream; C2040 (RP2040) is Extended.
    basic = PartResult(manufacturer="onsemi", mpn="LM393DR2G", provider="fake", lcsc_id="C7955").model_dump(mode="json")
    extended = PartResult(manufacturer="RPi", mpn="RP2040", provider="fake", lcsc_id="C2040").model_dump(mode="json")
    result = tools["select_component"]([extended, basic])
    assert result["status"] == "selected"
    assert result["chosen"]["mpn"] == "LM393DR2G"
    assert result["selection_basis"] == "jlcpcb_cost_tiebreak"
    assert result["jlcpcb_lookup"]["status"] == "ok"


def test_resolve_jlcpcb_assets_tool_is_batch_and_never_raises():
    mcp = MCPServer("test")
    tools = _build_and_get_fns(mcp, sourcing_toolset)
    result = tools["resolve_jlcpcb_assets"](["C7955", "C999999999"])
    assert result["count"] == 2
    assert {r["source"] for r in result["results"]} <= {"jlcpcb_library", "easyeda2kicad"}


def _build_and_get_fns(mcp: MCPServer, module) -> dict:
    """Build the toolset onto a fresh server and return {tool_name: plain_fn},
    pulled from the tool manager's registered Tool objects (.name/.fn), so
    tests can call the underlying function directly (docs/TESTING.md level 1)
    without going through the async protocol layer.
    """
    module.build(mcp)
    return {t.name: t.fn for t in mcp._tool_manager.list_tools()}  # type: ignore[attr-defined]


def test_lookup_index_info_uses_a_recorded_date_when_the_index_has_one():
    from boardproof.sourcing import jlcpcb_basic as jlc

    payload = {
        "source": {"commit": "a" * 40, "commit_date": "2026-01-02T03:04:05+00:00"},
        "parts": [{"lcsc": "C1", "mpn": "X", "tier": "basic"}],
    }
    result = jlc.classify_parts(["C2"], index=jlc.JLCPCBBasicIndex(payload))
    assert result["index"]["date"] == "2026-01-02"
    assert result["results"][0]["tier_meaning"].startswith("not in the index of 2026-01-02, 1 parts")


def _search_parts_tool():
    mcp = MCPServer("test")
    sourcing_toolset.build(mcp)
    return next(t for t in mcp._tool_manager.list_tools() if t.name == "search_parts")  # type: ignore[attr-defined]


def test_search_parts_description_status_claims_match_behaviour():
    """Issue 44: an LLM reads the search_parts description. Each status it names,
    and the fallback it promises, must be what the tool really returns."""
    tool = _search_parts_tool()
    desc = tool.description
    for phrase in (
        "status is ok, no_results (every provider answered and nothing matched), ",
        "partial (at least one provider failed; see provider_errors) or provider_error ",
        "(every provider failed or none is registered: zero items says nothing about whether the part exists). ",
        "On partial or provider_error the result names a fallback (lookup_jlcpcb_part_tiers, the local JLCPCB tier index).",
    ):
        assert phrase in " ".join(desc.split())

    # no_results: every provider answered, nothing matched, no fallback offered.
    PROVIDER_REGISTRY.register(_FakeProvider([]))
    res = tool.fn("zzz", annotate_jlcpcb=False)
    assert res["status"] == "no_results"
    assert "provider_errors" not in res
    assert "fallback" not in res

    # partial: one provider failed, the other answered; fallback named.
    PROVIDER_REGISTRY.register(_FailingProvider())
    res = tool.fn("zzz", annotate_jlcpcb=False)
    assert res["status"] == "partial"
    assert res["provider_errors"]
    assert res["fallback"]["tool"] == "lookup_jlcpcb_part_tiers"

    # provider_error: every provider failed.
    PROVIDER_REGISTRY._providers.clear()
    PROVIDER_REGISTRY.register(_FailingProvider())
    res = tool.fn("zzz", annotate_jlcpcb=False)
    assert res["status"] == "provider_error"
    assert res["fallback"]["tool"] == "lookup_jlcpcb_part_tiers"

    # provider_error: none registered (never silent no_results).
    PROVIDER_REGISTRY._providers.clear()
    res = tool.fn("zzz", annotate_jlcpcb=False)
    assert res["status"] == "provider_error"
    assert res["count"] == 0
    assert res["fallback"]["tool"] == "lookup_jlcpcb_part_tiers"


@pytest.mark.parametrize("bad", ["2026-01", "2026-01-02x03:04:05"])
def test_index_info_reports_a_malformed_date_instead_of_passing_it_through(bad):
    """Issue 49: a malformed commit_date is neither shown as the date nor silently dropped."""
    from boardproof.sourcing import jlcpcb_basic as jlc

    payload = {"source": {"commit": "a" * 40, "commit_date": bad}, "parts": [{"lcsc": "C1", "mpn": "X", "tier": "basic"}]}
    info = jlc.classify_parts(["C2"], index=jlc.JLCPCBBasicIndex(payload))["index"]
    assert info["date"] is None
    assert "malformed" in info["date_note"]
    assert str(bad)[:20] in info["date_note"]


@pytest.mark.parametrize("good,shown", [("2026-01-02T03:04:05Z", "2026-01-02")])
def test_index_info_accepts_iso_dates(good, shown):
    from boardproof.sourcing import jlcpcb_basic as jlc

    payload = {"source": {"commit": "a" * 40, "commit_date": good}, "parts": [{"lcsc": "C1", "mpn": "X", "tier": "basic"}]}
    info = jlc.classify_parts(["C2"], index=jlc.JLCPCBBasicIndex(payload))["index"]
    assert info["date"] == shown and "date_note" not in info
