"""One rule for long tool answers (GitHub issue 230): counts and the first items by default, the
full list only when the caller passes ``detail=true``. Safety fields (status, code, revision_token,
not_measured, gate, refusal reasons) never go through here."""

from __future__ import annotations

from typing import Any

LIMIT = 20  # items of an attention list shown without detail
DETAIL_NOTE = "Lists are cut to the first 20 items; pass detail=true for every item."


def listing(name: str, items: list, detail: bool) -> dict[str, Any]:
    """``{name: items, name_count: n}``; without ``detail`` at most LIMIT items, and
    ``name_truncated: true`` when some were cut."""
    out: dict[str, Any] = {name: list(items) if detail else list(items[:LIMIT]), f"{name}_count": len(items)}
    if not detail and len(items) > LIMIT:
        out[f"{name}_truncated"] = True
    return out


def counted(name: str, items: list, detail: bool) -> dict[str, Any]:
    """A list that needs no attention: only ``name_count`` without ``detail``, the list too with it."""
    out: dict[str, Any] = {f"{name}_count": len(items)}
    if detail:
        out[name] = list(items)
    return out


FINDINGS_LIMIT = 50  # issue 364: one board gave 83 000 characters when findings and lines were both listed


def capped(name: str, items: list, detail: bool, kind_key: str | None = "kind") -> dict[str, Any]:
    """Counts first (``counts_by_kind`` by ``kind_key``, ``name_count``), then ``name_truncated`` (always present)
    and the list: the first FINDINGS_LIMIT items without ``detail``, every item with it. Each item once."""
    out: dict[str, Any] = {}
    if kind_key:
        kinds: dict[str, int] = {}
        for item in items:
            kinds[str(item.get(kind_key))] = kinds.get(str(item.get(kind_key)), 0) + 1
        out["counts_by_kind"] = dict(sorted(kinds.items()))
    out[f"{name}_count"] = len(items)
    out[f"{name}_truncated"] = not detail and len(items) > FINDINGS_LIMIT
    out[name] = list(items) if detail else list(items[:FINDINGS_LIMIT])
    return out
