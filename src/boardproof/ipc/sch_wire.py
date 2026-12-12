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
Label (local, global, hierarchical) and sheet-symbol field numbers were read the
same way on the tiny_tapeout demo; the live counts (295 symbols, 32 local, 198
global, 39 hierarchical labels, 1 sheet) equal the token counts of its two files.
Requests read the whole hierarchy per sheet instance: a sheet placed twice yields
its items twice, with the same uuids. Directive labels are not read. A failed or
unserved request makes the whole read fail (the adapter reports partial), never zero.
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
        position=_xy(buf, _POS),
        reference_field=SimpleNamespace(value=reference),
        value_field=SimpleNamespace(value=_text(buf, _VAL, 3, 5)),
        footprint_field=None,
        lib_id=f"{nickname or ''}:{entry}" if entry else None,
    )


def _required(buf: bytes, what: str, *path: int) -> str:
    value = _text(buf, *path)
    if value is None:
        raise WireDecodeError(
            f"{what} missing in the reply; KiCad may have changed the schema "
            f"(verified only against {VERIFIED_KICAD_BUILD})"
        )
    return value


def _xy(buf: bytes, number: int) -> SimpleNamespace:
    # proto3 leaves a zero coordinate out: inside a present position it is 0, not unknown
    if not isinstance(_sub(buf, number), bytes):
        return SimpleNamespace(x=None, y=None)
    return SimpleNamespace(x=_signed(_sub(buf, number, 1)) or 0, y=_signed(_sub(buf, number, 2)) or 0)


def _position(buf: bytes) -> SimpleNamespace:
    return _xy(buf, 2)


def _encode_varint(value: int) -> bytes:
    value &= (1 << 64) - 1  # int64 as two's complement
    out = bytearray()
    while True:
        b, value = value & 0x7F, value >> 7
        out.append(b | (0x80 if value else 0))
        if not value:
            return bytes(out)


def _ld_bytes(number: int, payload: bytes) -> bytes:
    return _encode_varint(number << 3 | 2) + _encode_varint(len(payload)) + payload


def _point(x_nm: int, y_nm: int) -> bytes:
    # proto3 leaves zero out, as KiCad does: the read-back then equals what was sent byte for byte
    x = _encode_varint(1 << 3) + _encode_varint(x_nm) if x_nm else b""
    return x + (_encode_varint(2 << 3) + _encode_varint(y_nm) if y_nm else b"")


def _rewrite(buf: bytes, edits: dict[int, Any], add_missing: tuple[int, ...] = ()) -> bytes:
    """``buf`` with every occurrence of a field in ``edits`` replaced by edit(value).

    An edit returning None drops the field; for a field of ``add_missing`` that
    ``buf`` lacks, edit(b"") is appended. Every other byte is kept verbatim.
    """
    _fields(buf)  # refuses unknown wire types and truncation first
    out, seen, i = bytearray(), set(), 0
    while i < len(buf):
        start = i
        key, i = _varint(buf, i)
        if key & 7 == 0:
            _, i = _varint(buf, i)
        elif key & 7 == 2:
            size, i = _varint(buf, i)
            i += size
        else:
            i += 8 if key & 7 == 1 else 4
        number = key >> 3
        if number not in edits:
            out += buf[start:i]
            continue
        seen.add(number)
        if key & 7 != 2:
            raise WireDecodeError(f"field {number} is not a message")
        new = edits[number](_fields(buf[start:i])[number][0])
        if new is not None:
            out += _ld_bytes(number, new)
    for number in sorted(set(add_missing) - seen):
        new = edits[number](b"")
        if new is not None:
            out += _ld_bytes(number, new)
    return bytes(out)


# Mandatory fields (reference, value, footprint, datasheet, description) and the
# repeated user fields (19, read live from Sim.* fields of the v_i_sources demo).
# A field: 3 text { 2 position }; positions are absolute, as in the file.
_SYMBOL_FIELDS = (7, 8, 9, 10, 11, 19)


