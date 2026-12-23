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

# retry NAME LIMIT COMMAND...: run a network step up to 4 times, each try stopped after LIMIT seconds, with
# pauses of 5, 15 and 45 seconds. Exit code 97 means "final" (a failed check): it is never tried again.
retry() {
  local name=$1 limit=$2 try=1 code pause
  shift 2
  local run=(timeout --kill-after=30 "$limit")
  # sudo goes outside: it can still ask for a password, and timeout stops the command itself, not only sudo.
  if [ "$1" = sudo ]; then shift; run=(sudo "${run[@]}"); fi
  for pause in 5 15 45 end; do
    code=0
    "${run[@]}" "$@" || code=$?
    if [ "$code" -eq 0 ]; then return 0; fi
    if [ "$code" -eq 97 ] || [ "$pause" = end ]; then break; fi
    echo "cloud_setup: '$name' failed (exit $code, try $try of 4), next try in $pause s" >&2
    sleep "$pause"
    try=$((try + 1))
  done
  echo "ERROR: cloud_setup: step '$name' failed (exit $code) after $try of 4 tries" >&2
  return "$code"
}

# apt_install NAME ARGS...: only the download is retried and time-limited; dpkg is never stopped half way. Each
# try updates the lists first, because apt-get update exits 0 when it could not reach a repository. The
# packages go to a folder of their own: the cloud image empties apt's usual one on every update, and a slow
# download could then never finish over several tries.
apt_install() {
  local name=$1 dir=/var/cache/apt/cloud_setup code=0
  shift
  set -- -y -qq -o "Dir::Cache::archives=$dir/" "$@"
  sudo mkdir -p "$dir"
  retry "$name" 300 sudo sh -c 'apt-get update -qq && apt-get install "$@" --download-only' sh "$@"
  sudo apt-get install "$@" || code=$?
  if [ "$code" -ne 0 ]; then echo "ERROR: cloud_setup: step '$name' failed (exit $code) while installing" >&2; return "$code"; fi
  sudo rm -rf "$dir"
}

# ppa_ready PPA [DIR]: an enabled source of this PPA with its signing key is already there.
ppa_ready() {
  local file
  for file in "${2:-/etc/apt/sources.list.d}"/*.sources; do
    if grep -qsF "/${1#ppa:}/ubuntu" "$file" && grep -qE 'BEGIN PGP PUBLIC KEY|^Signed-By: */' "$file" \
      && ! grep -qiE '^Enabled: *no' "$file"; then return 0; fi
  done
  return 1
}

# git gives up on a connection that moves under 1000 bytes/s for 60 s, so that the next try can start.
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60

if ! ppa_ready "$KICAD_PPA"; then
  apt_install "software-properties-common" software-properties-common
  retry "KiCad PPA and its signing key" 120 sudo add-apt-repository -y -n "$KICAD_PPA"
fi
# kicad-cli plus the libraries the tools read; Java 25 for Freerouting 2.5.0 (Java 21 is not enough).
# The version pin refuses Ubuntu's own older KiCad when the PPA could not be reached. The tests read kicad-demos,
# which --no-install-recommends would leave out.
apt_install "KiCad, Java and ngspice packages" --no-install-recommends 'kicad=10.*' 'kicad-demos=10.*' 'kicad-symbols=10.*' 'kicad-footprints=10.*' openjdk-25-jre-headless python3-venv git ngspice
kicad-cli version
# KiCad's global library tables: the GUI's first run copies them, a headless container never does (ERC then
# reports every library missing).
mkdir -p ~/.config/kicad/10.0
for t in sym-lib-table fp-lib-table; do [ -f ~/.config/kicad/10.0/$t ] || cp /usr/share/kicad/template/$t ~/.config/kicad/10.0/; done

retry "git submodules" 600 git submodule update --init --recursive

