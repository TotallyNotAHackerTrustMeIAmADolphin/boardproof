"""Live schematic symbols from the KiCad 11 nightly without kipy's schematic module.

Why this exists: every released kicad-python wheel (0.8.0 to 0.9.3, checked
2026-12-11) ships ``kipy/schematic.py`` importing ``PageSettings`` and
schematic protobuf messages (``SchematicSymbolInstance``) that its own
generated ``schematic_types_pb2`` does not contain, so ``kipy.schematic``
cannot be imported and the reply to a schematic ``GetItems`` cannot be
parsed with the shipped classes. The KiCad side works: the nightly answers
``GetItems(KOT_SCH_SYMBOL)`` with ``kiapi.schematic.types.SchematicSymbolInstance``
messages. This module sends that request with the generic editor command
and reads the few fields the copilot needs straight from the protobuf wire
format.

The field numbers below were read from a live reply of KiCad
``VERIFIED_KICAD_BUILD`` on the ecc83 demo and cross-checked against the raw
``(at ...)`` and ``(property "Reference" ...)`` tokens of the same
``.kicad_sch`` (``#FLG05`` at 53.34, 55.88 mm). They are not a published
schema: a later nightly may renumber them, which is why a missing reference
raises :class:`WireDecodeError` instead of returning a partial row.
shortcut: hand-decoded field numbers; replace with the generated classes once a
kicad-python release ships the schematic protobufs (follow-up after KiCad 11).
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

VERIFIED_KICAD_BUILD = "10.99.0-7296-g8ccc629833"

# SchematicSymbolInstance: 1 id{1 value}, 3 position{1 x_nm, 2 y_nm},
# 6 definition{1 lib_id{1 nickname, 2 entry}}, 7 reference field, 8 value field.
# A field: 2 name, 3 text{5 text}.
_ID, _POS, _DEF, _REF, _VAL = 1, 3, 6, 7, 8


class WireDecodeError(ValueError):
    """The reply does not have the shape this module was verified against."""


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = value = 0
    while True:
        if i >= len(buf):
            raise WireDecodeError("truncated varint")
        b = buf[i]
        i += 1
        value |= (b & 0x7F) << shift
        if not b & 0x80:
            return value, i
        shift += 7


def _fields(buf: bytes) -> dict[int, list[Any]]:
    """Top-level fields of one message: number -> list of int or bytes."""
    out: dict[int, list[Any]] = {}
    i = 0
    while i < len(buf):
        key, i = _varint(buf, i)
        number, wire = key >> 3, key & 7
        if wire == 0:
            value, i = _varint(buf, i)
        elif wire == 2:
            size, i = _varint(buf, i)
            if i + size > len(buf):
                raise WireDecodeError("truncated length-delimited field")
            value, i = buf[i : i + size], i + size
        elif wire in (1, 5):
            size = 8 if wire == 1 else 4
            value, i = buf[i : i + size], i + size
        else:
            raise WireDecodeError(f"unsupported wire type {wire}")
        if i > len(buf):
            raise WireDecodeError("truncated fixed field")
        out.setdefault(number, []).append(value)
    return out


def _sub(buf: bytes | None, *path: int) -> Any:
    for number in path:
        if not isinstance(buf, bytes):
            return None
        values = _fields(buf).get(number)
        buf = values[0] if values else None
    return buf


def _text(buf: bytes | None, *path: int) -> str | None:
    value = _sub(buf, *path)
    return value.decode("utf-8") if isinstance(value, bytes) else None


def _signed(value: int | None) -> int | None:
    # int64 travels as two's complement varint
    return value - (1 << 64) if value is not None and value >= 1 << 63 else value


def decode_symbol(buf: bytes) -> SimpleNamespace:
    """One SchematicSymbolInstance, shaped like kipy's wrapper for ``_ipc_symbol_row``."""
    reference = _text(buf, _REF, 3, 5)
    if reference is None:
        raise WireDecodeError(
            f"symbol reply has no reference field; KiCad may have changed the schema "
            f"(verified only against {VERIFIED_KICAD_BUILD})"
        )
    nickname, entry = _text(buf, _DEF, 1, 1), _text(buf, _DEF, 1, 2)
    return SimpleNamespace(
        id=SimpleNamespace(value=_text(buf, _ID, 1)),
        position=SimpleNamespace(x=_signed(_sub(buf, _POS, 1)), y=_signed(_sub(buf, _POS, 2))),
        reference_field=SimpleNamespace(value=reference),
        value_field=SimpleNamespace(value=_text(buf, _VAL, 3, 5)),
        footprint_field=None,
        lib_id=f"{nickname or ''}:{entry}" if entry else None,
    )


class RawSchematic:
    """The live schematic, read with the generic ``GetItems`` command."""

    unsupported_sections = ("labels", "sheets")

    def __init__(self, client: Any, document: Any) -> None:
        self._client = client
        self._document = document
        self.name = getattr(getattr(document, "project", None), "name", None)

    def get_symbols(self) -> list[SimpleNamespace]:
        from kipy.proto.common.commands import editor_commands_pb2
        from kipy.proto.common.types import KiCadObjectType

        command = editor_commands_pb2.GetItems()
        command.header.document.CopyFrom(self._document)
        command.types.append(KiCadObjectType.KOT_SCH_SYMBOL)
        from kipy.proto.common.types import base_types_pb2

        reply = self._client.send(command, editor_commands_pb2.GetItemsResponse)
        if reply.status != base_types_pb2.IRS_OK:
            status = base_types_pb2.ItemRequestStatus.Name(reply.status)
            raise WireDecodeError(f"KiCad answered the symbol request with {status}")
        for item in reply.items:
            if not item.type_url.endswith(".SchematicSymbolInstance"):
                raise WireDecodeError(f"unexpected item type {item.type_url} in a symbol reply")
        return [decode_symbol(item.value) for item in reply.items]
