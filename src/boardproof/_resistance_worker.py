"""Child process of ``copper_resistance`` (issue 704): calculates the request in the folder it is given and hands over each finished part.

``<folder>/request.json`` is the request; every part is one whole line of ``<folder>/parts.jsonl``, the last one the report. The
parent ends this process at the time limit. When the parent is gone, the end of standard input ends it, with what it started.
"""

from __future__ import annotations

import json
import os
import signal
import sys
import threading
from pathlib import Path


def _private_stdin() -> int:
    """The pipe from the parent under a number of its own; standard input itself becomes empty. On Windows a waiting read on
    standard input blocks whatever else asks for that handle: the import of numpy never came back (issue 738)."""
    pipe = os.dup(0)
    nothing = os.open(os.devnull, os.O_RDONLY)
    os.dup2(nothing, 0)
    os.close(nothing)
    return pipe


def _end_with_parent(pipe: int) -> None:
    while os.read(pipe, 4096):  # not through sys.stdin, whose lock would be held when the interpreter ends
        pass
    if os.name != "nt" and os.getpgrp() == os.getpid():
        os.killpg(os.getpid(), signal.SIGKILL)
    os._exit(1)


def main(folder: Path) -> None:
    threading.Thread(target=_end_with_parent, args=(_private_stdin(),), daemon=True).start()
    from boardproof.copper_resistance import calculate

    request = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    with (folder / "parts.jsonl").open("w", encoding="utf-8", newline="\n") as out:
        def hand_over(part: dict) -> None:
            out.write(json.dumps(part) + "\n")
            out.flush()

        hand_over({"report": calculate(request, folder, hand_over)})


if __name__ == "__main__":
    main(Path(sys.argv[1]))