# SchematicSymbolInstance 4 transform{1 orientation enum (1=0, 2=90, 3=180, 4=270 deg), 2 mirror_x, 3 mirror_y}.
_TRANSFORM = 4
_ORIENT_ENUM = {0: 1, 90: 2, 180: 3, 270: 4}


def _orient_matrix(angle: int, mirror_x: bool, mirror_y: bool) -> tuple[int, int, int, int]:
    """KiCad's TRANSFORM (x1, y1, x2, y2) for SCH_SYMBOL::SetOrientation(angle + mirrors)."""
    def comp(m, t):
        return (m[0] * t[0] + m[2] * t[1], m[1] * t[0] + m[3] * t[1], m[0] * t[2] + m[2] * t[3], m[1] * t[2] + m[3] * t[3])
    m = (1, 0, 0, 1)
    for step in {0: [], 90: [(0, 1, -1, 0)], 180: [(0, 1, -1, 0)] * 2, 270: [(0, -1, 1, 0)]}[angle]:
        m = comp(m, step)
    if mirror_x:
        m = comp(m, (1, 0, 0, -1))
    if mirror_y:
        m = comp(m, (-1, 0, 0, 1))
    return m


# What to send for each final matrix: KiCad's own canonical (angle, mirror_x, mirror_y), the form
# SCH_SYMBOL::GetOrientation reports. Deserialize applies angle, then SetMirrorX, then SetMirrorY,
# each through GetOrientation's canonical code; a non-canonical triple can be lost (180 + mirror x
# lands at 0 deg unmirrored), the canonical one lands exactly (ported and checked, sch_symbol.cpp).
_CANONICAL = {
    _orient_matrix(*k): k
    for k in ((0, False, False), (0, True, False), (0, False, True), (90, False, False),
              (90, True, False), (270, True, False), (180, False, False), (270, False, False))
}


def orientation(buf: bytes) -> tuple[int, bool, bool]:
    """The symbol's (angle, mirror_x, mirror_y) as read back."""
    t = _sub(buf, _TRANSFORM)
    enum = _sub(t, 1) if isinstance(t, bytes) else None
    angle = {v: k for k, v in _ORIENT_ENUM.items()}.get(enum)
    if angle is None:
        raise WireDecodeError(f"symbol orientation {enum!r} unknown (verified only against {VERIFIED_KICAD_BUILD})")
    return angle, bool(_sub(t, 2)), bool(_sub(t, 3))


def position_update(buf: bytes, x_nm: int, y_nm: int, orient: tuple[int, str] | None = None) -> bytes:
    """The UpdateItems body that moves this symbol to (x_nm, y_nm), as a GUI move does.

    KiCad replaces the whole symbol from the message, so every other byte is kept.
    Every field position moves by the same offset: KiCad stores them absolute, and
    sent verbatim the labels stay behind (seen live, 2026-12-11). The definition
    (field 6) is dropped: with it, the nightly re-linked #PWR08 of ecc83 from
    "ecc83-pp:GND" to a new embedded "GND_1" (live, 2026-12-11); a definition-less
    update keeps the existing library link and pins (KiCad source,
    API_HANDLER_SCH::handleCreateUpdateItemsInternal).

    ``orient`` (angle in 0/90/180/270, mirror "none"/"x"/"y") sets the final orientation;
    each field then lands where SCH_SYMBOL::Rotate/Mirror puts it (fixed relative to the
    body): KiCad keeps a field's position in the symbol's unrotated frame and the API
    sends it transformed (SCH_FIELD::GetPosition/SetPosition), so new = P' + T' T^-1 (f - P).
    eeschema's optional field autoplace after a GUI rotate is not applied.
    """
    if _POS not in _fields(buf):
        raise WireDecodeError(f"symbol has no position field (verified only against {VERIFIED_KICAD_BUILD})")
    px, py = _signed(_sub(buf, _POS, 1)) or 0, _signed(_sub(buf, _POS, 2)) or 0
    m = (1, 0, 0, 1)  # T' T^-1; identity keeps the plain shift
    edits: dict[int, Any] = {}
    if orient is not None:
        old = _orient_matrix(*orientation(buf))
        new = _orient_matrix(orient[0], orient[1] == "x", orient[1] == "y")
        inv = (old[0], old[2], old[1], old[3])  # orthogonal: inverse is the transpose
        m = (new[0] * inv[0] + new[1] * inv[2], new[0] * inv[1] + new[1] * inv[3],
             new[2] * inv[0] + new[3] * inv[2], new[2] * inv[1] + new[3] * inv[3])
        angle, mx, my = _CANONICAL[new]
        body = _encode_varint(1 << 3) + _encode_varint(_ORIENT_ENUM[angle])
        body += (b"\x10\x01" if mx else b"") + (b"\x18\x01" if my else b"")
        edits[_TRANSFORM] = lambda _: body

    def shift_point(p: bytes) -> bytes:
        rx, ry = (_signed(_sub(p, 1)) or 0) - px, (_signed(_sub(p, 2)) or 0) - py
        return _point(x_nm + m[0] * rx + m[1] * ry, y_nm + m[2] * rx + m[3] * ry)

    def shift_field(field: bytes) -> bytes:
        if 3 not in _fields(field):
            raise WireDecodeError(f"symbol field without text {field[:40]!r}; refusing to guess its position")
        return _rewrite(field, {3: lambda text: _rewrite(text, {2: shift_point}, add_missing=(2,))})

    def drop(_: bytes) -> None:
        return None

    edits |= {_POS: lambda _: _point(x_nm, y_nm), _DEF: drop, **{n: shift_field for n in _SYMBOL_FIELDS}}
    return _rewrite(buf, edits, add_missing=(_TRANSFORM,) if orient is not None else ())


