#!/usr/bin/env bash
# Setup script for a Claude cloud environment (Ubuntu), PCB work only: KiCad, Python, KRT, Java 25, Freerouting.
# Paste into the environment's setup script field, or run from the repo root: bash scripts/cloud_setup.sh
# The environment's variables point the tools here: FREEROUTING_JAR_PATH=<repo>/.tools/freerouting-2.5.0/freerouting-2.5.0.jar,
# JAVA_PATH=/usr/lib/jvm/java-25-openjdk-amd64/bin/java, KICAD_PYTHON_PATH=/usr/bin/python3.12 (Ubuntu's wxPython is
# built for 3.12; pcbnew under the container's 3.13 fails), BOARDPROOF_REPO=<owner>/boardproof.
# Not covered: the private forbidden-patterns file, LTspice (Windows/macOS only; ngspice is installed instead), the KiCad nightly.
set -euo pipefail

KICAD_PPA="${KICAD_PPA:-ppa:kicad/kicad-10.0-releases}"   # the rungs pin KiCad 10.0.7; this PPA carries only the newest 10.0.x
# The environment runs this from the folder that holds the checkouts; enter the repo if it is there.
if [ -d boardproof ]; then cd boardproof; fi
cd "$(git rev-parse --show-toplevel)"

sudo apt-get update -qq
sudo apt-get install -y -qq software-properties-common
sudo add-apt-repository -y "$KICAD_PPA"
sudo apt-get update -qq
# kicad-cli plus the libraries the tools read; Java 25 for Freerouting 2.5.0 (Java 21 is not enough).
sudo apt-get install -y -qq --no-install-recommends kicad kicad-symbols kicad-footprints openjdk-25-jre-headless python3-venv git ngspice
kicad-cli version
# KiCad's global library tables: the GUI's first run copies them, a headless container never does (ERC then
# reports every library missing).
mkdir -p ~/.config/kicad/10.0
for t in sym-lib-table fp-lib-table; do [ -f ~/.config/kicad/10.0/$t ] || cp /usr/share/kicad/template/$t ~/.config/kicad/10.0/; done

git submodule update --init --recursive

python3 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e ".[dev,krt,copilot]"   # krt: what KRT needs to route; copilot: kicad-python (IPC)

# KRT at the pinned tag; setup_krt checks the binary against its recorded SHA-256 (a checkout without the Linux
# hash refuses the binary: warn, do not fail the whole setup).
.venv/bin/python scripts/setup_krt.py || echo "WARNING: KRT router binary not installed" >&2

# Freerouting 2.5.0 (GPLv3): downloaded into the git-ignored .tools/, never committed, checked against the SHA-256
# the rung runs recorded (evals/ladder_results.json).
FR_DIR=.tools/freerouting-2.5.0
FR_SHA=f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7
if ! echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar" | sha256sum -c --status 2>/dev/null; then
  mkdir -p "$FR_DIR"
  curl -sSfL -o "$FR_DIR/freerouting-2.5.0.jar.part" https://github.com/freerouting/freerouting/releases/download/v2.5.0/freerouting-2.5.0.jar
  echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar.part" | sha256sum -c --status
  mv "$FR_DIR/freerouting-2.5.0.jar.part" "$FR_DIR/freerouting-2.5.0.jar"
fi
/usr/bin/python3.12 -c "import wx, pcbnew; print('pcbnew', pcbnew.Version(), 'wx', wx.version())"

# KiCad source at the pinned tag, next to the repo (never inside it): GPLv3, read for reference only.
if [ ! -d ../kicad-src ]; then
  git clone -q --depth 1 --branch 10.0.7 https://gitlab.com/kicad/code/kicad.git ../kicad-src || echo "WARNING: KiCad source not cloned" >&2
fi

mkdir -p "$(git rev-parse --git-common-dir)/hooks"
cp scripts/git-hooks/pre-push "$(git rev-parse --git-common-dir)/hooks/"

# Smoke check: the package imports and the suite collects.
.venv/bin/python -c "import boardproof, sys; print('boardproof at', boardproof.__file__)"
.venv/bin/python -m pytest --collect-only -q -m "not network" | tail -1
# The boardproof MCP server: .mcp.json starts .venv/bin/python -m boardproof.server; check it loads.
.venv/bin/python -c "import boardproof.server"

# Plugins (also declared in .claude/settings.json, which a session reads at start; this installs them up front).
if command -v claude >/dev/null; then
  claude plugin marketplace add DietrichGebert/ponytail
  claude plugin marketplace add TotallyNotAHackerTrustMeIAmADolphin/agent-playbook
  claude plugin install ponytail@ponytail
  claude plugin install mattpocock-skills@claude-plugins-official
  claude plugin install playbook@agent-playbook
else
  echo "claude CLI not found: plugins come from .claude/settings.json at session start" >&2
fi
