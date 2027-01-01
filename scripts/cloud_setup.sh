#!/usr/bin/env bash
# Setup of a Claude cloud environment (Ubuntu), PCB work only: KiCad, Python, KRT, Java 25, Freerouting, git hooks,
# the boardproof MCP server and the plugins. The environment's setup script field only calls this file; the text for
# the field, and how a change here reaches the environment: docs/wiki/setup-linux-cloud.md.
# By hand, in a container of its own (it installs plugins for the user): bash scripts/cloud_setup.sh
# A missing item no session can work without (each `need` below) ends the setup with a line that names it, and so does
# a Freerouting download with a wrong SHA-256. Every other missing item only warns.
# The list at the end is also in <repo>/.tools/cloud_setup.txt, written line by line: no machine path, no value of a variable.
# The environment's variables point the tools here: FREEROUTING_JAR_PATH=<repo>/.tools/freerouting-2.5.0/freerouting-2.5.0.jar,
# JAVA_PATH=/usr/lib/jvm/java-25-openjdk-amd64/bin/java, KICAD_PYTHON_PATH=/usr/bin/python3.12 (Ubuntu's wxPython is
# built for 3.12; pcbnew under the container's 3.13 fails), BOARDPROOF_REPO=<owner>/boardproof,
# BOARDPROOF_FORBIDDEN_FILE=<home>/.boardproof-forbidden.txt. They are not set yet while this script runs.
# Not covered: private forbidden patterns, LTspice (Windows/macOS only), the KiCad nightly.
set -euo pipefail

KICAD_PPA="${KICAD_PPA:-ppa:kicad/kicad-10.0-releases}"   # the rungs pin KiCad 10.0.7; this PPA carries only the newest 10.0.x
# The environment runs this from the folder that holds the checkouts.
cd "$(dirname "${BASH_SOURCE[0]}")/.."
ROOT=$PWD

# Whatever ends the setup early, its last line names the step.
step="start"
trap 'code=$?; [ "$code" -eq 0 ] || { echo "ERROR: cloud_setup: the setup ended in step: $step (exit $code)" >&2
  [ -z "${LIST:-}" ] || echo "cloud_setup: ERROR: the setup ended in step: $step (exit $code)" >> "$LIST" || true; }' EXIT

