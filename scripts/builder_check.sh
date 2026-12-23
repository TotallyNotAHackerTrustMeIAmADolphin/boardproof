#!/usr/bin/env bash
# The playbook builder's hand-back check (env.PLAYBOOK_BUILDER_CHECK, CLAUDE.md P6): exactly
# P6's quick guard checks, run in THIS tree against its own src (tests/test_agent_definitions.py pins
# the match). Never the full suite and never the batch gate (docs/TESTING.md): the plugin allows this
# command 9 minutes. The ticket's own tests are the builder's job (docs/dispatch/builder.md, Tests).
set -euo pipefail
here=$(pwd -W 2>/dev/null || pwd)
main=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
py="$main/.venv/Scripts/python.exe"
[ -x "$py" ] || py="$main/.venv/bin/python"
export PYTHONPATH="$here/src"
"$py" -c "import boardproof, pathlib, sys; p = pathlib.Path(boardproof.__file__).resolve(); r = pathlib.Path(sys.argv[1]).resolve(); sys.exit(0 if r in p.parents else 'boardproof is imported from ' + str(p) + ', not from ' + str(r))" "$here"
"$py" scripts/lint_gate.py
"$py" -m pytest -p no:cacheprovider -n 4 tests/test_ratchets.py tests/test_tool_registry.py \
  tests/test_description_gate_wording.py tests/test_output_gate_wording.py