python3 -m venv .venv
retry "pip upgrade" 600 .venv/bin/python -m pip install -q --upgrade pip
retry "Python packages" 600 .venv/bin/python -m pip install -q -e ".[dev,krt,copilot]"   # krt: what KRT needs to route; copilot: kicad-python (IPC)

# KRT at the pinned tag; setup_krt checks the binary against its recorded SHA-256 (a checkout without the Linux
# hash refuses the binary: warn, do not fail the whole setup). Its exit code 2 is a refusal, a wrong SHA-256 included:
# final, unless there is no checkout yet, which means the clone failed. (With a checkout at an older pin a failed
# fetch is exit 2 too and gets one try only; a new session has no such checkout.)
retry "KRT router" 600 sh -c '.venv/bin/python scripts/setup_krt.py || { code=$?; [ "$code" -ne 2 ] || [ ! -e .tools/KiCadRoutingTools ] || exit 97; exit "$code"; }' || echo "WARNING: KRT router binary not installed" >&2

# Freerouting 2.5.0 (GPLv3): downloaded into the git-ignored .tools/, never committed, checked against the SHA-256
# the rung runs recorded (evals/ladder_results.json).
FR_DIR=.tools/freerouting-2.5.0
FR_SHA=f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7
if ! echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar" | sha256sum -c --status 2>/dev/null; then
  mkdir -p "$FR_DIR"
  retry "Freerouting download" 600 curl -sSfL --connect-timeout 20 --speed-limit 1000 --speed-time 60 -o "$FR_DIR/freerouting-2.5.0.jar.part" https://github.com/freerouting/freerouting/releases/download/v2.5.0/freerouting-2.5.0.jar
  echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar.part" | sha256sum -c --status || { echo "ERROR: cloud_setup: the Freerouting download has the wrong SHA-256" >&2; exit 1; }
  mv "$FR_DIR/freerouting-2.5.0.jar.part" "$FR_DIR/freerouting-2.5.0.jar"
fi
/usr/bin/python3.12 -c "import wx, pcbnew; print('pcbnew', pcbnew.Version(), 'wx', wx.version())"

# KiCad source at the pinned tag, next to the repo (never inside it): GPLv3, read for reference only.
if [ ! -d ../kicad-src ]; then
  retry "KiCad source clone" 600 git clone -q --depth 1 --branch 10.0.7 https://gitlab.com/kicad/code/kicad.git ../kicad-src || echo "WARNING: KiCad source not cloned" >&2
fi

mkdir -p "$(git rev-parse --git-common-dir)/hooks"
cp scripts/git-hooks/pre-push "$(git rev-parse --git-common-dir)/hooks/pre-push"
cp scripts/git-hooks/commit-msg "$(git rev-parse --git-common-dir)/hooks/commit-msg"

# Smoke check: the package imports and the suite collects.
.venv/bin/python -c "import boardproof, sys; print('boardproof at', boardproof.__file__)"
.venv/bin/python -m pytest --collect-only -q -m "not network" | tail -1
# The boardproof MCP server: .mcp.json starts .venv/bin/python -m boardproof.server; check it loads.
.venv/bin/python -c "import boardproof.server"

# Plugins (also declared in .claude/settings.json, which a session reads at start; this installs them up front).
if command -v claude >/dev/null; then
  retry "plugin DietrichGebert/ponytail" 120 claude plugin marketplace add DietrichGebert/ponytail
  retry "plugin TotallyNotAHackerTrustMeIAmADolphin/agent-playbook" 120 claude plugin marketplace add TotallyNotAHackerTrustMeIAmADolphin/agent-playbook
  retry "plugin ponytail@ponytail" 120 claude plugin install ponytail@ponytail
  retry "plugin mattpocock-skills@claude-plugins-official" 120 claude plugin install mattpocock-skills@claude-plugins-official
  retry "plugin playbook@agent-playbook" 120 claude plugin install playbook@agent-playbook
else
  echo "claude CLI not found: plugins come from .claude/settings.json at session start" >&2
fi