# retry NAME LIMIT COMMAND...: run a network step up to 4 times, each try stopped after LIMIT seconds, with
# pauses of 5, 15 and 45 seconds (RETRY_PAUSES sets others, one try more than pauses). Exit code 97 means "final"
# (a failed check): it is never tried again.
retry() {
  local name=$1 limit=$2 try=1 code pause
  shift 2
  local pauses=(${RETRY_PAUSES:-5 15 45} end)
  local run=(timeout --kill-after=30 "$limit")
  # sudo goes outside: it can still ask for a password, and timeout stops the command itself, not only sudo.
  if [ "$1" = sudo ]; then shift; run=(sudo "${run[@]}"); fi
  for pause in "${pauses[@]}"; do
    code=0
    "${run[@]}" "$@" || code=$?
    if [ "$code" -eq 0 ]; then return 0; fi
    if [ "$code" -eq 97 ] || [ "$pause" = end ]; then break; fi
    echo "cloud_setup: '$name' failed (exit $code, try $try of ${#pauses[@]}), next try in $pause s" >&2
    sleep "$pause"
    try=$((try + 1))
  done
  echo "ERROR: cloud_setup: step '$name' failed (exit $code) after $try of ${#pauses[@]} tries" >&2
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

# ok NAME, warn NAME COMMAND: note how an item ended, for the list at the end. COMMAND, run from the repository's
# root, gets the missing item later. record LINE puts a line on the list and, at once, into the list's file, so that
# a setup that ends early leaves it too. NAME, COMMAND and LINE are fixed texts: no
# machine path and no value of a variable in the file.
summary=()
record() {
  summary+=("$1")
  printf 'cloud_setup: %s\n' "$1" >> "${LIST:-/dev/null}" || true
}
ok() {
  record "installed: $1"
}
warn() {
  record "WARNING, not installed: $1. Later: $2"
  echo "WARNING: cloud_setup: $1 not installed" >&2
}

# need NAME CHECK...: an item no session can work without. The check looks at the result, not at the step's exit code.
need() {
  local name=$1
  shift
  step="check of $name"
  if ! "$@"; then echo "ERROR: cloud_setup: required, but missing: $name" >&2; return 1; fi
  ok "$name"
}

LIST=$ROOT/.tools/cloud_setup.txt
if ! { mkdir -p .tools && date -u '+cloud_setup: run of %Y-%m-%d %H:%M UTC' > "$LIST"; }; then
  echo "WARNING: cloud_setup: the closing list is not written to a file" >&2
  LIST=
fi

# git gives up on a connection that moves under 1000 bytes/s for 60 s, so that the next try can start.
export GIT_HTTP_LOW_SPEED_LIMIT=1000 GIT_HTTP_LOW_SPEED_TIME=60

# Starter patterns for the identity check of scripts/issues.py: machine paths only, never over an existing file, and
# not printed. Private patterns are added by hand.
step="identity-check patterns"
home=~   # also right when HOME is not set
patterns=$home/.boardproof-forbidden.txt
if [ -e "$patterns" ]; then
  ok "identity-check patterns (the file was there)"
elif [ "$(dirname "$ROOT")" != / ] && [ "${home:-/}" != / ]; then
  printf '%s\n' '# one regex per line, case-insensitive' "$(dirname "$ROOT")/" "$home/" > "$patterns" \
    && ok "identity-check patterns" || warn "identity-check patterns" "write ~/.boardproof-forbidden.txt by hand"
else
  warn "identity-check patterns" "write ~/.boardproof-forbidden.txt by hand (no machine path to derive one from)"
fi

step="KiCad packages"
if ! ppa_ready "$KICAD_PPA"; then
  apt_install "software-properties-common" software-properties-common
  retry "KiCad PPA and its signing key" 120 sudo add-apt-repository -y -n "$KICAD_PPA"
fi
# kicad-cli plus the libraries the tools read; Java 25 for Freerouting 2.5.0 (Java 21 is not enough).
# The version pin refuses Ubuntu's own older KiCad when the PPA could not be reached, and the image's KiCad 9 PPA. The tests read kicad-demos,
# which --no-install-recommends would leave out.
apt_install "KiCad and Java packages" --no-install-recommends 'kicad=10.*' 'kicad-demos=10.*' 'kicad-symbols=10.*' 'kicad-footprints=10.*' openjdk-25-jre-headless python3-venv git
need "KiCad 10 (kicad-cli)" sh -c 'kicad-cli version | grep "^10\."'
need "pcbnew under Python 3.12" /usr/bin/python3.12 -c "import wx, pcbnew; print('pcbnew', pcbnew.Version(), 'wx', wx.version())"
need "Java 25" /usr/lib/jvm/java-25-openjdk-amd64/bin/java -version
# KiCad's global library tables: the GUI's first run copies them, a headless container never does (ERC then
# reports every library missing).
step="KiCad library tables"
mkdir -p ~/.config/kicad/10.0
for t in sym-lib-table fp-lib-table; do [ -f ~/.config/kicad/10.0/$t ] || cp /usr/share/kicad/template/$t ~/.config/kicad/10.0/; done
need "KiCad library tables" test -s ~/.config/kicad/10.0/sym-lib-table -a -s ~/.config/kicad/10.0/fp-lib-table

retry "git submodules" 600 git submodule update --init --recursive && ok "git submodules" || warn "git submodules" "git submodule update --init --recursive"

step="virtual environment"
python3 -m venv .venv
retry "pip upgrade" 600 .venv/bin/python -m pip install -q --upgrade pip
retry "Python packages" 600 .venv/bin/python -m pip install -q -e ".[dev,krt,copilot]"   # krt: what KRT needs to route; copilot: kicad-python (IPC)
need "virtual environment with boardproof and its MCP server" .venv/bin/python -c "import boardproof.server; print('boardproof at', boardproof.__file__)"

# KRT at the pinned tag; setup_krt checks the binary against its recorded SHA-256 (a checkout without the Linux
# hash refuses the binary: warn, do not fail the whole setup). Its exit code 2 is a refusal, a wrong SHA-256 included:
# final, unless there is no checkout yet, which means the clone failed. (With a checkout at an older pin a failed
# fetch is exit 2 too and gets one try only; a new session has no such checkout.)
retry "KRT router" 600 sh -c '.venv/bin/python scripts/setup_krt.py || { code=$?; [ "$code" -ne 2 ] || [ ! -e .tools/KiCadRoutingTools ] || exit 97; exit "$code"; }' && ok "KRT router" || warn "KRT router" ".venv/bin/python scripts/setup_krt.py"

# Freerouting 2.5.0 (GPLv3): downloaded into the git-ignored .tools/, never committed, checked against the SHA-256
# the rung runs recorded (evals/ladder_results.json). A failed download only warns; a wrong SHA-256 ends the setup.
step="Freerouting"
FR_DIR=.tools/freerouting-2.5.0
FR_SHA=f6f51bb02245e8e717f9359bd260cc9c5c0b1bc0acc8b7cb2cd5b8ffeb5de3c7
if echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar" | sha256sum -c --status 2>/dev/null; then
  ok "Freerouting 2.5.0"
elif mkdir -p "$FR_DIR"
  retry "Freerouting download" 600 curl -sSfL --connect-timeout 20 --speed-limit 1000 --speed-time 60 -o "$FR_DIR/freerouting-2.5.0.jar.part" https://github.com/freerouting/freerouting/releases/download/v2.5.0/freerouting-2.5.0.jar; then
  echo "$FR_SHA  $FR_DIR/freerouting-2.5.0.jar.part" | sha256sum -c --status || { echo "ERROR: cloud_setup: the Freerouting download has the wrong SHA-256" >&2; exit 1; }
  mv "$FR_DIR/freerouting-2.5.0.jar.part" "$FR_DIR/freerouting-2.5.0.jar"
  ok "Freerouting 2.5.0"
else
  warn "Freerouting 2.5.0" "bash scripts/cloud_setup.sh"
fi

# KiCad source at the pinned tag, next to the repo (never inside it): GPLv3, read for reference only.
if [ -d ../kicad-src ]; then
  ok "KiCad source"
else
  retry "KiCad source clone" 600 git clone -q --depth 1 --branch 10.0.7 https://gitlab.com/kicad/code/kicad.git ../kicad-src && ok "KiCad source" || warn "KiCad source" "git clone --depth 1 --branch 10.0.7 https://gitlab.com/kicad/code/kicad.git ../kicad-src"
fi

step="git hooks"
mkdir -p "$(git rev-parse --git-common-dir)/hooks"
cp scripts/git-hooks/pre-push "$(git rev-parse --git-common-dir)/hooks/pre-push"
cp scripts/git-hooks/commit-msg "$(git rev-parse --git-common-dir)/hooks/commit-msg"
# Looked up where git looks (--git-path follows core.hooksPath); git ignores a hook that is not executable.
for hook in pre-push commit-msg; do
  need "git hook $hook" sh -c 'test -x "$2" && cmp "$1" "$2"' sh "scripts/git-hooks/$hook" "$(git rev-parse --git-path hooks)/$hook"
done

step="git identity"
# The identity CONTRIBUTING.md documents, for this repository only; never one of the machine or the environment.
# The commit-msg hook checks name and address, so a step that fails half way cannot commit under another one.
git config --local --replace-all user.name TotallyNotAHackerTrustMeIAmADolphin \
  && git config --local --replace-all user.email 60357333+TotallyNotAHackerTrustMeIAmADolphin@users.noreply.github.com \
  && git config --local --replace-all user.useConfigOnly true \
  && ok "git identity" || warn "git identity" "set it as CONTRIBUTING.md says under Identity, before the first commit"

step="Claude Code: MCP server and plugins"
CLAUDE=$(command -v claude || echo /opt/node22/bin/claude)
# The tools also in a session that starts in another repository under the folder that holds the checkouts: Claude
# Code reads the .mcp.json there too. In this repository its own, nearer .mcp.json wins, so nothing is registered
# for the user (an entry of an earlier setup goes). A file there with other content is somebody else's: kept.
"$CLAUDE" mcp remove -s user boardproof >/dev/null 2>&1 || true
mcp_file="$(dirname "$ROOT")/.mcp.json"
# The board sets are loaded at the start there (issue 942; cost: docs/wiki/setup-linux-cloud.md). A file with exactly
# the text an earlier setup wrote (mcp_old) is renewed.
mcp_old=$(printf '{"mcpServers": {"boardproof": {"type": "stdio", "command": "%s/.venv/bin/python", "args": ["%s/scripts/mcp_server.py"]}}}' "$ROOT" "$ROOT")
mcp_json=$(printf '{"mcpServers": {"boardproof": {"type": "stdio", "command": "%s/.venv/bin/python", "args": ["%s/scripts/mcp_server.py"], "env": {"BOARDPROOF_TOOLSETS": "placement,routing,verification,diagnostics"}}}}' "$ROOT" "$ROOT")
if [ "$(cat "$mcp_file" 2>/dev/null)" = "$mcp_json" ]; then
  ok "MCP server for other repositories"
elif [ "$(cat "$mcp_file" 2>/dev/null)" = "$mcp_old" ] && printf '%s\n' "$mcp_json" > "$mcp_file"; then
  ok "MCP server for other repositories"
elif [ "$(dirname "$ROOT")" != / ] && case $ROOT in *[\"\\\$]*) false ;; esac && [ ! -e "$mcp_file" ] \
  && printf '%s\n' "$mcp_json" > "$mcp_file"; then
  ok "MCP server for other repositories"
else
  warn "MCP server for other repositories" "write .mcp.json into the folder that holds the checkouts, see docs/wiki/setup-linux-cloud.md"
fi
# The plugins .claude/settings.json enables: a cloud session does not add that file's marketplaces by itself.
# Two tries only: an environment whose setup takes longer than about five minutes is not cached.
RETRY_PAUSES=5
retry "marketplace agent-playbook" 60 "$CLAUDE" plugin marketplace add TotallyNotAHackerTrustMeIAmADolphin/agent-playbook && ok "marketplace agent-playbook" || warn "marketplace agent-playbook" "claude plugin marketplace add TotallyNotAHackerTrustMeIAmADolphin/agent-playbook"
retry "plugin mattpocock-skills" 60 "$CLAUDE" plugin install mattpocock-skills@claude-plugins-official && ok "plugin mattpocock-skills" || warn "plugin mattpocock-skills" "claude plugin install mattpocock-skills@claude-plugins-official"
retry "plugin playbook" 60 "$CLAUDE" plugin install playbook@agent-playbook && ok "plugin playbook" || warn "plugin playbook" "claude plugin install playbook@agent-playbook"
unset RETRY_PAUSES

# A collection error on a branch must not stop the session from starting.
step="test collection"
.venv/bin/python -m pytest --collect-only -q -m "not network" 2>&1 | tail -1 && record "the test collection works" || record "WARNING, the test collection failed. See: .venv/bin/python -m pytest --collect-only -q"

step="summary"
printf 'cloud_setup: %s\n' "${summary[@]}"
