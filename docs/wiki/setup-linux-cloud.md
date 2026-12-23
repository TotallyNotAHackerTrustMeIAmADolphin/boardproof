# Running on Linux and in the cloud

This page links the facts; it owns none. The measured facts are in the Linux cloud container
entry of the known facts in [docs/ARCHITECTURE.md](../ARCHITECTURE.md). The setup steps are
[scripts/cloud_setup.sh](../../scripts/cloud_setup.sh). The Freerouting rule is P1 in
[CLAUDE.md](../../CLAUDE.md).

## Setup

Run `bash scripts/cloud_setup.sh` from the repo root, or paste it into a Claude cloud
environment's setup script field. It installs KiCad from the KiCad 10.0 PPA, the KiCad
libraries and demo projects, OpenJDK 25 and ngspice, creates `.venv` with the `dev`, `krt` and `copilot` extras, installs the
KRT router, downloads Freerouting and installs the `pre-push` and `commit-msg` hooks. It also clones the KiCad 10.0.7 source to `../kicad-src`, outside
the repo, and, when the `claude` CLI is present, adds two third-party plugin marketplaces and
installs three plugins. Each step that needs the network is tried up to 4 times, with a time limit per
try; one that still fails ends the setup with a line that names it (the KRT router and the KiCad
source only warn). A wrong SHA-256 is never tried again. The variables it expects
(`FREEROUTING_JAR_PATH`, `JAVA_PATH`, `KICAD_PYTHON_PATH`, `BOARDPROOF_REPO`) are listed at the
top of the script.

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
