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

        self.nets = []
        for name in nets:
            net = Net()
            net.name = name
            self.nets.append(net)
        self.created: list = []
        self.pushed: list = []
        self.dropped = False

    def get_nets(self):
        return self.nets

    def begin_commit(self):
        return "c"

    def create_items(self, items):
        self.created.extend(items)
        return items

    def push_commit(self, commit, message):
        self.pushed.append(message)

    def drop_commit(self, commit):
        self.dropped = True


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
