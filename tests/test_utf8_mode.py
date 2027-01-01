"""Issue 627: the server reads KiCad files as UTF-8 on a machine whose default encoding is another one.

kicad_tools reads the board, kicad-cli's reports and kicad-cli's output without naming an encoding. The tests that
use ``other_default`` start real processes with a default encoding that is not UTF-8: the system code page on Windows, ASCII elsewhere
(``PYTHONUTF8=0`` and the C locale). Nothing is replaced inside a server that ``serve`` starts; the other tests
state their own setup. On Windows the project lies in a folder
with an umlaut in its name; elsewhere kicad-cli itself cannot open such a folder in the C locale.
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from kicad_tools.export import gerber
from kicad_tools.sexp import SExp

from boardproof import server, write_layer
from boardproof.kicad_cli import ensure_kicad_cli_on_path
from boardproof.toolsets.manufacturing import export_manufacturing_package
from tests import _kicad_faults as faults
from tests._fixture_copy import copy_fixture

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures"
MODULE = ["-m", "boardproof.server"]
META = {"io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "0"},
        "io.modelcontextprotocol/clientCapabilities": {}}
TEXT = "Ábc 100Ω"  # Á is c3 81 in UTF-8, and cp1252 has no character for 81


def other_default(**extra: str) -> dict[str, str]:
    """An environment in which Python's default encoding is not UTF-8."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("LC_") and k not in ("LANG", "PYTHONIOENCODING")}
    return {**env, "LC_ALL": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0", "PYTHONPATH": str(ROOT / "src"),
            "BOARDPROOF_USAGE_LOG": "off", **extra}


def _end(proc: subprocess.Popen) -> None:
    """Kill ``proc`` and, on Windows, its children: the launcher stays there as the server's parent."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)], capture_output=True, check=False)
    proc.kill()


def serve(args: list[str], *calls: tuple[str, dict], env: dict[str, str] | None = None) -> list[dict]:
    """The structured answers of one server process to ``calls``, made one after the other."""
    proc = subprocess.Popen([sys.executable, *args], env=env or other_default(), cwd=ROOT,
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    answers = []
    limit = threading.Timer(300, _end, [proc])  # a server that hangs ends the test instead of blocking it
    limit.start()
    try:
        for id_, (name, arguments) in enumerate(calls):
            request = {"jsonrpc": "2.0", "id": id_, "method": "tools/call",
                       "params": {"name": name, "arguments": arguments, "_meta": META}}
            proc.stdin.write(json.dumps(request).encode() + b"\n")
            proc.stdin.flush()
            for line in proc.stdout:
                msg = json.loads(line)
                if msg.get("id") == id_ and "method" not in msg:
                    break
            else:
                raise AssertionError("the server ended without an answer")
            result = msg["result"]
            assert not result.get("isError"), result
            answers.append(result.get("structuredContent") or json.loads(result["content"][0]["text"]))
        return answers
    finally:
        proc.stdin.close()
        proc.wait(60)
        limit.cancel()


def _board(tmp_path: Path, text: str) -> Path:
    folder = tmp_path / ("Gerät" if os.name == "nt" else "project")
    copy_fixture(FIXTURES / "verify_pass_base", folder, ignore=shutil.ignore_patterns("build.py"))
    shutil.copyfile(FIXTURES / "simple_led.kicad_sch", folder / "verify_pass_base.kicad_sch")
    pcb = folder / "verify_pass_base.kicad_pcb"
    root = write_layer.load(pcb)
    root.append(SExp.list("gr_text", write_layer.string(text), SExp.list("at", 145.0, 80.0, 0.0),
                          SExp.list("layer", write_layer.string("F.SilkS")),
                          SExp.list("effects", SExp.list("font", SExp.list("size", 1.0, 1.0), SExp.list("thickness", 0.15)))))
    write_layer.save(root, pcb)
    return pcb


@pytest.fixture
def board(tmp_path) -> Path:
    return _board(tmp_path, TEXT)


EXPORT = """import json, sys
from boardproof.toolsets.manufacturing import export_manufacturing_package as export
import os
json.dump({**export(*sys.argv[1:]), "default": open(os.devnull).encoding}, sys.stdout)
"""


def test_the_environment_of_these_tests_breaks_the_export_without_the_repair(board, tmp_path):
    """The reported failure. When this goes green on its own, kicad_tools names its encodings."""
    done = subprocess.run([sys.executable, "-c", EXPORT, str(board), str(tmp_path / "out")], env=other_default(), cwd=ROOT,
                          capture_output=True, check=True)
    answer = json.loads(done.stdout)
    try:
        read = TEXT.encode().decode(answer["default"])
    except UnicodeDecodeError:
        pass
    else:  # a code page that knows these bytes, for example cp1251 or cp932: the silent half of the defect
        assert read != TEXT, "this machine's default encoding is UTF-8, so the defect does not exist here"
        return
    assert answer["status"] == "partial" and answer["gerbers"] is None
    assert "codec can't decode byte" in answer["errors"][0]


def test_a_code_page_that_knows_every_byte_misreads_without_an_error(tmp_path):
    """The silent half of the defect, with cp1252 put in place of the default encoding."""
    board = _board(tmp_path, "100Ω")
    root = write_layer.load(board)
    table = next(c for c in root.children if not c.is_atom and c.name == "layers")
    row = next(r for r in table.children if any(c.is_atom and c.value == "F.Fab" for c in r.children))
    row.append(write_layer.string("Maße 100Ω"))
    write_layer.save(root, board)
    code = """import io, sys
