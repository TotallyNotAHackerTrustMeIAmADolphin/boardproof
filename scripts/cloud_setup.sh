#!/usr/bin/env bash
# Setup script for a Claude cloud environment (Ubuntu), PCB work only: KiCad, Python, KRT, Java.
# Paste into the environment's setup script field, or run from the repo root: bash scripts/cloud_setup.sh
# Not covered (planning ticket): the Freerouting jar (human-provided, GPLv3, never downloaded here),
# the private forbidden-patterns file, LTspice (Windows/macOS only; ngspice is installed instead), the KiCad nightly.
set -euo pipefail

KICAD_PPA="${KICAD_PPA:-ppa:kicad/kicad-10.0-releases}"   # the rungs pin KiCad 10.0.7; this PPA carries only the newest 10.0.x
# The environment runs this from the folder that holds the checkouts; enter the repo if it is there.
if [ -d boardproof ]; then cd boardproof; fi
cd "$(git rev-parse --show-toplevel)"

sudo apt-get update -qq
sudo apt-get install -y -qq software-properties-common
sudo add-apt-repository -y "$KICAD_PPA"
sudo apt-get update -qq
# kicad-cli plus the libraries the tools read; Java for Freerouting once a jar is provided.
sudo apt-get install -y -qq --no-install-recommends kicad kicad-symbols kicad-footprints default-jre-headless python3-venv git ngspice
kicad-cli version

git submodule update --init --recursive

python3 -m venv .venv
.venv/bin/python -m pip install -q --upgrade pip
.venv/bin/python -m pip install -q -e ".[dev]"

# KRT: no SHA-256 is recorded for the Linux binary yet, so setup_krt refuses it; do not fail the whole setup.
.venv/bin/python scripts/setup_krt.py || echo "WARNING: KRT router binary not installed (unverified on this platform)" >&2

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
