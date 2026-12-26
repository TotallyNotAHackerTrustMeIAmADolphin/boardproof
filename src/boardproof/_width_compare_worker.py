"""Child process of ``copper_width_compare`` (issue 727): calculates the request in the folder it is given and hands over each finished path.

``<folder>/request.json`` is the request; every part is one whole line of ``<folder>/parts.jsonl``, the last one the report. The
parent ends this process at the time limit. When the parent is gone, the end of standard input ends it, with what it started.
"""

from __future__ import annotations

import json
import sys
import threading
from pathlib import Path

from boardproof._resistance_worker import _end_with_parent, _private_stdin


def main(folder: Path) -> None:
    threading.Thread(target=_end_with_parent, args=(_private_stdin(),), daemon=True).start()
    from boardproof.copper_width_compare import calculate

    request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    with (folder / "parts.jsonl").open("w", encoding="utf-8", newline="\n") as out:
        def hand_over(part: dict) -> None:
            out.write(json.dumps(part) + "\n")
            out.flush()

        hand_over({"report": calculate(request, hand_over)})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