from pathlib import Path
from kicad_tools.export import gerber
if sys.argv[2] == "cp1252":
    io.text_encoding = lambda encoding, stacklevel=2: encoding or "cp1252"
print(ascii(gerber.missing_vscore_layers(Path(sys.argv[1]), ["Maße 100Ω"])))
"""

    def missing(default: str) -> str:
        return subprocess.run([sys.executable, "-X", "utf8", "-c", code, str(board), default], capture_output=True, check=True,
                              encoding="utf-8").stdout.strip()

    assert missing("cp1252") == ascii(["Maße 100Ω"])  # the layer is there
    assert missing("utf-8") == "[]"


def _launcher(tmp_path: Path) -> list[str]:
    """scripts/mcp_server.py in a checkout of its own whose .venv is the one of this run."""
    checkout = tmp_path / "checkout"
    (checkout / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "mcp_server.py", checkout / "scripts")
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(sys.prefix, str(checkout / ".venv"))
    else:
        (checkout / ".venv").symlink_to(sys.prefix)
    return [str(checkout / "scripts" / "mcp_server.py")]


@pytest.mark.parametrize("start", ["module", "launcher"])
def test_the_server_exports_the_board(board, tmp_path, start):
    _, answer = serve(MODULE if start == "module" else _launcher(tmp_path), ("load_toolset", {"name": "manufacturing"}),
                      ("export_manufacturing_package", {"pcb_path": str(board), "output_dir": str(tmp_path / "out")}))
    assert answer["status"] == "ok", answer
    assert Path(answer["gerbers"]).is_file()


def test_an_erc_finding_keeps_the_text_of_the_sheet(board):
    sheet = board.with_suffix(".kicad_sch")
    root = write_layer.load(sheet)
    root.append(SExp.list("label", write_layer.string(TEXT), SExp.list("at", 20.32, 20.32, 0),
                          SExp.list("effects", SExp.list("font", SExp.list("size", 1.27, 1.27))),
                          SExp.list("uuid", write_layer.string("6f0c1d5e-0000-4000-8000-000000000627"))))
    write_layer.save(root, sheet)
    _, answer = serve(MODULE, ("load_toolset", {"name": "verification"}), ("sch_run_erc", {"sch_path": str(sheet)}))
    assert TEXT in json.dumps(answer, ensure_ascii=False), answer


def test_a_worker_that_would_read_files_in_another_encoding_does_not_start():
    done = subprocess.run([sys.executable, *MODULE, "--worker"], env=other_default(), cwd=ROOT, stdin=subprocess.DEVNULL,
                          capture_output=True, timeout=120, check=False)
    assert done.returncode == 1 and done.stdout == b""
    assert b"PYTHONUTF8=1" in done.stderr.splitlines()[-1]


def test_a_board_saved_in_a_code_page_is_refused_and_left_as_it_is(board, tmp_path):
    """Files an earlier version wrote in the system code page are not repaired."""
    faults.rewrite_bytes(board, lambda data: data.replace(TEXT.encode(), "Ü".encode("cp1252")))
    before = board.read_bytes()
    _, answer = serve(MODULE, ("load_toolset", {"name": "manufacturing"}),
                      ("export_manufacturing_package", {"pcb_path": str(board), "output_dir": str(tmp_path / "out")}))
    assert answer["status"] == "incomplete" and "utf-8" in answer["reason"], answer
    assert board.read_bytes() == before and not (tmp_path / "out").exists()


def test_drc_of_a_board_saved_in_a_code_page_still_comes_from_kicad_cli(board):
    faults.rewrite_bytes(board, lambda data: data.replace(TEXT.encode(), "Ü".encode("cp1252")))
    before = board.read_bytes()
    _, answer = serve(MODULE, ("load_toolset", {"name": "verification"}), ("pcb_run_drc", {"pcb_path": str(board)}))
    # issue 927: the nets of an unreadable file cannot be compared with KiCad's, so the run does not read as clean
    assert answer["status"] == "incomplete" and "NOT compared" in answer["net_warning"], answer
    assert answer["net_comparison"]["status"] == "not_compared" and "violation_count" in answer
    assert "raw board could not be read" in json.dumps(answer)
    assert board.read_bytes() == before


@pytest.mark.parametrize(("encoding", "utf8"), [("UTF-8", True), ("cp65001", True), ("cp1252", False), ("ANSI_X3.4-1968", False)])
def test_the_default_encoding_is_known_by_every_name_of_utf8(monkeypatch, encoding, utf8):
    monkeypatch.setattr(server, "open", lambda _path: contextlib.nullcontext(SimpleNamespace(encoding=encoding)), raising=False)
    assert server._reads_utf8() is utf8


def test_a_failed_plot_whose_message_was_lost_is_no_success(tmp_path, monkeypatch):
    """On Windows ``subprocess.run`` returns None for a stream that is not UTF-8 and keeps the exit code."""
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if "gerbers" in cmd:
            raise subprocess.CalledProcessError(1, cmd, output=None, stderr=None)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(gerber.subprocess, "run", run)
    answer = export_manufacturing_package(_board(tmp_path, "text"), tmp_path / "out")
    assert answer["status"] == "partial" and answer["gerbers"] is None, answer
    assert "Gerber export failed" in answer["errors"][0]


def test_kicad_cli_prints_paths_in_utf8(tmp_path):
    """What the strict decoding in kicad_tools relies on. Red alone: kicad-cli's messages are lost, the exports are not."""
    folder = tmp_path / "Gerät"
    copy_fixture(FIXTURES / "verify_pass_base", folder, ignore=shutil.ignore_patterns("build.py"))
    env = dict(os.environ) if os.name == "nt" else {**os.environ, "LC_ALL": "C.UTF-8"}
    done = subprocess.run([str(ensure_kicad_cli_on_path()), "pcb", "export", "gerbers", "--layers", "F.Cu", "--output", str(folder),
                           str(folder / "verify_pass_base.kicad_pcb")], env=env, capture_output=True, timeout=120, check=True)
    assert "Gerät".encode() in done.stdout + done.stderr, done
