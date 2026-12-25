#!/usr/bin/env bash
# The playbook builder's hand-back check (env.PLAYBOOK_BUILDER_CHECK, CLAUDE.md P6): exactly
# P6's quick guard checks, run in THIS tree against its own src (tests/test_agent_definitions.py pins
# the match). Never the full suite and never the batch gate (docs/TESTING.md): the plugin allows this
# command 9 minutes. The ticket's own tests are the builder's job (docs/dispatch/builder.md, Tests).
# run_tests.py takes the shared test lock (exit 75: busy) and checks that boardproof is this tree's.
set -euo pipefail
main=$(cd "$(git rev-parse --git-common-dir)/.." && pwd)
py="$main/.venv/Scripts/python.exe"
[ -x "$py" ] || py="$main/.venv/bin/python"
"$py" scripts/lint_gate.py
"$py" scripts/run_tests.py --wait 180 --timeout 300 -p no:cacheprovider tests/test_ratchets.py \
  tests/test_tool_registry.py tests/test_description_gate_wording.py tests/test_output_gate_wording.py \
  tests/test_write_guard.py tests/test_usage_log.py
