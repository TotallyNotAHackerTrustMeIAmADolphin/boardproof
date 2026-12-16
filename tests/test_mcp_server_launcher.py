"""Issue 469: the .mcp.json launcher finds the .venv interpreter on Windows and POSIX layouts."""

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location("mcp_server", Path(__file__).parent.parent / "scripts" / "mcp_server.py")
launcher = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(launcher)


def test_finds_the_windows_and_posix_venv_interpreter(tmp_path):
    assert launcher.venv_python(tmp_path) is None
    posix = tmp_path / ".venv" / "bin" / "python"
    posix.parent.mkdir(parents=True)
    posix.touch()
    assert launcher.venv_python(tmp_path) == posix
    windows = tmp_path / ".venv" / "Scripts" / "python.exe"
    windows.parent.mkdir(parents=True)
    windows.touch()
    assert launcher.venv_python(tmp_path) == windows