def decode_label(buf: bytes) -> SimpleNamespace:
    """One LocalLabel, GlobalLabel or HierarchicalLabel: 1 id{1}, 2 position, 3 text{5}."""
    return SimpleNamespace(
        id=SimpleNamespace(value=_required(buf, "label id", 1, 1)),
        position=_position(buf),
        text=SimpleNamespace(value=_required(buf, "label text", 3, 5)),
    )


def decode_sheet(buf: bytes) -> SimpleNamespace:
    """One SheetSymbol: 1 id{1}, 2 position, 7 name field, 8 filename field (field text 3{5})."""
    return SimpleNamespace(
        id=SimpleNamespace(value=_required(buf, "sheet id", 1, 1)),
        position=_position(buf),
        name_field=SimpleNamespace(value=_required(buf, "sheet name", 7, 3, 5)),
        filename_field=SimpleNamespace(value=_required(buf, "sheet filename", 8, 3, 5)),
    )


def check_item_reply(reply: Any, results: Any, count: int, what: str) -> None:
    """Raise unless ``reply`` is IRS_OK with exactly ``count`` ISC_OK item results.

    Shared by the schematic and PCB write paths: kicad-python 0.8.0's
    Board.update_items/create_items discard these statuses.
    """
    from kipy.proto.common.commands import editor_commands_pb2 as ec
    from kipy.proto.common.types import base_types_pb2

    if reply.status != base_types_pb2.IRS_OK:
        raise WireDecodeError(f"KiCad answered the {what} with {base_types_pb2.ItemRequestStatus.Name(reply.status)}")
    codes = [r.status.code for r in results]
    if len(codes) != count or any(c != ec.ISC_OK for c in codes):
        errors = [r.status.error_message for r in results if r.status.code != ec.ISC_OK]
        raise WireDecodeError(
            f"KiCad refused {count - codes.count(ec.ISC_OK)} of {count} item(s) in the {what}: {errors}"
        )


