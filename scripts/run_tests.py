"""One targeted test run, under the lock that all worktrees of this repository share (issue 569).

    python <worktree>/scripts/run_tests.py [--wait S] [--timeout S] <paths and pytest options>
    python <worktree>/scripts/run_tests.py --guards [--wait S] [--timeout S] [pytest options]
    python <worktree>/scripts/run_tests.py --changed [--limit S] [--base REV] [--wait S] [--timeout S]

Runs ``<shared interpreter> -m pytest -n 4 --dist worksteal <arguments>`` from the root of the worktree this script lies in
(paths are relative to it), with that worktree's ``src`` first on the path, and prints the evidence, the
short summary and the final summary line; the full output is in the log it names. ``boardproof.__file__``
is read before the run, so an option that changes the import path (``-o pythonpath=``) is not covered. The lock
(``batch_gate.run_lock``) is the one the batch gate and ``scripts/builder_check.sh`` take; it covers the
worktrees of one clone, not a second clone on the same machine.

A run is a pass only when pytest returned 0 and ``batch_gate.run_faults`` (shared with the gate) finds nothing;
otherwise one line names the reason.

Exit code: pytest's own, or
- 2: bad arguments, a path outside this worktree included (also pytest's code for an interrupted run);
- 75: another run held the lock for the whole ``--wait``; the holder is named and nothing ran;
- 76: not counted, whatever pytest's own code was: ``boardproof`` or pytest's ``rootdir:`` is not this
  worktree's, there is no rootdir or summary line (``-q`` hides both), pytest exited 0 although no test passed
  (``--collect-only``, all skipped), the counts of selected tests and results differ, a worker crashed, the
  run was stopped early or the log holds an ``INTERNALERROR``, or the lock or the log could not be used;
- 124: the ``--timeout`` was reached; a stopped run is no result.

``--changed`` (issue 676) chooses the tests itself: those that reach what differs from the merge base with
``origin/main``, uncommitted and new files included, the ones most likely to notice first, as many as are expected to
run within ``--limit`` seconds of wall time (``scripts/changed_tests.py`` says how). ``--limit`` is also the deadline
of that run (``--timeout``, if it is less), of a ``FALLBACK`` run too, which has no estimate. Collecting the suite and choosing come on top, about 25 s. The estimate behind the choice is measured for some hundred
tests; for thousands it can miss, and the run then ends at its limit with exit code 124 and names every test without a
result. The tests that reach the change
and did not run are counted per file, and named in the file it prints. Without a usable table it says ``FALLBACK``
and runs the changed test files and the quick guard checks only. When anything runs, it adds ``ALWAYS``, the publishability
check of the tracked files as they are staged or committed (issue 710): any change can bring a hit or an archive. It also takes
the tests that read the files themselves or go over every tool, when what they read holds a changed file (``SCANS`` in
``changed_tests.py``, issue 716), and names each one that the limit does not hold or that is too slow to be taken so.

A run that ends without a result for every selected test (the time limit, a signal such as ``timeout`` sends, a
crash, an early stop) says so, counts what passed, failed, was skipped and did not run or finish, and names them all
in the file it prints (issue 713). It is no pass.

The defaults for the wait and the time limit fit together into the 600 s limit of an agent's foreground command.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import json
import math
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import batch_gate as gate

BUSY, NOT_COUNTED, TIMEOUT = 75, 76, 124


GUARDS = (  # CLAUDE.md P6; single source of truth used by `run_tests.py --guards` and scripts/builder_check.sh (issue 631).
    "tests/test_ratchets.py",
    "tests/test_tool_registry.py",
    "tests/test_description_gate_wording.py",
    "tests/test_output_gate_wording.py",
    "tests/test_write_guard.py",
    "tests/test_usage_log.py",
    # Whole-src / whole-tests / tracked-file scans from issue 626 that each take under 10 s alone (checked post-#618).
    # Left out for taking > 10 s alone (measured serially):
    #   tests/test_shared_pad_uuid.py::test_every_module_can_be_imported_first (22.76 s)
    #   tests/test_krt_required.py::test_no_test_module_decides_a_krt_skip_on_its_own (16.21 s)
    #   tests/test_subprocess_decoding.py::test_every_subprocess_call_in_src_names_its_decoding (14.75 s)
    #   tests/test_sheet_tree_readers.py::test_no_reader_in_src_globs_for_schematics_or_uses_kicad_tools_tree_walkers (10.95 s)
    "tests/test_schematic_one_serialiser.py::test_no_module_uses_kicad_tools_own_to_sexp_text_except_through_parse_string",
    "tests/test_hermetic_git.py::test_no_test_runs_a_bare_subprocess_git_call",
    "tests/test_rung_backends_under_width.py::test_the_check_has_one_call_site_and_no_backend_copy",
    "tests/test_pour_step.py::test_no_registered_tool_forwards_the_test_seams_of_the_pour_step",
    "tests/test_drc_before_after.py::test_there_is_one_definition_of_the_limits",
    "tests/test_drc_before_after.py::test_only_the_shared_functions_feed_the_comparison",
    "tests/test_pre_order_check.py::test_only_the_pre_order_check_hands_a_gate_run_over",
    "tests/test_ladder_data_home.py::test_no_test_reads_the_scratch_folder",
    "tests/test_docs_layout.py",
    "tests/test_retired_stubs.py",
    "tests/test_skills_tracked.py",
    "tests/test_gitignore.py",
    "tests/test_agent_definitions.py::test_hand_made_worktrees_are_history_only",
    # Issue 909: scans of the whole of src/ that no run of a ticket's own tests reaches (runs 26 and 40 were red on them).
    "tests/test_whole_sheets.py::test_who_may_say_it_asked_is_frozen",
    "tests/test_whole_sheets.py::test_no_call_runs_the_librarys_own_erc",
    "tests/test_whole_sheets.py::test_every_import_of_kicad_tools_is_judged",
    "tests/test_whole_sheets.py::test_of_the_librarys_runner_only_the_lookup_is_touched",
    "tests/test_whole_sheets.py::test_the_library_modules_that_run_kicad_cli_on_a_schematic_are_frozen",
    "tests/test_project_walk_guard.py",
    "tests/test_mechanical_clearance.py::test_no_module_names_one_of_the_two_alone",
    "tests/test_proposal_read_order.py::test_every_registered_propose_tool_hashes_before_it_reads_or_is_listed",
    "tests/test_refusal_text.py::test_no_answer_but_a_refusal_takes_the_whole_text_of_a_refusal",
    "tests/test_write_rules.py::test_no_new_place_starts_a_thread_unlooked_at",
    "tests/test_lost_work.py::test_only_the_shared_put_back_restores",
    "tests/test_checkpoint.py::test_no_tool_builds_its_default_folder_itself",
    "tests/test_drc_checks_off.py::test_a_module_that_compares_two_drc_runs_declares_its_checks",
    # Issue 936: a new saving place or read-only tool without its entry landed unseen (run 46 was red on both).
    "tests/test_kept_nets.py::test_every_place_that_lets_kicad_save_a_board_is_listed",
    "tests/test_read_only_answers.py",
)
ALWAYS = "tests/test_gate_publishable.py::test_the_real_tracked_files_are_publishable"
OVER_ALL_TOOLS = ("tests/test_write_guard_tools.py", "tests/test_gate_field.py", "tests/test_argument_hints.py",
                  "tests/test_skill_tool_names.py", "tests/test_wiki.py")


def _progress(path: Path) -> tuple[list[str], dict[str, str], dict[str, str]]:
    """(selected tests, test -> passed | failed | skipped for those that have a result, test -> failure text) of the
    file that ``pytest_plugins/run_progress.py`` wrote. A test is finished at its teardown; a failure counts at once."""
    selected: list[str] = []
    phases: dict[str, dict[str, str]] = {}
    texts: dict[str, str] = {}
    for line in gate._read(path).splitlines() if path.exists() else []:
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # the line that was being written when the run was stopped
        if "selected" in entry:
            selected = entry["selected"]
            continue
        phases.setdefault(entry["id"], {})[entry["when"]] = entry["outcome"]
        if entry["text"]:
            texts[entry["id"]] = entry["text"]
    done = {}
    for test, seen in phases.items():
        if "failed" in seen.values():
            done[test] = "failed"
        elif "teardown" in seen:
            done[test] = "skipped" if "skipped" in seen.values() else "passed"
    return selected, done, texts


def _partial(log: Path, chosen: list[str], stopped: bool) -> None:
    """Names what passed, failed and did not run, when a selected test has no result or the run was ``stopped``."""
    selected, done, texts = _progress(log.with_name(f"{log.stem}-progress.log"))
    selected = selected or chosen
    selected += [t for t in done if t not in selected]
    kinds = {kind: [t for t in selected if done.get(t) == kind] for kind in ("passed", "failed", "skipped")}
    kinds["did not run or finish"] = [t for t in selected if t not in done]
    if not stopped and not (selected and kinds["did not run or finish"]):
        return
    if not selected:
        print("partial run: stopped before the tests were collected, none ran")
        return
    print(f"partial run of {len(selected)} selected tests: " + ", ".join(f"{len(tests)} {kind}" for kind, tests in kinds.items()))
    for test in kinds["failed"]:
        print(f"FAILED {test}")
    left: dict[str, int] = {}
    for test in kinds["did not run or finish"]:
        left[test.partition("::")[0]] = left.get(test.partition("::")[0], 0) + 1
    if left:
        print("did not run or finish, per file: " + ", ".join(f"{Path(f).stem} {n}" for f, n in left.items()))
    names = log.with_name(f"{log.stem}-partial.log")
    names.write_text("".join(f"# {kind}: {len(tests)}\n" + "".join(f"{t}\n" for t in tests) for kind, tests in kinds.items())
                     + "".join(f"\n# failure of {t}\n{text}\n" for t, text in texts.items()), encoding="utf-8")
    print(f"every test by name: {names}", flush=True)


def _changed(python: str, runner: gate.Runner, env: dict, log: Path, base: str | None, limit: float) -> list[str] | str:
    """The pytest arguments for the change, or why nothing can run. Prints the choice."""
    import changed_tests

    root = gate.ROOT
    base = gate._git("rev-parse", "--verify", f"{base}^{{commit}}", root=root) if base else gate._git("merge-base", "HEAD", "origin/main", root=root)
    paths = changed_tests.changed_paths(root, base)
    print(f"change: {len(paths)} file(s) since {base[:9]}")
    if not paths:
        return "nothing differs"
    rc = runner([python, "-m", "pytest", "--collect-only", "-q", "-m", "not network", "-p", "no:cacheprovider"], env, root,
                gate.COLLECT_TIMEOUT_S, log)
    out = gate._read(log)
    ids = gate.collected_ids(out)
    if rc != 0 or not ids:
        print("\n".join(out.splitlines()[-30:]))
        return f"the suite could not be collected (pytest exit code {rc})"
    new = changed_tests.Tree(root)
    try:
        choice = changed_tests.choose(root, changed_tests.Tree(root, base), new, paths, ids, limit, always=[ALWAYS])
    except ValueError as exc:
        print(f"FALLBACK: {exc}. Only the changed test files and the quick guard checks run. Choose the rest by hand: the files"
              f" nearest to the change and, for a changed tool, its cases (-k <tool>) in {' '.join(OVER_ALL_TOOLS)}")
        files = {p for p in paths if changed_tests.is_test_file(p)} | {g for g in GUARDS if "::" not in g}
        guard_nodes = [g for g in GUARDS if "::" in g and g.partition("::")[0] in new.names and g.partition("::")[0] not in files]
        listed = changed_tests.scans(paths, ids)
        try:
            seconds = changed_tests.cost(changed_tests.read_seconds((root / changed_tests.SECONDS).read_text(encoding="utf-8")), listed)
        except OSError:
            seconds = dict.fromkeys(listed, 0.0)
            print("always: the recorded seconds are not readable, so no slow test is told apart")
        slow = changed_tests.too_slow(listed, seconds)
        slow = [t for t in slow if t.partition("::")[0] not in files]  # a changed test file runs whole
        if slow:
            print(f"always: not taken, over {changed_tests.SLOW_S:g} s summed: {changed_tests.by_function(slow, seconds)}")
        always = [ALWAYS] if ALWAYS in ids and ALWAYS.partition("::")[0] not in files else []
        always += [t for t in dict.fromkeys(t.partition("[")[0] for t in listed if t not in slow and t.partition("::")[0] not in files)
                   if t not in guard_nodes]
        return sorted((files & new.names) | set(guard_nodes)) + always or "no changed test file and no quick guard check is here"
    if choice.why.get(ALWAYS) == "always":
        choice.notes.append(f"always: {ALWAYS}")
    elif choice.chosen and ALWAYS in ids and ALWAYS not in choice.chosen:
        choice.notes.append(f"always: does not fit the limit: {ALWAYS}")
    print("\n".join(changed_tests.report(choice)))
    names = log.with_name(f"{log.stem}-not-run.log")
    names.write_text("\n".join([
        f"# reach the change: {len(choice.not_run)}", *choice.not_run,
        f"# always-added, not taken (no time or too slow): {len(choice.unfit) + len(choice.slow)}", *choice.unfit, *choice.slow,
        f"# may reach it, and why: {len(choice.may)}", *(f"{t}  # {choice.reasons[t]}" for t in choice.may),
        f"# no sign of the change in the table: {len(choice.no_sign)}", *choice.no_sign]) + "\n", encoding="utf-8")
    print(f"not run, by name: {names}")
    if not choice.chosen:
        return "no test in the time limit reaches the change"
    chosen = log.with_name(f"{log.stem}-chosen.log")
    chosen.write_text("\n".join(changed_tests.run_order(choice.chosen, ids)) + "\n", encoding="utf-8")
    return [f"@{chosen}"]


def _run(python: str, args: list[str], timeout: float, fd: int, changed: tuple[str | None, float] | None = None) -> int:
    root = gate.ROOT
    env = {**os.environ, "PYTHONPATH": os.pathsep.join([str(root / "src"), str(root / "scripts" / "pytest_plugins")])}
    env.pop("PYTEST_ADDOPTS", None)
    log_dir = Path(tempfile.gettempdir()) / "boardproof-test-runs"
    if gate.inside(log_dir, root):
        print(f"NOT COUNTED: the log directory {log_dir} lies inside the worktree; nothing ran")
        return NOT_COUNTED
    log_dir.mkdir(exist_ok=True)
    for old in log_dir.glob("*.log"):
        with contextlib.suppress(OSError):  # housekeeping: a log in use or gone already is left alone
            if time.time() - old.stat().st_mtime > gate.LOG_MAX_AGE_S:
                old.unlink()
    log = log_dir / f"{root.name}-{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}.log"
    runner = functools.partial(gate.default_runner, keep_fds=(fd,))

    rc = runner([python, "-c", "import boardproof; print(boardproof.__file__)"], env, root, gate.IMPORT_TIMEOUT_S, log)
    imported = (gate._read(log).strip().splitlines() or ["(nothing printed)"])[-1]
    print(f"boardproof.__file__: {imported}")
    if rc != 0 or not gate.inside(imported, root / "src"):
        print(f"NOT COUNTED: boardproof does not come from {root / 'src'}; nothing ran")
        return NOT_COUNTED

    chosen: list[str] = []
    if changed:
        base, limit = changed
        timeout = min(limit, timeout)  # the choice is made for it, and the run ends at it
        try:
            more = _changed(python, runner, env, log, base, timeout)
        except BaseException:
            print("STOPPED while choosing: no test ran, no result", flush=True)
            raise
        if isinstance(more, str):
            print(f"NOT COUNTED: {more}; nothing ran")
            return NOT_COUNTED
        args = [*args, *more]
        if more[0].startswith("@"):
            chosen = Path(more[0][1:]).read_text(encoding="utf-8").splitlines()
    print(f"log: {log}", flush=True)
    args = ["-p", "run_progress", *args]
    env["BOARDPROOF_PROGRESS"] = str(log.with_name(f"{log.stem}-progress.log"))
    try:
        rc = runner([python, "-m", "pytest", "-n", "4", "--dist", "worksteal", *args], env, root, timeout, log)
    except BaseException:
        print("STOPPED from outside: no result")
        _partial(log, chosen, stopped=True)
        raise
    out = gate._read(log)
    rootdir, summary = gate.rootdir(out), gate.final_summary(out)
    print(f"rootdir: {rootdir}")
    print("\n".join(gate._summary_lines(out) or out.splitlines()[-1 if summary else -40:]))
    _partial(log, chosen, stopped=rc is None)
    if rc is None:
        print(f"TIMEOUT after {timeout:g} s: no result, split the run")
        return TIMEOUT
    if summary is None or not gate.same_path(rootdir or os.devnull, root):
        print(f"NOT COUNTED: no rootdir line of {root} or no summary line (pytest exit code {rc})")
        return NOT_COUNTED
    faults = gate.run_faults(rc, out)
    if rc == 0 and faults:
        print(f"NOT COUNTED: {'; '.join(faults)} (pytest exit code 0)")
        return NOT_COUNTED
    if rc != 0:
        print(f"NOT A PASS: {'; '.join([f'pytest exit code {rc}', *faults])}")
    return rc


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False,
                                 epilog="Every other argument goes to pytest.")
    ap.add_argument("--wait", type=float, default=120, help="seconds to wait for a busy lock (default 120)")
    ap.add_argument("--timeout", type=gate._timeout, default=420, help="seconds the tests may take (default 420)")
    ap.add_argument("--guards", action="store_true", help="run the quick guard checks listed in GUARDS")
    ap.add_argument("--changed", action="store_true", help="choose the tests that reach the difference to origin/main")
    ap.add_argument("--limit", type=gate._timeout, default=240, help="with --changed: wall seconds the run of the chosen tests"
                    " may take; it is chosen for that and stopped there (default 240)")
    ap.add_argument("--base", help="with --changed: compare with this commit instead of the merge base with origin/main")
    args, rest = ap.parse_known_args(argv)
    if not 0 <= args.wait < math.inf:
        ap.error("--wait must be a finite number of seconds, 0 or more")
    if args.guards and args.changed:
        ap.error("--guards cannot be combined with --changed")
    label = ["--guards", *rest] if args.guards else ["--changed"] * args.changed + rest
    if args.guards:
        rest = [*rest, *GUARDS]
    paths = [p for p in (gate.ROOT / a.split("::")[0] for a in rest if a) if os.path.exists(p)]  # Path.exists raises on a long -k
    if any(not gate.inside(p, gate.ROOT) for p in paths) or any(a.startswith("@") for a in rest):
        ap.error("a path outside this worktree, or an @file that may name one (give an option's path as --option=PATH)")
    if args.changed and rest:
        ap.error("--changed chooses the tests itself: no path and no pytest option beside it")
    if args.base and not args.changed:
        ap.error("--base goes with --changed")
    if not paths and not args.changed:
        ap.error("name at least one test path that exists in this worktree (the full suite is scripts/batch_gate.py)")
    signal.signal(signal.SIGTERM, lambda signum, _: sys.exit(128 + signum))  # `timeout`: stop the tests too
    try:
        python = gate.default_python(gate.ROOT)
        with gate.run_lock(gate.ROOT, f"run_tests.py {' '.join(label)}", args.wait) as fd:
            return _run(python, rest, args.timeout, fd, (args.base, args.limit) if args.changed else None)
    except gate.LockBusy as exc:
        print(f"BUSY: waited {args.wait:g} s, nothing ran. The lock is held by: {exc}")
        return BUSY
    except (gate.StartError, subprocess.SubprocessError, OSError) as exc:
        print(f"NOT COUNTED: {exc}")
        return NOT_COUNTED


if __name__ == "__main__":
    sys.exit(main())
