"""`scripts/cloud_setup.sh` installs every extra the suite needs in a cloud session (issue 554).

Without `copilot`, kicad-python is missing and `tests/test_ipc.py::TestConnectionFailsClosed` fails.
"""

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NEEDED = {"dev", "krt", "copilot"}


def _installed_extras() -> set[str]:
    script = (ROOT / "scripts" / "cloud_setup.sh").read_text(encoding="utf-8")
    (extras,) = re.findall(
        r'^\.venv/bin/python -m pip install [^#\n]*-e "\.\[([^\]]*)\]"', script, re.M
    )
    return set(extras.split(","))


def test_cloud_setup_installs_the_needed_extras() -> None:
    declared = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert NEEDED <= set(declared["project"]["optional-dependencies"])
    assert NEEDED <= _installed_extras()


def test_setup_page_names_the_installed_extras() -> None:
    page = (ROOT / "docs" / "wiki" / "setup-linux-cloud.md").read_text(encoding="utf-8")
    sentence = re.search(r"creates `\.venv` with the (.*?) extras", page, re.S)
    assert sentence is not None
    assert set(re.findall(r"`(\w+)`", sentence.group(1))) == _installed_extras()