class RawSchematic:
    """The live schematic, read with the generic ``GetItems`` command."""

    unsupported_sections = ()
    labels_scope = (
        "live: local, global and hierarchical labels (directive labels excluded) of every "
        "sheet, counted per sheet instance (a sheet placed twice counts twice)"
    )

    def __init__(self, client: Any, document: Any) -> None:
        self._client = client
        self._document = document
        self.name = getattr(getattr(document, "project", None), "name", None)

    def _get(self, kinds: dict[str, str], what: str, *, root_only: bool = False) -> list[bytes]:
        from kipy.proto.common.commands import editor_commands_pb2
        from kipy.proto.common.types import KiCadObjectType, base_types_pb2

        command = editor_commands_pb2.GetItems()
        command.header.document.CopyFrom(self._document)
        # The document's sheet_path is the sheet the human is viewing and limits
        # GetItems to it; without it the reply covers every sheet of the hierarchy.
        if not root_only:
            command.header.document.ClearField("sheet_path")
        command.types.extend(getattr(KiCadObjectType, k) for k in kinds)
        reply = self._client.send(command, editor_commands_pb2.GetItemsResponse)
        if reply.status != base_types_pb2.IRS_OK:
            status = base_types_pb2.ItemRequestStatus.Name(reply.status)
            raise WireDecodeError(f"KiCad answered the {what} request with {status}")
        for item in reply.items:
            if item.type_url.rsplit(".", 1)[-1] not in kinds.values():
                raise WireDecodeError(f"unexpected item type {item.type_url} in a {what} reply")
        return [item.value for item in reply.items]

    def get_symbols(self) -> list[SimpleNamespace]:
        raw = self._get({"KOT_SCH_SYMBOL": "SchematicSymbolInstance"}, "symbol")
        return [decode_symbol(b) for b in raw]

    def symbol_items(self, *, root_only: bool = False) -> list[bytes]:
        """Raw SchematicSymbolInstance messages; root_only keeps the document's sheet_path, so only the open sheet instance is read."""
        return self._get({"KOT_SCH_SYMBOL": "SchematicSymbolInstance"}, "symbol", root_only=root_only)

    @property
    def has_open_sheet(self) -> bool:
        """KiCad sends no sheet_path when eeschema has no current sheet."""
        return bool(self._document.sheet_path.path)

    @property
    def open_sheet(self) -> str:
        """The sheet the human is viewing (GetOpenDocuments reports GetCurrentSheet)."""
        return self._document.sheet_path.path_human_readable

    # Commit calls mirror kipy's Board (begin_commit, push_commit, drop_commit) so
    # the adapter runs one commit helper for boards and schematics.
    def begin_commit(self):
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        # kicad-python 0.8.0's BeginCommit has no header; eeschema serves it alone.
        return self._client.send(ec.BeginCommit(), ec.BeginCommitResponse)

    def update_items(self, items: list[bytes]) -> None:
        """Send raw SchematicSymbolInstance ``items`` as one UpdateItems.

        Raises on a request error, a status other than IRS_OK, an item status
        other than ISC_OK or a missing item result.
        """
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        url = "type.googleapis.com/kiapi.schematic.types.SchematicSymbolInstance"
        command = ec.UpdateItems()
        command.header.document.CopyFrom(self._document)  # explicit open-sheet path: KiCad resolves the update there
        for value in items:
            command.items.add(type_url=url, value=value)
        reply = self._client.send(command, ec.UpdateItemsResponse)
        check_item_reply(reply, reply.updated_items, len(items), "update")

    def push_commit(self, commit, message: str) -> None:
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        self._client.send(ec.EndCommit(id=commit.id, action=ec.CMA_COMMIT, message=message), ec.EndCommitResponse)

    def drop_commit(self, commit) -> None:
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        self._client.send(ec.EndCommit(id=commit.id, action=ec.CMA_DROP), ec.EndCommitResponse)

    def get_labels(self) -> list[SimpleNamespace]:
        # One request per kind: KiCad silently drops an unserved type from a mixed
        # request and still answers IRS_OK; alone, an unserved type is an error.
        kinds = {
            "KOT_SCH_LABEL": "LocalLabel",
            "KOT_SCH_GLOBAL_LABEL": "GlobalLabel",
            "KOT_SCH_HIER_LABEL": "HierarchicalLabel",
        }
        return [decode_label(b) for k, v in kinds.items() for b in self._get({k: v}, "label")]

    def get_sheet_symbols(self) -> list[SimpleNamespace]:
        return [decode_sheet(b) for b in self._get({"KOT_SCH_SHEET": "SheetSymbol"}, "sheet")]
