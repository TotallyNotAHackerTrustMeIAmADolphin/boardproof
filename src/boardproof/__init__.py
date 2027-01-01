"""boardproof: MCP server for end-to-end KiCad PCB design automation."""

import os

__version__ = "0.1.0"

# Windows looks for a bare program name in the current folder first; a project folder must not decide what runs
# (boardproof/programs.py). Set here so that every process that imports the package has it, and hands it on.
os.environ["NoDefaultCurrentDirectoryInExePath"] = "1"
