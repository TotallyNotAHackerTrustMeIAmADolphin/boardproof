"""Live KiCad 11 nightly over the IPC API (build ticket 287).

Pure tests always run. Live tests skip with a stated reason unless an
IPC-capable KiCad answers on the socket in ``KICAD_API_SOCKET``; the write
tests additionally need ``BOARDPROOF_LIVE_WRITE_TESTS=1``, because they edit
the open board (and undo the edit afterwards) and must never touch a KiCad
the tester did not start for this purpose.

Verified against KiCad 10.99.0-7296-g8ccc629833 (the nightly pinned in
``boardproof.ipc.sch_wire.VERIFIED_KICAD_BUILD``) with kicad-python 0.8.0.
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

from boardproof.ipc import adapter, connection, sch_wire


def _varint(n: int) -> bytes:
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        out += bytes([b | 0x80]) if n else bytes([b])
        if not n:
            return out


def _ld(field: int, payload: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(payload)) + payload


def _vi(field: int, value: int) -> bytes:
    return _varint(field << 3) + _varint(value)


def _field(name: str, text: str) -> bytes:
    # SchematicField: 2 name, 3 { 2 position, 5 text }
    return _ld(2, name.encode()) + _ld(3, _ld(2, _vi(1, 1) + _vi(2, 2)) + _ld(5, text.encode()))


# One SchematicSymbolInstance shaped like the nightly's reply for #FLG05 of the
# ecc83 demo (field numbers read from a live reply; see sch_wire's docstring).
SYMBOL_BYTES = (
    _ld(1, _ld(1, b"00000000-0000-0000-0000-0000457dbac0"))
    + _ld(3, _vi(1, 53_340_000) + _vi(2, 55_880_000))
    + _ld(6, _ld(1, _ld(1, b"ecc83-pp") + _ld(2, b"PWR_FLAG")))
    + _ld(7, _field("Reference", "#FLG05"))
    + _ld(8, _field("Value", "PWR_FLAG"))
)


class TestSymbolWireDecode:
    def test_decodes_reference_value_position_uuid_lib_id(self) -> None:
        sym = sch_wire.decode_symbol(SYMBOL_BYTES)
        row = adapter._ipc_symbol_row(sym)  # noqa: SLF001 - the row the tools return
        assert row == {
            "reference": "#FLG05",
            "value": "PWR_FLAG",
            "footprint": None,
            "x_mm": 53.34,
            "y_mm": 55.88,
            "uuid": "00000000-0000-0000-0000-0000457dbac0",
        }
        assert sym.lib_id == "ecc83-pp:PWR_FLAG"

    def test_truncated_bytes_raise_not_guess(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.decode_symbol(SYMBOL_BYTES[:-3])

    def test_missing_reference_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.decode_symbol(_ld(3, _vi(1, 1) + _vi(2, 2)))


class _FakeClient:
    def __init__(self, status: str, items: list[tuple[str, bytes]]) -> None:
        self.status, self.items = status, items

    def send(self, command, response_type):
        from kipy.proto.common.types import base_types_pb2

        self.command = command
        reply = response_type()
        reply.status = getattr(base_types_pb2, self.status)
        for url, value in self.items:
            reply.items.add(type_url=url, value=value)
        return reply


_SYM_URL = "type.googleapis.com/kiapi.schematic.types.SchematicSymbolInstance"


class TestRawSchematicReplyChecks:
    def _read(self, status, items):
        from kipy.proto.common.types import DocumentSpecifier

        return sch_wire.RawSchematic(_FakeClient(status, items), DocumentSpecifier()).get_symbols()

    def test_ok_reply_decodes(self) -> None:
        assert len(self._read("IRS_OK", [(_SYM_URL, SYMBOL_BYTES)])) == 1

    def test_non_ok_status_raises_not_zero_symbols(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError, match="IRS_DOCUMENT_NOT_FOUND"):
            self._read("IRS_DOCUMENT_NOT_FOUND", [])

    def test_unexpected_item_type_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError, match="LocalLabel"):
            self._read("IRS_OK", [("type.googleapis.com/kiapi.schematic.types.LocalLabel", b"")])

    def test_schematic_state_on_bad_reply_is_not_ok(self) -> None:
        from kipy.proto.common.types import DocumentSpecifier

        bad = sch_wire.RawSchematic(_FakeClient("IRS_DOCUMENT_NOT_FOUND", []), DocumentSpecifier())
        result = adapter.IpcBackend(SimpleNamespace(schematic=lambda: bad)).schematic_state()
        assert result["status"] != "ok"


# LocalLabel, GlobalLabel and HierarchicalLabel share 1 id{1}, 2 position, 3 text{5};
# SheetSymbol: 1 id{1}, 2 position, 7 name field, 8 filename field. Read from a live
# reply of the nightly on the tiny_tapeout demo (see sch_wire's docstring).
LABEL_BYTES = (
    _ld(1, _ld(1, b"31fa2a6a-0d2a-412b-b9af-cf277aca382c"))
    + _ld(2, _vi(1, 33_020_000) + _vi(2, 30_480_000))
    + _ld(3, _ld(2, _vi(1, 33_020_000)) + _ld(5, b"BOOT_MODE"))
    + _vi(4, 1)
)
SHEET_BYTES = (
    _ld(1, _ld(1, b"5384e408-8f0c-411c-b558-df35c2e889ec"))
    + _ld(2, _vi(1, 234_315_000) + _vi(2, 104_140_000))
    + _ld(7, _field("Sheetname", "RP2040"))
    + _ld(8, _field("Sheetfile", "rp2040.kicad_sch"))
)
_URL = "type.googleapis.com/kiapi.schematic.types."


class TestLabelAndSheetWireDecode:
    def test_label_decodes_text_uuid_position(self) -> None:
        lbl = sch_wire.decode_label(LABEL_BYTES)
        assert lbl.text.value == "BOOT_MODE"
        assert lbl.id.value == "31fa2a6a-0d2a-412b-b9af-cf277aca382c"
        assert (lbl.position.x, lbl.position.y) == (33_020_000, 30_480_000)

    @pytest.mark.parametrize("drop", [1, 3])
    def test_label_without_id_or_text_raises(self, drop: int) -> None:
        parts = {1: _ld(1, _ld(1, b"u")), 2: _ld(2, _vi(1, 1)), 3: _ld(3, _ld(5, b"N"))}
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.decode_label(b"".join(v for k, v in parts.items() if k != drop))

    def test_sheet_decodes_name_and_filename(self) -> None:
        sheet = sch_wire.decode_sheet(SHEET_BYTES)
        assert sheet.name_field.value == "RP2040"
        assert sheet.filename_field.value == "rp2040.kicad_sch"
        assert sheet.id.value == "5384e408-8f0c-411c-b558-df35c2e889ec"

    @pytest.mark.parametrize("drop", [1, 7, 8])
    def test_sheet_missing_required_field_raises(self, drop: int) -> None:
        parts = {
            1: _ld(1, _ld(1, b"u")),
            7: _ld(7, _field("Sheetname", "A")),
            8: _ld(8, _field("Sheetfile", "a.kicad_sch")),
        }
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.decode_sheet(b"".join(v for k, v in parts.items() if k != drop))


class TestRawSchematicLabelsAndSheets:
    def _raw(self, status, items):
        from kipy.proto.common.types import DocumentSpecifier

        doc = DocumentSpecifier()
        doc.sheet_path.path_human_readable = "/"
        return sch_wire.RawSchematic(_FakeClient(status, items), doc)

    def test_three_label_kinds_decode(self) -> None:
        from kipy.proto.common.types import KiCadObjectType as K

        kinds = {K.KOT_SCH_LABEL: "LocalLabel", K.KOT_SCH_GLOBAL_LABEL: "GlobalLabel", K.KOT_SCH_HIER_LABEL: "HierarchicalLabel"}
        raw = self._raw("IRS_OK", [])
        send = raw._client.send  # noqa: SLF001

        def by_kind(command, response_type):
            raw._client.items = [(_URL + kinds[command.types[0]], LABEL_BYTES)]  # noqa: SLF001
            return send(command, response_type)

        raw._client.send = by_kind  # noqa: SLF001
        assert len(raw.get_labels()) == 3

    def test_requests_read_the_whole_hierarchy_not_the_root_sheet(self) -> None:
        # KiCad lists the document with sheet_path "/", which filters GetItems to the root screen
        raw = self._raw("IRS_OK", [(_URL + "SheetSymbol", SHEET_BYTES)])
        assert len(raw.get_sheet_symbols()) == 1
        assert not raw._client.command.header.document.HasField("sheet_path")  # noqa: SLF001
        raw._client.items = [(_SYM_URL, SYMBOL_BYTES)]  # noqa: SLF001
        raw.get_symbols()
        assert not raw._client.command.header.document.HasField("sheet_path")  # noqa: SLF001

    def test_unexpected_type_in_label_reply_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError, match="SheetSymbol"):
            self._raw("IRS_OK", [(_URL + "SheetSymbol", SHEET_BYTES)]).get_labels()

    def test_non_ok_sheet_reply_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError, match="IRS_DOCUMENT_NOT_FOUND"):
            self._raw("IRS_DOCUMENT_NOT_FOUND", []).get_sheet_symbols()

    def test_schematic_state_fills_label_and_sheet_counts(self) -> None:
        from kipy.proto.common.types import DocumentSpecifier
        from kipy.proto.common.types import KiCadObjectType as K

        class _Client(_FakeClient):
            def send(self, command, response_type):
                kind = command.types[0]
                if kind == K.KOT_SCH_SYMBOL:
                    self.items = [(_SYM_URL, SYMBOL_BYTES)]
                elif kind == K.KOT_SCH_SHEET:
                    self.items = [(_URL + "SheetSymbol", SHEET_BYTES)]
                elif kind == K.KOT_SCH_GLOBAL_LABEL:
                    self.items = [(_URL + "GlobalLabel", LABEL_BYTES)] * 2
                else:
                    self.items = []
                return super().send(command, response_type)

        raw = sch_wire.RawSchematic(_Client("IRS_OK", []), DocumentSpecifier())
        result = adapter.IpcBackend(SimpleNamespace(schematic=lambda: raw)).schematic_state(
            include=["counts", "labels", "sheets"]
        )
        assert result["status"] == "ok", result
        assert result["counts"] == {"symbols": 1, "labels": 2, "sheet_symbols": 1}
        assert result["labels"]["items"][0]["text"] == "BOOT_MODE"
        assert result["sheets"]["items"][0]["filename"] == "rp2040.kicad_sch"
        assert "per sheet instance" in result["labels_scope"]
        assert "directive" in result["labels_scope"]

    def test_each_label_kind_is_its_own_request(self) -> None:
        # KiCad drops an unserved type from a mixed request and still answers IRS_OK
        raw = self._raw("IRS_OK", [])
        sent = []
        send = raw._client.send  # noqa: SLF001

        def record(command, response_type):
            sent.append(list(command.types))
            return send(command, response_type)

        raw._client.send = record  # noqa: SLF001
        raw.get_labels()
        assert len(sent) == 3 and all(len(t) == 1 for t in sent)

    def test_one_unserved_label_kind_makes_the_result_not_ok(self) -> None:
        from kipy.proto.common.types import DocumentSpecifier
        from kipy.proto.common.types import KiCadObjectType as K

        class _Client(_FakeClient):
            def send(self, command, response_type):
                if command.types[0] == K.KOT_SCH_HIER_LABEL:
                    raise RuntimeError("AS_BAD_REQUEST: none of the requested types are valid")
                self.items = [] if command.types[0] != K.KOT_SCH_SYMBOL else [(_SYM_URL, SYMBOL_BYTES)]
                return super().send(command, response_type)

        raw = sch_wire.RawSchematic(_Client("IRS_OK", []), DocumentSpecifier())
        result = adapter.IpcBackend(SimpleNamespace(schematic=lambda: raw)).schematic_state(
            include=["counts"]
        )
        assert result["status"] != "ok"
        assert "counts" not in result or result.get("partial_result", {}).get("counts") is None


class _FakeSchematic:
    # a reader that cannot serve labels and sheets: the adapter must report null, never zero
    unsupported_sections = ("labels", "sheets")

    def get_symbols(self):
        return [sch_wire.decode_symbol(SYMBOL_BYTES)]


class TestSchematicStateOnRawReader:
    def test_counts_mark_labels_and_sheets_unknown_not_zero(self) -> None:
        backend = adapter.IpcBackend(SimpleNamespace(schematic=_FakeSchematic))
        result = backend.schematic_state(include=["counts", "symbols"])
        assert result["status"] == "ok"
        assert result["counts"] == {"symbols": 1, "labels": None, "sheet_symbols": None}
        assert "labels" in result["note"]
        assert result["symbols"]["items"][0]["reference"] == "#FLG05"

    def test_labels_section_is_refused_with_a_reason(self) -> None:
        backend = adapter.IpcBackend(SimpleNamespace(schematic=_FakeSchematic))
        result = backend.schematic_state(include=["labels"])
        assert result["status"] == "incomplete"
        assert "labels" in result["reason"]


class _FakeBoard:
    def __init__(self, nets=("GND",)) -> None:
        from kipy.board_types import Net
        from kipy.proto.common.commands import editor_commands_pb2 as ec
        from kipy.proto.common.types import DocumentSpecifier, base_types_pb2

        self.nets = []
        for name in nets:
            net = Net()
            net.name = name
            self.nets.append(net)
        self.created: list = []
        self.pushed: list = []
        self.dropped = False
        self.fail = ""  # "begin", "update", "push" or "drop" makes that call raise
        self.item_code = ec.ISC_OK  # the status of every item result
        self.request_status = base_types_pb2.IRS_OK
        self.missing = 0  # drop this many item results from the reply
        self._doc = DocumentSpecifier()
        self._kicad = SimpleNamespace(send=self._send)  # kicad-python's client, which the fix calls directly

    def get_nets(self):
        return self.nets

    def begin_commit(self):
        if self.fail == "begin":
            raise RuntimeError("busy")
        return "c"

    def get_footprints(self):
        from kipy.board_types import FootprintInstance

        fp = FootprintInstance()
        fp.reference_field.text.value = "C1"
        return [fp]

    def _send(self, command, response_cls):
        """Answer like pcbnew: a request status, then one result per item with ``item_code``."""
        from kipy.board_types import unwrap
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        if self.fail == "update":
            raise RuntimeError("refused")
        reply = response_cls()
        reply.status = self.request_status
        creating = isinstance(command, ec.CreateItems)
        results = reply.created_items if creating else reply.updated_items
        for packed in list(command.items)[: len(command.items) - self.missing]:
            r = results.add()
            r.status.code = self.item_code
            r.item.CopyFrom(packed)
        if creating:
            self.created.extend(unwrap(a) for a in command.items)
        return reply

    def push_commit(self, commit, message):
        if self.fail in ("push", "drop"):
            raise RuntimeError("busy")
        self.pushed.append(message)

    def drop_commit(self, commit):
        if self.fail == "drop":
            raise RuntimeError("busy")
        self.dropped = True


class TestBoardCommitFailures:
    """add_tracks and apply_footprint_moves report a rollback only when one happened."""

    _TRACK = {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"}

    def _run(self, kind: str, fail: str) -> tuple[dict, _FakeBoard]:
        board = _FakeBoard()
        board.fail = fail
        return self._call(board, kind), board

    def _call(self, board: "_FakeBoard", kind: str) -> dict:
        backend = adapter.IpcBackend(SimpleNamespace(board=lambda: board))
        if kind == "tracks":
            return backend.add_tracks([self._TRACK], message="m")
        return backend.apply_footprint_moves([{"reference": "C1", "x_mm": 1, "y_mm": 2}], message="m")

    @pytest.mark.parametrize("kind", ["tracks", "moves"])
    def test_failed_push_is_dropped(self, kind) -> None:
        result, board = self._run(kind, "push")
        assert result["status"] == "error" and result["applied"] is False and board.dropped

    @pytest.mark.parametrize("kind", ["tracks", "moves"])
    @pytest.mark.parametrize("refusal", ["item", "request", "missing"])
    def test_refused_item_is_dropped_not_applied(self, kind, refusal) -> None:
        """Issue 444: an item status other than ISC_OK, a bad request status or a missing result drops the commit."""
        from kipy.proto.common.commands import editor_commands_pb2 as ec
        from kipy.proto.common.types import base_types_pb2

        board = _FakeBoard()
        if refusal == "item":
            board.item_code = ec.ISC_INVALID_DATA
        elif refusal == "request":
            board.request_status = base_types_pb2.IRS_DOCUMENT_NOT_FOUND
        else:
            board.missing = 1
        result = self._call(board, kind)
        assert result["status"] == "error" and result["applied"] is False, result
        assert board.dropped and board.pushed == []

    def test_empty_move_batch_is_refused_without_a_commit(self) -> None:
        board = _FakeBoard()
        result = adapter.IpcBackend(SimpleNamespace(board=lambda: board)).apply_footprint_moves([], message="m")
        assert result["status"] == "error" and "empty" in result["reason"]
        assert board.pushed == [] and not board.dropped

    @pytest.mark.parametrize("kind", ["tracks", "moves"])
    def test_failed_begin_says_nothing_was_sent(self, kind) -> None:
        result, board = self._run(kind, "begin")
        assert result["status"] == "error" and result["applied"] is False
        assert "nothing was sent" in result["reason"]

    @pytest.mark.parametrize("kind", ["tracks", "moves"])
    def test_failed_drop_is_incomplete(self, kind) -> None:
        result, _ = self._run(kind, "drop")
        assert result["status"] == "incomplete" and result["applied"] is None, result


class TestAddTracks:
    def _backend(self, board):
        return adapter.IpcBackend(SimpleNamespace(board=lambda: board))

    def test_batch_is_one_commit_with_geometry_in_nm(self) -> None:
        board = _FakeBoard()
        result = self._backend(board).add_tracks(
            [
                {"start_mm": [100, 100], "end_mm": [110, 100], "width_mm": 0.25, "layer": "F.Cu", "net": "GND"},
                {"start_mm": [110, 100], "end_mm": [110, 105], "width_mm": 0.25, "layer": "B.Cu"},
            ],
            message="two tracks",
        )
        assert result["status"] == "applied"
        assert result["applied_count"] == 2
        assert board.pushed == ["two tracks"]
        first = board.created[0]
        assert (first.start.x, first.start.y, first.end.x) == (100_000_000, 100_000_000, 110_000_000)
        assert first.width == 250_000
        assert first.net.name == "GND"

    def test_unknown_net_or_layer_writes_nothing(self) -> None:
        board = _FakeBoard()
        backend = self._backend(board)
        bad_net = backend.add_tracks(
            [{"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu", "net": "NOPE"}],
            message="m",
        )
        bad_layer = backend.add_tracks(
            [{"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "X.Cu"}], message="m"
        )
        assert bad_net["status"] == "error" and "NOPE" in bad_net["reason"]
        assert bad_layer["status"] == "error" and "X.Cu" in bad_layer["reason"]
        assert board.created == [] and board.pushed == []

    @pytest.mark.parametrize("layer", ["F.SilkS", "Edge.Cuts", "B.Mask", "User.1"])
    def test_non_copper_layer_writes_nothing(self, layer: str) -> None:
        board = _FakeBoard()
        out = self._backend(board).add_tracks(
            [
                {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
                {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": layer},
            ],
            message="m",
        )
        assert out["status"] == "error" and layer in out["reason"] and "copper" in out["reason"]
        assert board.created == [] and board.pushed == []

    @pytest.mark.parametrize(
        "spec",
        [
            {"end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "layer": "F.Cu"},
            {"start_mm": ["a", 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": -0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": float("nan"), "layer": "F.Cu"},
            {"start_mm": [0, float("inf")], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": True, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": "0.2", "layer": "F.Cu"},
            {"start_mm": "12", "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": [True, 0], "width_mm": 0.2, "layer": "F.Cu"},
            {"start_mm": [0, 0], "end_mm": ["1", 0], "width_mm": 0.2, "layer": "F.Cu"},
        ],
    )
    def test_malformed_track_is_an_error_and_writes_nothing(self, spec) -> None:
        board = _FakeBoard()
        result = self._backend(board).add_tracks(
            [{"start_mm": [0, 0], "end_mm": [1, 0], "width_mm": 0.2, "layer": "F.Cu"}, spec], message="m"
        )
        assert result["status"] == "error"
        assert board.created == [] and board.pushed == []


# ---------------------------------------------------------------------------
# Schematic symbol moves (issue 442, item 3)
# ---------------------------------------------------------------------------


def _sym(uuid: str, ref: str, x: int = 1_000_000, y: int = 2_000_000) -> bytes:
    return (
        _ld(1, _ld(1, uuid.encode()))
        + _ld(3, _vi(1, x) + _vi(2, y))
        + _ld(6, _ld(1, _ld(1, b"lib") + _ld(2, b"R")))
        + _ld(7, _field("Reference", ref))
        + _vi(23, 7)
    )


# R1 on the root sheet; U1 has two units; R9 lives on a sub-sheet only.
_ALL = {"a": _sym("a", "R1"), "u1": _sym("u1", "U1"), "u2": _sym("u2", "U1"), "s": _sym("s", "R9")}
_ROOT = ("a", "u1", "u2")


class _SchClient:
    """Answers GetItems, BeginCommit, UpdateItems and EndCommit like the nightly."""

    def __init__(
        self, item_code: str = "ISC_OK", fail_update: bool = False, fail: str = "", edited: bool = False,
        open_keys: tuple = _ROOT, extra: tuple = (),
    ) -> None:
        # open_keys: the symbols on the open sheet instance; extra: (open?, bytes) items a
        # whole-hierarchy read adds, e.g. one per further instance of a reused sheet
        # fail: "begin", "commit" or "drop" makes that request raise; edited: the
        # whole-hierarchy read sees R1 changed after the sheet read (a concurrent edit)
        self.item_code, self.fail_update, self.fail, self.edited = item_code, fail_update, fail, edited
        self.open_keys, self.extra = open_keys, extra
        self.updates: list = []
        self.ends: list = []
        self.begun = 0

    def send(self, command, response_type):
        from kipy.proto.common.commands import editor_commands_pb2 as ec
        from kipy.proto.common.types import base_types_pb2

        reply = response_type()
        if isinstance(command, ec.GetItems):
            root = command.header.document.HasField("sheet_path")
            reply.status = base_types_pb2.IRS_OK
            for key, value in _ALL.items():
                if not root and self.edited and key == "a":
                    value = _sym("a", "R1", x=9)
                if not root or key in self.open_keys:
                    reply.items.add(type_url=_SYM_URL, value=value)
            for on_open, value in self.extra:
                if not root or on_open:
                    reply.items.add(type_url=_SYM_URL, value=value)
        elif isinstance(command, ec.BeginCommit):
            if self.fail == "begin":
                raise RuntimeError("KiCad returned error: busy")
            self.begun += 1
            reply.id.value = "commit-1"
        elif isinstance(command, ec.UpdateItems):
            if self.fail_update:
                raise RuntimeError("KiCad returned error: boom")
            self.updates.append(command)
            reply.status = base_types_pb2.IRS_OK
            for item in command.items:
                result = reply.updated_items.add()
                result.status.code = getattr(ec, self.item_code)
                result.item.CopyFrom(item)
        elif isinstance(command, ec.EndCommit):
            self.ends.append((command.action, command.message))
            if (self.fail, command.action) in (("commit", ec.CMA_COMMIT), ("drop", ec.CMA_DROP)):
                raise RuntimeError("KiCad returned error: busy")
        return reply


def _sch_backend(client, sheet: str = "/"):
    from kipy.proto.common.types import DocumentSpecifier

    doc = DocumentSpecifier()
    if sheet is None:  # KiCad sends no sheet_path without a current sheet
        raw = sch_wire.RawSchematic(client, doc)
        return adapter.IpcBackend(SimpleNamespace(schematic=lambda: raw))
    doc.sheet_path.path.add(value="root")
    if sheet != "/":
        doc.sheet_path.path.add(value="sub-instance")
    doc.sheet_path.path_human_readable = sheet
    raw = sch_wire.RawSchematic(client, doc)
    return adapter.IpcBackend(SimpleNamespace(schematic=lambda: raw))


class TestWithPosition:
    def test_replaces_only_the_position(self) -> None:
        out = sch_wire.position_update(_ALL["a"], 5_000_000, -3_000_000)
        sym = sch_wire.decode_symbol(out)
        assert (sym.position.x, sym.position.y) == (5_000_000, -3_000_000)
        rest = {k: v for k, v in sch_wire._fields(out).items() if k not in (3, 7)}  # noqa: SLF001
        assert rest == {k: v for k, v in sch_wire._fields(_ALL["a"]).items() if k not in (3, 6, 7)}  # noqa: SLF001

    def test_fields_move_with_the_symbol(self) -> None:
        # positions are absolute (as in the file); a user field (19) at (0, 0) carries
        # no position message and still moves, as KiCad's own move does
        user = _ld(2, b"Sim.Type") + _ld(3, _ld(5, b"EXP"))
        out = sch_wire.position_update(_ALL["a"] + _ld(19, user) + _ld(19, user), 5_000_000, -3_000_000)
        ref = sch_wire._sub(out, 7, 3, 2)  # noqa: SLF001
        assert (sch_wire._sub(ref, 1), sch_wire._signed(sch_wire._sub(ref, 2))) == (4_000_001, -4_999_998)  # noqa: SLF001
        for f in sch_wire._fields(out)[19]:  # noqa: SLF001
            p = sch_wire._sub(f, 3, 2)  # noqa: SLF001
            assert (sch_wire._sub(p, 1), sch_wire._signed(sch_wire._sub(p, 2))) == (4_000_000, -5_000_000)  # noqa: SLF001
            assert sch_wire._text(f, 3, 5) == "EXP"  # noqa: SLF001

    def test_field_without_text_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.position_update(_ALL["a"] + _ld(19, _ld(2, b"X")), 0, 0)

    def test_update_carries_no_definition(self) -> None:
        # Live 2026-12-11: an update that carried the definition re-linked #PWR08 from
        # "ecc83-pp:GND" to a new embedded "GND_1"; without it KiCad keeps the lib link.
        assert 6 not in sch_wire._fields(sch_wire.position_update(_ALL["a"], 0, 0))  # noqa: SLF001

    def test_zero_coordinate_reads_as_zero_not_unknown(self) -> None:
        # proto3 leaves a zero coordinate out; it is 0, while a missing position stays None
        sym = sch_wire.decode_symbol(_sym("z", "R1", x=0, y=0).replace(_ld(3, _vi(1, 0) + _vi(2, 0)), _ld(3, b"")))
        assert (sym.position.x, sym.position.y) == (0, 0)
        assert sch_wire.decode_symbol(_ld(7, _field("Reference", "R1"))).position.x is None
        label = sch_wire.decode_label(_ld(1, _ld(1, b"l")) + _ld(2, _vi(1, 5)) + _ld(3, _ld(5, b"N")))
        assert (label.position.x, label.position.y) == (5, 0)

    def test_symbol_without_position_raises(self) -> None:
        with pytest.raises(sch_wire.WireDecodeError):
            sch_wire.position_update(_ld(1, _ld(1, b"a")) + _ld(7, _field("Reference", "R1")), 0, 0)


class TestMoveSymbols:
    def test_batch_by_reference_and_unit_uuid_is_one_commit(self) -> None:
        client = _SchClient()
        result = _sch_backend(client).move_symbols(
            [{"reference": "R1", "x_mm": 10, "y_mm": 20.5}, {"uuid": "u2", "x_mm": -1.27, "y_mm": 0}],
            message="m",
        )
        assert result["status"] == "applied", result
        assert result["applied_count"] == 2
        assert client.begun == 1 and len(client.updates) == 1
        sent = [sch_wire.decode_symbol(i.value) for i in client.updates[0].items]
        assert [(s.id.value, s.position.x, s.position.y) for s in sent] == [
            ("a", 10_000_000, 20_500_000),
            ("u2", -1_270_000, 0),
        ]
        # the update targets the open sheet the document names
        assert client.updates[0].header.document.HasField("sheet_path")
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        assert client.ends == [(ec.CMA_COMMIT, "m")]

    @pytest.mark.parametrize(
        "move",
        [
            {"reference": "U1", "x_mm": 1, "y_mm": 1},  # two units share the reference
            {"reference": "R404", "x_mm": 1, "y_mm": 1},
            {"uuid": "nope", "x_mm": 1, "y_mm": 1},
            {"reference": "R9", "x_mm": 1, "y_mm": 1},  # not on the root sheet
            {"reference": "R1", "uuid": "a", "x_mm": 1, "y_mm": 1},
            {"x_mm": 1, "y_mm": 1},
            {"reference": "R1", "x_mm": True, "y_mm": 1},
            {"reference": "R1", "x_mm": "1", "y_mm": 1},
            {"reference": "R1", "x_mm": float("nan"), "y_mm": 1},
            {"reference": "R1", "x_mm": 1, "y_mm": float("inf")},
            {"reference": "R1", "x_mm": 1},
            {"reference": "R1", "x_mm": 1e12, "y_mm": 1},
            {"reference": 1, "x_mm": 1, "y_mm": 1},
            {"reference": "R1", "x_mm": 1, "y_mm": 1, "rotation": 90},
            "R1",
        ],
    )
    def test_bad_entry_refuses_the_whole_batch_and_writes_nothing(self, move) -> None:
        client = _SchClient()
        result = _sch_backend(client).move_symbols(
            [{"uuid": "u1", "x_mm": 1, "y_mm": 1}, move], message="m"
        )
        assert result["status"] == "error", result
        assert client.begun == 0 and client.updates == []

    def test_same_symbol_twice_is_refused(self) -> None:
        client = _SchClient()
        result = _sch_backend(client).move_symbols(
            [{"reference": "R1", "x_mm": 1, "y_mm": 1}, {"uuid": "a", "x_mm": 2, "y_mm": 2}], message="m"
        )
        assert result["status"] == "error" and client.begun == 0

    def test_empty_batch_is_refused(self) -> None:
        client = _SchClient()
        assert _sch_backend(client).move_symbols([], message="m")["status"] == "error"
        assert client.begun == 0

    @pytest.mark.parametrize("kwargs", [{"item_code": "ISC_INVALID_DATA"}, {"fail_update": True}])
    def test_kicad_refusal_drops_the_commit(self, kwargs) -> None:
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        client = _SchClient(**kwargs)
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "error" and result["applied"] is False
        assert [a for a, _ in client.ends] == [ec.CMA_DROP]

    def test_failed_commit_is_dropped_and_reported_rolled_back(self) -> None:
        from kipy.proto.common.commands import editor_commands_pb2 as ec

        client = _SchClient(fail="commit")
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "error" and result["applied"] is False, result
        assert [a for a, _ in client.ends] == [ec.CMA_COMMIT, ec.CMA_DROP]

    def test_failed_begin_sends_nothing_and_says_so(self) -> None:
        client = _SchClient(fail="begin")
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "error" and result["applied"] is False
        assert "rolled back" not in result["reason"] and "nothing was sent" in result["reason"]
        assert client.updates == [] and client.ends == []

    @pytest.mark.parametrize("kwargs", [{"fail": "drop", "fail_update": True}, {"fail": "drop", "item_code": "ISC_INVALID_DATA"}])
    def test_failed_drop_is_incomplete_not_rolled_back(self, kwargs) -> None:
        result = _sch_backend(_SchClient(**kwargs)).move_symbols(
            [{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m"
        )
        assert result["status"] == "incomplete" and result["applied"] is None, result
        assert "rolled back" not in result["reason"].replace("rollback failed", "")

    def test_symbol_on_the_open_sub_sheet_moves_against_that_sheet_path(self) -> None:
        client = _SchClient(open_keys=("s",))
        result = _sch_backend(client, sheet="/sub/").move_symbols(
            [{"reference": "R9", "x_mm": 1, "y_mm": 2}], message="m"
        )
        assert result["status"] == "applied", result
        doc = client.updates[0].header.document
        assert [k.value for k in doc.sheet_path.path] == ["root", "sub-instance"]
        assert sch_wire.decode_symbol(client.updates[0].items[0].value).id.value == "s"

    def test_reference_also_used_on_another_sheet_moves_the_open_sheet_symbol(self) -> None:
        # R9 on the root (uuid x) and on the open sub-sheet (uuid s): looked up on the open sheet only
        client = _SchClient(open_keys=("s",), extra=((False, _sym("x", "R9")),))
        result = _sch_backend(client, sheet="/sub/").move_symbols([{"reference": "R9", "x_mm": 1, "y_mm": 2}], message="m")
        assert result["status"] == "applied", result
        assert sch_wire.decode_symbol(client.updates[0].items[0].value).id.value == "s"

    def test_document_without_sheet_path_is_refused(self) -> None:
        client = _SchClient()
        result = _sch_backend(client, sheet=None).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "error" and "no open sheet" in result["reason"], result
        assert client.begun == 0 and client.updates == []

    @pytest.mark.parametrize("move", [{"reference": "R1", "x_mm": 1, "y_mm": 1}, {"uuid": "a", "x_mm": 1, "y_mm": 1}])
    def test_symbol_on_another_sheet_is_refused(self, move) -> None:
        client = _SchClient(open_keys=("s",))
        result = _sch_backend(client, sheet="/sub/").move_symbols([move], message="m")
        assert result["status"] == "error" and "open sheet" in result["reason"], result
        assert client.begun == 0

    @pytest.mark.parametrize("move", [{"reference": "R5", "x_mm": 1, "y_mm": 1}, {"uuid": "m", "x_mm": 1, "y_mm": 1}])
    def test_symbol_of_a_sheet_used_twice_is_refused(self, move) -> None:
        # one screen, two instances: the same uuid is listed once per instance (R5, R105)
        client = _SchClient(open_keys=(), extra=((True, _sym("m", "R5")), (False, _sym("m", "R105"))))
        result = _sch_backend(client, sheet="/sub/").move_symbols([move], message="m")
        assert result["status"] == "error" and "instances" in result["reason"], result
        assert client.begun == 0

    def test_symbol_changed_between_reads_is_refused(self) -> None:
        client = _SchClient(edited=True)
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "error" and "changed" in result["reason"]
        assert client.begun == 0

    def test_kipy_schematic_reader_is_unsupported(self) -> None:
        backend = adapter.IpcBackend(SimpleNamespace(schematic=lambda: object()))
        result = backend.move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 1}], message="m")
        assert result["status"] == "unsupported"


# ---------------------------------------------------------------------------
# Live KiCad 11 nightly
# ---------------------------------------------------------------------------


def _live_documents() -> set[str]:
    if not os.environ.get("KICAD_API_SOCKET"):
        return set()
    conn = connection.IpcConnection(timeout_ms=1000)
    found = set()
    # a standalone pcbnew has no handler for schematic requests and vice versa
    for kind in ("pcb", "schematic"):
        try:
            if conn.open_documents(kind):
                found.add(kind)
        except connection.IpcUnavailableError:
            pass
    conn.close()
    return found


_LIVE = _live_documents()
_NO_LIVE = (
    "no IPC-capable KiCad with an open {kind} answers on KICAD_API_SOCKET "
    "(start the KiCad 11 nightly with the API enabled and point KICAD_API_SOCKET at its socket)"
)
_WRITES = os.environ.get("BOARDPROOF_LIVE_WRITE_TESTS") == "1"
_NO_WRITES = "live write tests edit the open board; set BOARDPROOF_LIVE_WRITE_TESTS=1 only for a KiCad started on a scratch copy"


def test_the_known_skips_of_the_live_tests_match_their_reasons_and_count() -> None:
    """Issue 597: without a live KiCad the read test skips for the missing KiCad and the three write
    tests for the write switch (their inner mark is decided first)."""
    import tomllib
    from pathlib import Path

    data = tomllib.loads((Path(__file__).parents[1] / "scripts" / "known-skips.toml").read_text(encoding="utf-8"))
    entries = {e["reason"]: e["max"] for e in data["skip"] if e["file"] == "tests/test_ipc_kicad11.py"}
    assert entries == {_NO_LIVE.split(" {kind}")[0]: 1, _NO_WRITES.split(";")[0]: 3}


@pytest.fixture(autouse=True)
def _reset_shared_connection():
    connection.reset_connection()
    yield
    connection.reset_connection()


@pytest.mark.skipif("schematic" not in _LIVE, reason=_NO_LIVE.format(kind="schematic"))
def test_live_schematic_read() -> None:
    choice = adapter.resolve_backend(adapter.MODE_COPILOT)
    assert choice.ok, choice.error
    result = choice.backend.schematic_state(include=["counts", "symbols"], limit=None)
    assert result["status"] == "ok", result
    rows = result["symbols"]["items"]
    assert rows and all(r["reference"] and r["uuid"] for r in rows)
    assert result["counts"]["labels"] is not None and result["counts"]["sheet_symbols"] is not None


def _fp(conn, ref):
    rows = adapter.IpcBackend(conn).board_state(include=["footprints"], limit=None)["footprints"]["items"]
    return next(r for r in rows if r["reference"] == ref)


@pytest.mark.skipif("pcb" not in _LIVE, reason=_NO_LIVE.format(kind="pcb"))
@pytest.mark.skipif(not _WRITES, reason=_NO_WRITES)
def test_live_move_read_back_on_second_connection_and_undo() -> None:
    writer = connection.IpcConnection(client_name="t287-writer")
    reader = connection.IpcConnection(client_name="t287-reader")
    first = adapter.IpcBackend(writer).board_state(include=["footprints"])["footprints"]["items"][0]
    ref, x, y = first["reference"], first["x_mm"], first["y_mm"]
    moved = adapter.IpcBackend(writer).apply_footprint_moves(
        [{"reference": ref, "x_mm": x + 5, "y_mm": y}], message="t287 live move"
    )
    assert moved["status"] == "applied"
    assert (_fp(reader, ref)["x_mm"], _fp(reader, ref)["y_mm"]) == (round(x + 5, 6), y)
    writer.kicad().run_action("common.Interactive.undo")
    assert (_fp(reader, ref)["x_mm"], _fp(reader, ref)["y_mm"]) == (x, y)


@pytest.mark.skipif("pcb" not in _LIVE, reason=_NO_LIVE.format(kind="pcb"))
@pytest.mark.skipif(not _WRITES, reason=_NO_WRITES)
def test_live_track_read_back_on_second_connection_and_undo() -> None:
    writer = connection.IpcConnection(client_name="t287-writer")
    reader = connection.IpcConnection(client_name="t287-reader")
    before = len(reader.board().get_tracks())
    added = adapter.IpcBackend(writer).add_tracks(
        [{"start_mm": [100, 100], "end_mm": [110, 100], "width_mm": 0.25, "layer": "F.Cu"}],
        message="t287 live track",
    )
    assert added["status"] == "applied", added
    assert len(reader.board().get_tracks()) == before + 1
    writer.kicad().run_action("common.Interactive.undo")
    assert len(reader.board().get_tracks()) == before


def _raw_by_uuid(conn) -> dict:
    return {sch_wire.decode_symbol(b).id.value: b for b in conn.schematic().symbol_items()}


@pytest.mark.skipif("schematic" not in _LIVE, reason=_NO_LIVE.format(kind="schematic"))
@pytest.mark.skipif(not _WRITES, reason=_NO_WRITES)
def test_live_symbol_moves_read_back_on_second_connection_and_move_back() -> None:
    # eeschema serves no RunAction (only pcbnew registers it), so the edit is
    # reversed with a second batch instead of an API undo.
    writer = connection.IpcConnection(client_name="t442-writer")
    reader = connection.IpcConnection(client_name="t442-reader")
    before = _raw_by_uuid(reader)
    rows = [sch_wire.decode_symbol(b) for b in before.values()]
    refs = [r.reference_field.value for r in rows]
    # one symbol by reference (one with user fields when the sheet has them, e.g.
    # simulation/v_i_sources) and one unit of a multi-unit part by uuid (e.g. U1 of ecc83)
    singles = [r for r in rows if refs.count(r.reference_field.value) == 1]
    single = max(singles, key=lambda r: len(sch_wire._fields(before[r.id.value]).get(19, [])))  # noqa: SLF001
    units = [r for r in rows if refs.count(r.reference_field.value) > 1][:1]
    targets = (single, *units)
    deltas = ((5_080_000, 0), (0, 2_540_000))[: len(targets)]
    moves = [{"reference": single.reference_field.value}] + [{"uuid": u.id.value} for u in units]
    for move, t, (dx, dy) in zip(moves, targets, deltas, strict=True):
        move.update(x_mm=(t.position.x + dx) / 1e6, y_mm=(t.position.y + dy) / 1e6)
    backend = adapter.IpcBackend(writer)
    assert backend.move_symbols(moves, message="t442 live move")["status"] == "applied"
    after = _raw_by_uuid(reader)
    try:
        moved = {t.id.value: sch_wire.decode_symbol(after[t.id.value]).position for t in targets}
        for t, (dx, dy) in zip(targets, deltas, strict=True):
            assert (moved[t.id.value].x, moved[t.id.value].y) == (t.position.x + dx, t.position.y + dy)
        for t, (dx, dy) in zip(targets, deltas, strict=True):
            # KiCad's own serialization equals what was sent: fields moved by the same
            # offset, the definition (not sent) unchanged, every other byte kept
            sent = sch_wire.position_update(before[t.id.value], t.position.x + dx, t.position.y + dy)
            got = sch_wire._fields(after[t.id.value])  # noqa: SLF001
            assert got.pop(6) == sch_wire._fields(before[t.id.value])[6]  # noqa: SLF001
            assert got == sch_wire._fields(sent)  # noqa: SLF001
        assert {u: b for u, b in after.items() if u not in moved} == {
            u: b for u, b in before.items() if u not in moved
        }
    finally:
        back = [{"uuid": t.id.value, "x_mm": t.position.x / 1e6, "y_mm": t.position.y / 1e6} for t in targets]
        assert backend.move_symbols(back, message="t442 move back")["status"] == "applied"
    assert _raw_by_uuid(reader) == before


def _oriented(enum: int = 1, mirror_x: bool = False) -> bytes:
    # R1 at (1 mm, 2 mm), its Reference field 1000 nm to the right; transform {1 enum, 2 mirror_x}
    ref = _ld(2, b"Reference") + _ld(3, _ld(2, _vi(1, 1_001_000) + _vi(2, 2_000_000)) + _ld(5, b"R1"))
    transform = _ld(4, _vi(1, enum) + (_vi(2, 1) if mirror_x else b""))
    return _ld(1, _ld(1, b"a")) + _ld(3, _vi(1, 1_000_000) + _vi(2, 2_000_000)) + transform + _ld(7, ref)


def _ref_xy(buf: bytes) -> tuple:
    p = sch_wire._sub(buf, 7, 3, 2)  # noqa: SLF001
    return (sch_wire._signed(sch_wire._sub(p, 1)) or 0, sch_wire._signed(sch_wire._sub(p, 2)) or 0)  # noqa: SLF001


class TestOrientation:
    def test_rotate_90_sets_transform_and_turns_fields_like_kicad(self) -> None:
        # SCH_FIELD keeps an unrotated offset; KiCad's 90 deg TRANSFORM (0, 1, -1, 0) maps (1000, 0) to (0, -1000)
        out = sch_wire.position_update(_oriented(), 1_000_000, 2_000_000, (90, "none"))
        assert sch_wire._sub(out, 4) == _vi(1, 2)  # noqa: SLF001
        assert _ref_xy(out) == (1_000_000, 1_999_000)
        back = sch_wire.position_update(out, 1_000_000, 2_000_000, (0, "none"))
        assert back == sch_wire.position_update(_oriented(), 1_000_000, 2_000_000)

    def test_mirror_y_flips_the_field_offset(self) -> None:
        out = sch_wire.position_update(_oriented(), 3_000_000, 2_000_000, (0, "y"))
        assert sch_wire._sub(out, 4) == _vi(1, 1) + _vi(3, 1)  # noqa: SLF001
        assert _ref_xy(out) == (2_999_000, 2_000_000)

    def test_non_canonical_request_is_sent_in_kicads_form(self) -> None:
        # 180 + mirror x is the matrix of 0 + mirror y; KiCad's deserialize would lose the former
        out = sch_wire.position_update(_oriented(), 1_000_000, 2_000_000, (180, "x"))
        assert sch_wire._sub(out, 4) == _vi(1, 1) + _vi(3, 1)  # noqa: SLF001
        assert _ref_xy(out) == (999_000, 2_000_000)

    def test_from_a_mirrored_symbol_the_offset_is_unmirrored_first(self) -> None:
        # 0 + mirror x leaves (1000, 0) unchanged; at 90 deg it becomes (0, -1000)
        out = sch_wire.position_update(_oriented(1, mirror_x=True), 1_000_000, 2_000_000, (90, "none"))
        assert _ref_xy(out) == (1_000_000, 1_999_000)

    def test_backend_applies_rotation_and_keeps_missing_mirror(self, monkeypatch) -> None:
        monkeypatch.setitem(_ALL, "a", _oriented(1, mirror_x=True))
        client = _SchClient()
        move = {"reference": "R1", "x_mm": 1, "y_mm": 2, "rotation_deg": 270}
        result = _sch_backend(client).move_symbols([move], message="m")
        assert result["status"] == "applied", result
        sent = client.updates[0].items[0].value
        assert sch_wire._sub(sent, 4) == _vi(1, 4) + _vi(2, 1)  # noqa: SLF001

    def test_mirror_only_keeps_the_current_rotation(self, monkeypatch) -> None:
        monkeypatch.setitem(_ALL, "a", _oriented(2))  # at 90 deg
        client = _SchClient()
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 2, "mirror": "x"}], message="m")
        assert result["status"] == "applied", result
        assert sch_wire._sub(client.updates[0].items[0].value, 4) == _vi(1, 2) + _vi(2, 1)  # noqa: SLF001

    def test_both_mirrors_without_mirror_key_refuses(self, monkeypatch) -> None:
        monkeypatch.setitem(_ALL, "a", _oriented(1, mirror_x=True).replace(_ld(4, _vi(1, 1) + _vi(2, 1)), _ld(4, _vi(1, 1) + _vi(2, 1) + _vi(3, 1))))
        client = _SchClient()
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 2, "rotation_deg": 90}], message="m")
        assert result["status"] == "error", result
        assert client.begun == 0 and client.updates == []

    def test_unreadable_orientation_refuses(self) -> None:
        client = _SchClient()  # the fake symbols carry no transform
        result = _sch_backend(client).move_symbols([{"reference": "R1", "x_mm": 1, "y_mm": 2, "mirror": "x"}], message="m")
        assert result["status"] == "error" and client.begun == 0

    @pytest.mark.parametrize(
        "extra",
        [{"rotation_deg": 45}, {"rotation_deg": 90.0}, {"rotation_deg": True}, {"rotation_deg": False}, {"rotation_deg": "90"},
         {"mirror": "xy"}, {"mirror": None}, {"mirror": True}],
    )
    def test_bad_orientation_refuses_the_batch(self, extra, monkeypatch) -> None:
        monkeypatch.setitem(_ALL, "a", _oriented())  # readable orientation: only the bad value can refuse
        client = _SchClient()
        move = {"reference": "R1", "x_mm": 1, "y_mm": 1, **extra}
        result = _sch_backend(client).move_symbols([{"uuid": "u1", "x_mm": 1, "y_mm": 1}, move], message="m")
        assert result["status"] == "error", result
        assert client.begun == 0 and client.updates == []

    def test_move_without_orientation_keys_is_unchanged(self) -> None:
        assert sch_wire.position_update(_oriented(), 5, 6, None) == sch_wire.position_update(_oriented(), 5, 6)
