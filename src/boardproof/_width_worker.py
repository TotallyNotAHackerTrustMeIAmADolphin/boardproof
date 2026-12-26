"""Child process of ``copper_width`` (issue 730): calculates the request in the folder it is given so a cancel ends it.

``<folder>/request.json`` is the request; the single line of ``<folder>/parts.jsonl`` is the report.
When the parent is gone, the end of standard input ends it, with what it started.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from boardproof._resistance_worker import _end_with_parent, _private_stdin


def main(folder: Path) -> None:
    threading.Thread(target=_end_with_parent, args=(_private_stdin(),), daemon=True).start()
    from boardproof.copper_width import report_copper_width

    request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    report = report_copper_width(
        request["pcb_path"],
        request["nets"],
        request.get("pads"),
        request["resolution_mm"],
        request["detail"],
        request.get("cuts"),
    )
    with (folder / "parts.jsonl").open("w", encoding="utf-8", newline="\n") as out:
        out.write(json.dumps({"report": report}) + "\n")
        out.flush()


if __name__ == "__main__":
    main(Path(sys.argv[1]))
