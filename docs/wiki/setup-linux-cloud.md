# Running on Linux and in the cloud

This page links the facts; it owns none. The measured facts are in the Linux cloud container
entry of the known facts in [docs/ARCHITECTURE.md](../ARCHITECTURE.md). The setup steps are
[scripts/cloud_setup.sh](../../scripts/cloud_setup.sh). The Freerouting rule is P1 in
[CLAUDE.md](../../CLAUDE.md).

## Setup

The environment's setup script field is to hold only this call; every step is in the script:

```bash
#!/usr/bin/env bash
# The setup is scripts/cloud_setup.sh of the boardproof repository: change it there. Rebuild count: 1
for pause in 5 15 45 0; do
  [ ! -d boardproof ] || break
  timeout 600 git clone -q https://github.com/TotallyNotAHackerTrustMeIAmADolphin/boardproof boardproof || sleep "$pause"
done
[ -d boardproof ] || { echo "ERROR: cloud setup: step 'boardproof clone' failed" >&2; exit 1; }
bash boardproof/scripts/cloud_setup.sh
```

The clone is for a session that starts in another repository. By hand, in a container of its own (the
script also installs plugins for the user), run `bash scripts/cloud_setup.sh`.

The script installs KiCad from the KiCad 10.0 PPA, the KiCad
libraries and demo projects, OpenJDK 25 and ngspice, creates `.venv` with the `dev`, `krt` and `copilot` extras, installs the
KRT router, downloads Freerouting and installs the `pre-push` and `commit-msg` hooks. It also clones the KiCad 10.0.7 source to `../kicad-src`, outside
the repo, registers the MCP server for the user, writes a starter file of identity-check patterns when there is none, and installs the plugins that `.claude/settings.json` enables.
The variables it expects (`FREEROUTING_JAR_PATH`, `JAVA_PATH`, `KICAD_PYTHON_PATH`, `BOARDPROOF_REPO`,
`BOARDPROOF_FORBIDDEN_FILE`) are listed at the top of the script.

**What ends the setup and what only warns.** Each step that needs the network is tried up to 4 times (the
plugins twice), with a time limit per try. The setup ends with a line that names the step when one of these is
missing: the packages (KiCad 10, Java, ngspice), `pcbnew`, KiCad's library tables, `.venv` with boardproof, a git hook. A Freerouting download with a
wrong SHA-256 ends it too and is never tried again. The submodules, the KRT router, the Freerouting download, the
KiCad source, the MCP registration, the plugins and the test collection only warn. The last lines of the output list each of
these items as installed or not installed, with the command that gets a missing one later.

**How a change of the script reaches the environment.** From the Claude Code documentation
([cloud environments](https://code.claude.com/docs/en/cloud-environments), "Environment caching", read
2026-12-25): the setup runs once, as root, and later sessions start from a snapshot of its disk. It runs again when the
text of the field or the allowed hosts change, and when the snapshot expires, after roughly two days. So a change
merged here is not seen at once: wait for the expiry, or raise the count in the field's comment to rebuild now. A setup of more than about five
minutes is not cached at all. Measured on 2026-12-25: the checkout in a session is newer than the snapshot, but the installed
hooks and packages are those of the snapshot. Not measured yet: whether the plugins survive it (issue 709).

## What differs from Windows

- **KiCad version.** The PPA carries only the newest 10.0.x, not the pinned 10.0.7. Measured on
  this container: `kicad-cli version` prints 10.0.9. A rung run on a newer PPA KiCad than the
  pin may not count as official (issue 470).
- **pcbnew needs Python 3.12.** Ubuntu's wxPython is built for 3.12, so `pcbnew` under the
  container's Python 3.13 fails and the Specctra round trip returns `incomplete`. Set
  `KICAD_PYTHON_PATH=/usr/bin/python3.12`. Measured: `pcbnew` imports under it and reports
  10.0.9.
- **Freerouting.** The jar (GPLv3) is never committed. The script downloads Freerouting 2.5.0
  into the git-ignored `.tools/` and checks it against the SHA-256 recorded in
  `evals/ladder_results.json`. It needs Java 25; Java 21 is not enough. Measured: OpenJDK
  25.0.5.1.
- **KRT.** `scripts/setup_krt.py` installs the KRT Linux binary at the pinned tag and checks
  its SHA-256. The KRT tests need the `krt` extra.
- **Global library tables.** A headless container has no global `sym-lib-table` or
  `fp-lib-table`, so ERC reports every library missing. The script copies them from
  `/usr/share/kicad/template/` into `~/.config/kicad/10.0/`.

Not covered by the script: LTspice (Windows and macOS only; ngspice is installed instead) and
the KiCad nightly.
